"""Optional LLM fallback for steps the deterministic parser does not recognise.

This is deliberately the *exception* path. Every step it handles is marked
`llm` in the report, because such a step can legitimately produce a different
verdict on two identical runs -- which is exactly what you do not want from a
regression suite. Treat a growing count of `llm` steps as a backlog: each one
is a phrasing that should be added to the deterministic vocabulary.
"""

from __future__ import annotations

import os

from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage
from langgraph.errors import GraphRecursionError
from langgraph.prebuilt import create_react_agent
from pydantic import BaseModel, Field
from typing import Literal

from .errors import InfraError
from .executor import ExecutionContext, StepOutcome
from .steps import Step

SYSTEM_PROMPT = """You are executing ONE step of a browser regression test using the available \
Playwright tools. You are not responsible for any other step.

Rules:
- Call browser_snapshot first to see the page's accessibility tree. Locate elements by role, \
label, or visible text -- never invent CSS selectors or coordinates.
- Action steps: perform the matching action and nothing more. Do not "helpfully" continue into \
what you think the next step should be.
- Assertion steps: inspect the current page state only. Never navigate or type to make an \
assertion come true.
- If the element cannot be found or the assertion does not hold, that is a step FAILURE. Report \
it. Do not work around it, and do not retry more than once.

When finished, stop calling tools and describe plainly what happened."""

VERDICT_PROMPT = """Judge ONLY this step: "{step}". Did it pass or fail? It fails if the element \
could not be found, an action errored, or an assertion did not hold. Respond using the schema."""


class _Verdict(BaseModel):
    status: Literal["passed", "failed"] = Field(description="Whether the step succeeded")
    reason: str | None = Field(default=None, description="If failed, a short reason (<25 words)")


class LLMFallback:
    def __init__(self, tools, model: str, max_tool_calls: int = 15, verbose: bool = False) -> None:
        if not os.environ.get("ANTHROPIC_API_KEY"):
            raise InfraError(
                "ANTHROPIC_API_KEY is not set, so the LLM fallback cannot run. Either set it, "
                "or pass --no-llm-fallback to require every step to be deterministic."
            )
        from langchain_anthropic import ChatAnthropic  # imported lazily: only needed here

        llm = ChatAnthropic(model=model, temperature=0, max_retries=3)
        self._agent = create_react_agent(llm, tools)
        self._verdict_llm = llm.with_structured_output(_Verdict)
        self._max_tool_calls = max_tool_calls
        self._verbose = verbose

    async def __call__(
        self, step: Step, resolved_text: str, ctx: ExecutionContext, timeout: float
    ) -> StepOutcome:
        context = (
            f"Flow: {ctx.flow.display_name}\n"
            f"Base URL: {ctx.base_url or '(none)'}\n"
            f"Step: {resolved_text}"
        )
        messages = [SystemMessage(content=SYSTEM_PROMPT), HumanMessage(content=context)]
        try:
            result = await self._agent.ainvoke(
                {"messages": messages},
                config={"recursion_limit": self._max_tool_calls * 2 + 2},
            )
        except GraphRecursionError:
            return StepOutcome(
                step, "failed",
                reason=f"gave up after {self._max_tool_calls} tool calls without finishing",
            )
        except Exception as exc:  # noqa: BLE001
            # An API or transport failure here is *our* problem, not the app's.
            raise InfraError(f"LLM fallback failed: {exc}") from exc

        history = result["messages"]
        if self._verbose:
            _print_transcript(resolved_text, history[len(messages):])
        try:
            verdict = await self._verdict_llm.ainvoke(
                history + [HumanMessage(content=VERDICT_PROMPT.format(step=resolved_text))]
            )
        except Exception as exc:  # noqa: BLE001
            raise InfraError(f"LLM fallback could not produce a verdict: {exc}") from exc

        if verdict.status == "passed":
            return StepOutcome(step, "passed", detail="handled by LLM fallback")
        return StepOutcome(step, "failed", reason=verdict.reason or "step failed (no reason given)")


def _print_transcript(step_text: str, messages: list) -> None:
    import sys

    print(f"    [llm] {step_text}", file=sys.stderr)
    for message in messages:
        if isinstance(message, AIMessage) and message.tool_calls:
            for call in message.tool_calls:
                print(f"      -> {call['name']}({call.get('args', {})})", file=sys.stderr)
        elif isinstance(message, ToolMessage):
            print(f"      <- {str(message.content)[:200]}", file=sys.stderr)
        elif isinstance(message, AIMessage) and message.content:
            print(f"      . {str(message.content)[:300]}", file=sys.stderr)
