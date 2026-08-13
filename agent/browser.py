"""A typed, restartable wrapper around one Playwright MCP server process."""

from __future__ import annotations

import json
import os
import re
from contextlib import AsyncExitStack
from datetime import timedelta
from pathlib import Path
from typing import Any

from langchain_core.tools import BaseTool
from langchain_mcp_adapters.tools import load_mcp_tools
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from .config import BrowserConfig
from .errors import InfraError, TestFailure, classify

_RESULT_BLOCK = re.compile(r"^###\s*Result\s*$(.*?)(?=^###\s|\Z)", re.MULTILINE | re.DOTALL)


class ToolError(Exception):
    """A Playwright MCP tool returned an error. May be a test failure or infra."""


class Browser:
    """One MCP server + browser. Owns its own lifecycle so it can be restarted.

    All deterministic operations go through `call()`; the LangChain tool
    objects in `.tools` are bound to the *same* session so the optional LLM
    fallback drives the very same page.
    """

    def __init__(
        self,
        config: BrowserConfig,
        output_dir: Path,
        storage_state: Path | None = None,
        cwd: Path | None = None,
    ) -> None:
        self.config = config
        self.output_dir = output_dir
        self.storage_state = storage_state
        self.cwd = cwd
        self._stack: AsyncExitStack | None = None
        self.session: ClientSession | None = None
        self.tools: list[BaseTool] = []
        self._tool_names: set[str] = set()

    # ------------------------------------------------------------------ life

    def _server_params(self) -> StdioServerParameters:
        self.output_dir.mkdir(parents=True, exist_ok=True)
        args = [
            "-y",
            f"@playwright/mcp@{self.config.mcp_version}",
            *self.config.to_args(self.output_dir, self.storage_state),
        ]
        return StdioServerParameters(
            command="npx", args=args, cwd=str(self.cwd) if self.cwd else None,
            env={**os.environ},
        )

    async def start(self) -> None:
        stack = AsyncExitStack()
        try:
            read, write = await stack.enter_async_context(stdio_client(self._server_params()))
            session = await stack.enter_async_context(ClientSession(read, write))
            await session.initialize()
            listing = await session.list_tools()
        except Exception as exc:  # noqa: BLE001
            await stack.aclose()
            raise InfraError(
                f"could not start the Playwright MCP server: {exc}. Check that Node is "
                f"installed and run `npx -y playwright install` once to fetch browsers."
            ) from exc
        self._stack = stack
        self.session = session
        self.tools = await load_mcp_tools(session)
        self._tool_names = {t.name for t in listing.tools}

    async def stop(self) -> None:
        stack, self._stack = self._stack, None
        self.session = None
        self.tools = []
        if stack is not None:
            try:
                await stack.aclose()
            except Exception:  # noqa: BLE001 - shutting down must never raise
                pass

    async def restart(self) -> None:
        await self.stop()
        await self.start()

    def has(self, tool_name: str) -> bool:
        return tool_name in self._tool_names

    # ------------------------------------------------------------------ calls

    async def call(self, name: str, args: dict[str, Any], timeout: float = 60.0) -> str:
        """Invoke an MCP tool and return its text content.

        Uses the MCP protocol's own read timeout rather than wrapping the call
        in `asyncio.wait_for`: cancelling a task mid-request tears through the
        anyio task group holding the stdio session and poisons every later call.
        """
        if self.session is None:
            raise InfraError("browser session is not running")
        try:
            result = await self.session.call_tool(
                name, args, read_timeout_seconds=timedelta(seconds=timeout)
            )
        except Exception as exc:  # noqa: BLE001
            raise InfraError(f"MCP call {name} failed: {exc}") from exc

        text = "\n".join(
            block.text for block in result.content if getattr(block, "type", None) == "text"
        )
        if result.isError:
            raise ToolError(text.strip() or f"{name} failed with no message")
        return text

    async def evaluate(self, function: str, timeout: float = 30.0, **extra: Any) -> Any:
        """Run a JS function in the page and JSON-decode whatever it returns."""
        text = await self.call(
            "browser_evaluate", {"function": function, **extra}, timeout=timeout
        )
        return _decode_result(text)

    async def run_code(self, code: str, timeout: float = 60.0) -> Any:
        text = await self.call("browser_run_code_unsafe", {"code": code}, timeout=timeout)
        return _decode_result(text)

    # -------------------------------------------------------------- page info

    async def page_state(self) -> dict[str, Any]:
        """URL, title and visible text in one round trip."""
        return await self.evaluate(
            "() => JSON.stringify({"
            "url: location.href, title: document.title, "
            "text: (document.body ? document.body.innerText : '')"
            "})"
        )

    async def console_errors(self) -> list[str]:
        text = await self.call("browser_console_messages", {}, timeout=30.0)
        return [line for line in text.splitlines() if "error" in line.lower()]

    async def storage_state(self) -> dict[str, Any]:
        """Cookies + origin storage, for persisting a logged-in session."""
        return await self.run_code(
            "async (page) => JSON.stringify(await page.context().storageState())"
        )

    # --------------------------------------------------------------- locating

    async def resolve(
        self,
        candidates: list[str],
        timeout: float = 10.0,
        require_visible: bool = True,
    ) -> dict[str, Any]:
        """Find the first candidate selector that matches, waiting for it to appear.

        One round trip resolves the whole ordered candidate list, so trying six
        selector strategies costs the same as trying one. Returns
        `{selector, count, visible}` or `{selector: None}` when nothing matched.
        """
        if not self.has("browser_run_code_unsafe"):
            return await self._resolve_without_eval(candidates, timeout, require_visible)

        code = _RESOLVER_JS % {
            "selectors": json.dumps(candidates),
            "timeout_ms": int(timeout * 1000),
            "require_visible": "true" if require_visible else "false",
        }
        try:
            return await self.run_code(code, timeout=timeout + 20.0)
        except ToolError as exc:
            raise InfraError(f"element resolution failed: {exc}") from exc

    async def _resolve_without_eval(
        self, candidates: list[str], timeout: float, require_visible: bool
    ) -> dict[str, Any]:
        """Fallback when arbitrary-code execution is disabled on the server.

        Slower (one probe per candidate) but keeps the deterministic path
        working rather than silently handing the step to the LLM.
        """
        per_candidate = max(timeout / max(len(candidates), 1), 1.0)
        for selector in candidates:
            try:
                await self.call(
                    "browser_wait_for", {"time": 0}, timeout=5.0
                )  # cheap settle
                await self.call(
                    "browser_hover",
                    {"target": selector, "element": "probe"},
                    timeout=per_candidate + 5.0,
                )
                return {"selector": selector, "count": 1, "visible": True}
            except ToolError as exc:
                if "strict mode violation" in str(exc).lower():
                    return {"selector": selector, "count": 2, "visible": True,
                            "ambiguous": str(exc)}
                continue
        return {"selector": None, "count": 0, "visible": False}


# The resolver runs inside the Playwright server process. Selectors are injected
# as a JSON literal, so nothing a flow file writes can break out of the string.
_RESOLVER_JS = """
async (page) => {
  const selectors = %(selectors)s;
  const deadline = Date.now() + %(timeout_ms)d;
  const requireVisible = %(require_visible)s;
  const MAX_INSPECT = 20;
  let lastError = null;
  while (true) {
    for (const selector of selectors) {
      try {
        const locator = page.locator(selector);
        const total = await locator.count();
        if (total === 0) continue;

        // Ambiguity is judged on *visible* matches only. Responsive layouts
        // routinely render the same control twice (desktop + mobile, sticky +
        // inline header) with one copy hidden; treating that as ambiguous would
        // make the tool unusable on real applications.
        const visibleIndexes = [];
        for (let i = 0; i < Math.min(total, MAX_INSPECT); i++) {
          try { if (await locator.nth(i).isVisible()) visibleIndexes.push(i); } catch (e) {}
        }

        // Always pin to a concrete index, even when there is exactly one match
        // right now. Between resolving an element and acting on it, a live app
        // can render a second copy (sticky headers, hydration, a re-render on
        // input) -- an unpinned selector would then trip Playwright's strict
        // mode and report a phantom failure.
        if (requireVisible) {
          if (visibleIndexes.length === 0) continue;
          const index = visibleIndexes[0];
          return JSON.stringify({
            selector: selector + ' >> nth=' + index,
            count: visibleIndexes.length, total, visible: true, index,
          });
        }
        return JSON.stringify({
          selector: selector + ' >> nth=0',
          count: total, total, visible: visibleIndexes.length > 0, index: 0,
        });
      } catch (e) {
        lastError = String(e && e.message ? e.message : e);
      }
    }
    if (Date.now() >= deadline) break;
    await page.waitForTimeout(150);
  }
  return JSON.stringify({ selector: null, count: 0, total: 0, visible: false, error: lastError });
}
"""


def _decode_result(text: str) -> Any:
    """Pull the value out of an MCP text response and JSON-decode it.

    Playwright MCP wraps results in a `### Result` markdown block and the value
    itself is JSON-encoded; our JS helpers return JSON strings, so the payload
    is decoded twice.
    """
    match = _RESULT_BLOCK.search(text)
    payload = (match.group(1) if match else text).strip()
    if not payload:
        return None
    try:
        decoded = json.loads(payload)
    except json.JSONDecodeError:
        return payload
    if isinstance(decoded, str):
        try:
            return json.loads(decoded)
        except json.JSONDecodeError:
            return decoded
    return decoded


def tool_error_status(exc: BaseException) -> str:
    """Map a raised error to a step status ("failed" vs "errored")."""
    if isinstance(exc, ToolError):
        return classify(TestFailure(str(exc)) if _looks_like_app_fault(str(exc)) else exc)
    return classify(exc)


def _looks_like_app_fault(message: str) -> bool:
    lowered = message.lower()
    return any(
        marker in lowered
        for marker in (
            "strict mode violation", "waiting for", "resolved to 0 elements",
            "not visible", "not enabled", "not attached", "intercepts pointer",
            "timeout", "no element", "did not find some options",
        )
    )
