"""Execute one parsed step against a live browser, deterministically."""

from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urljoin

from . import steps as S
from .browser import Browser, ToolError, tool_error_status
from .config import RunConfig
from .errors import ConfigError, InfraError, TestFailure
from .flows import Flow
from .locators import Target, candidates, describe
from .steps import Step

_VAR = re.compile(r"\{\{\s*([A-Za-z_][A-Za-z0-9_.]*)\s*\}\}")

# Ops whose failure is unambiguously the application's fault. Everything else
# is classified from the error text.
_STATUS_PASSED = "passed"
_STATUS_FAILED = "failed"
_STATUS_ERRORED = "errored"
_STATUS_SKIPPED = "skipped"


@dataclass
class StepOutcome:
    step: Step
    status: str
    reason: str | None = None
    detail: str | None = None
    duration: float = 0.0
    captured: tuple[str, str] | None = None
    engine: str = "deterministic"
    screenshot: str | None = None

    @property
    def ok(self) -> bool:
        return self.status == _STATUS_PASSED


@dataclass
class ExecutionContext:
    flow: Flow
    config: RunConfig
    captured: dict[str, str] = field(default_factory=dict)

    @property
    def base_url(self) -> str | None:
        return self.flow.base_url or self.config.base_url


class Executor:
    def __init__(self, browser: Browser, context: ExecutionContext, llm_fallback=None) -> None:
        self.browser = browser
        self.ctx = context
        self.llm_fallback = llm_fallback

    # ------------------------------------------------------------ variables

    def substitute(self, text: str | None) -> str | None:
        """Resolve `{{name}}` (captured or flow var) and `{{env.NAME}}`.

        Bare names never reach `os.environ` -- only the explicitly declared
        `env:`/`secrets:` names are readable, and only via the `env.` prefix.
        A typo therefore fails loudly instead of typing a host environment
        variable into a live application.
        """
        if text is None:
            return None
        missing: list[str] = []

        def replace(match: re.Match) -> str:
            name = match.group(1)
            if name.startswith("env."):
                return self.ctx.config.resolve_env(name[4:])
            if name in self.ctx.captured:
                return self.ctx.captured[name]
            if name in self.ctx.flow.vars:
                return str(self.ctx.flow.vars[name])
            missing.append(name)
            return match.group(0)

        resolved = _VAR.sub(replace, text)
        if missing:
            names = ", ".join(f"{{{{{m}}}}}" for m in missing)
            # A variable that never resolves is a defect in the flow file, not a
            # regression in the application -- so it is an error, not a failure.
            raise ConfigError(
                f"unresolved variable(s) {names}: not captured earlier in this flow "
                f"and not defined in the flow's `vars:`. For an environment "
                f"variable use {{{{env.NAME}}}} and declare NAME in regression.yaml."
            )
        return resolved

    def redact(self, text: str | None) -> str | None:
        return self.ctx.config.secrets.redact(text)

    def contains_secret(self, text: str | None) -> bool:
        if not text:
            return False
        return self.redact(text) != text

    # -------------------------------------------------------------- dispatch

    async def run(self, step: Step, timeout: float) -> StepOutcome:
        started = time.monotonic()
        try:
            outcome = await self._dispatch(step, timeout)
        except TestFailure as exc:
            outcome = StepOutcome(step, _STATUS_FAILED, reason=self.redact(str(exc)))
        except (InfraError, ConfigError) as exc:
            outcome = StepOutcome(step, _STATUS_ERRORED, reason=self.redact(str(exc)))
        except ToolError as exc:
            status = tool_error_status(exc)
            outcome = StepOutcome(step, status, reason=self.redact(_tidy(str(exc))))
        except Exception as exc:  # noqa: BLE001
            outcome = StepOutcome(
                step, tool_error_status(exc),
                reason=self.redact(f"{type(exc).__name__}: {exc}"),
            )
        outcome.duration = time.monotonic() - started
        return outcome

    async def _dispatch(self, step: Step, timeout: float) -> StepOutcome:
        handler = getattr(self, f"_op_{step.op}", None)
        if handler is None:
            return await self._op_llm(step, timeout)
        return await handler(step, timeout)

    # ------------------------------------------------------------ navigation

    def _absolute_url(self, raw: str) -> str:
        target = self.substitute(raw) or ""
        if re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]*://", target):
            return target
        base = self.ctx.base_url
        if not base:
            raise TestFailure(
                f"'{target}' is a relative path but no base_url is set "
                f"(add `base_url:` to the flow or regression.yaml)"
            )
        # Same rule Playwright's own baseURL uses, so a path behaves the way
        # anyone who has written a Playwright test expects.
        return urljoin(base if base.endswith("/") or "/" not in base[8:] else base + "/", target)

    async def _op_navigate(self, step: Step, timeout: float) -> StepOutcome:
        url = self._absolute_url(step.value or "")
        await self.browser.call("browser_navigate", {"url": url}, timeout=timeout)
        return StepOutcome(step, _STATUS_PASSED, detail=url)

    async def _op_reload(self, step: Step, timeout: float) -> StepOutcome:
        state = await self.browser.page_state()
        await self.browser.call("browser_navigate", {"url": state["url"]}, timeout=timeout)
        return StepOutcome(step, _STATUS_PASSED)

    async def _op_back(self, step: Step, timeout: float) -> StepOutcome:
        await self.browser.call("browser_navigate_back", {}, timeout=timeout)
        return StepOutcome(step, _STATUS_PASSED)

    # ---------------------------------------------------------- element ops

    async def _locate(self, step: Step, timeout: float, require_visible: bool = True) -> str:
        assert step.target is not None
        target = Target(
            description=self.substitute(step.target.description) or "",
            scope=self.substitute(step.target.scope),
            nth=step.target.nth,
            last=step.target.last,
        )
        options = candidates(target, S.kind_for(step))
        result = await self.browser.resolve(options, timeout=timeout, require_visible=require_visible)
        selector = result.get("selector")
        if not selector:
            raise TestFailure(
                f"could not find {describe(target)} on the page "
                f"(tried {len(options)} selector strategies)"
            )
        count = int(result.get("count") or 1)
        if count > 1 and target.nth is None and not target.last:
            raise TestFailure(
                f"{describe(target)} matches {count} elements -- ambiguous. "
                f"Disambiguate with `(first)`, `(last)`, `(2nd)`, a `Within \"...\":` "
                f"prefix, or an explicit selector."
            )
        return selector

    async def _op_click(self, step: Step, timeout: float, **kwargs) -> StepOutcome:
        selector = await self._locate(step, timeout)
        await self.browser.call(
            "browser_click",
            {"target": selector, "element": describe(step.target), **kwargs},
            timeout=timeout,
        )
        return StepOutcome(step, _STATUS_PASSED, detail=selector)

    async def _op_double_click(self, step: Step, timeout: float) -> StepOutcome:
        return await self._op_click(step, timeout, doubleClick=True)

    async def _op_right_click(self, step: Step, timeout: float) -> StepOutcome:
        return await self._op_click(step, timeout, button="right")

    async def _op_hover(self, step: Step, timeout: float) -> StepOutcome:
        selector = await self._locate(step, timeout)
        await self.browser.call(
            "browser_hover", {"target": selector, "element": describe(step.target)}, timeout=timeout
        )
        return StepOutcome(step, _STATUS_PASSED, detail=selector)

    async def _op_fill(self, step: Step, timeout: float) -> StepOutcome:
        selector = await self._locate(step, timeout)
        value = self.substitute(step.value) or ""
        await self.browser.call(
            "browser_type",
            {"target": selector, "element": describe(step.target), "text": value},
            timeout=timeout,
        )
        detail = self.redact(f"{selector} <- {value}")
        return StepOutcome(step, _STATUS_PASSED, detail=detail)

    async def _op_clear(self, step: Step, timeout: float) -> StepOutcome:
        selector = await self._locate(step, timeout)
        await self.browser.call(
            "browser_type",
            {"target": selector, "element": describe(step.target), "text": ""},
            timeout=timeout,
        )
        return StepOutcome(step, _STATUS_PASSED, detail=selector)

    async def _op_select(self, step: Step, timeout: float) -> StepOutcome:
        selector = await self._locate(step, timeout)
        value = self.substitute(step.value) or ""
        await self.browser.call(
            "browser_select_option",
            {"target": selector, "element": describe(step.target), "values": [value]},
            timeout=timeout,
        )
        return StepOutcome(step, _STATUS_PASSED, detail=f"{selector} <- {value}")

    async def _set_checked(self, step: Step, timeout: float, checked: bool) -> StepOutcome:
        selector = await self._locate(step, timeout)
        current = await self.browser.evaluate(
            "(element) => JSON.stringify({checked: !!(element.checked "
            "?? element.getAttribute('aria-checked') === 'true')})",
            target=selector, element=describe(step.target), timeout=timeout,
        )
        if bool(current.get("checked")) != checked:
            await self.browser.call(
                "browser_click", {"target": selector, "element": describe(step.target)},
                timeout=timeout,
            )
        return StepOutcome(step, _STATUS_PASSED, detail=selector)

    async def _op_check(self, step: Step, timeout: float) -> StepOutcome:
        return await self._set_checked(step, timeout, True)

    async def _op_uncheck(self, step: Step, timeout: float) -> StepOutcome:
        return await self._set_checked(step, timeout, False)

    async def _op_press(self, step: Step, timeout: float) -> StepOutcome:
        await self.browser.call("browser_press_key", {"key": step.value}, timeout=timeout)
        return StepOutcome(step, _STATUS_PASSED, detail=step.value)

    async def _op_upload(self, step: Step, timeout: float) -> StepOutcome:
        selector = await self._locate(step, timeout, require_visible=False)
        path = Path(self.substitute(step.value) or "")
        if not path.is_absolute():
            path = (self.ctx.flow.path.parent / path).resolve()
        if not path.is_file():
            raise TestFailure(f"upload file does not exist: {path}")
        code = (
            "async (page) => { await page.locator(%s).setInputFiles(%s); return "
            '"ok"; }' % (json.dumps(selector), json.dumps([str(path)]))
        )
        await self.browser.run_code(code, timeout=timeout + 10)
        return StepOutcome(step, _STATUS_PASSED, detail=f"{selector} <- {path.name}")

    # ---------------------------------------------------------------- waits

    async def _op_wait_time(self, step: Step, timeout: float) -> StepOutcome:
        await self.browser.call(
            "browser_wait_for", {"time": step.number}, timeout=(step.number or 0) + 15
        )
        return StepOutcome(step, _STATUS_PASSED)

    async def _op_wait_text(self, step: Step, timeout: float) -> StepOutcome:
        text = self.substitute(step.value) or ""
        await self.browser.call("browser_wait_for", {"text": text}, timeout=timeout + 15)
        return StepOutcome(step, _STATUS_PASSED, detail=self.redact(text))

    async def _op_wait_gone(self, step: Step, timeout: float) -> StepOutcome:
        text = self.substitute(step.value) or ""
        await self.browser.call("browser_wait_for", {"textGone": text}, timeout=timeout + 15)
        return StepOutcome(step, _STATUS_PASSED, detail=self.redact(text))

    # ----------------------------------------------------------- assertions

    async def _scoped_text(self, step: Step, timeout: float) -> str:
        scope = self.substitute(step.target.scope) if step.target else None
        if not scope:
            state = await self.browser.page_state()
            return state.get("text") or ""
        result = await self.browser.resolve(
            candidates(Target(scope), "any"), timeout=timeout
        )
        selector = result.get("selector")
        if not selector:
            raise TestFailure(f'could not find the container "{scope}" to assert within')
        return await self.browser.evaluate(
            "(element) => JSON.stringify(element.innerText || element.textContent || '')",
            target=selector, element=f'container "{scope}"', timeout=timeout,
        )

    async def _op_assert_text(self, step: Step, timeout: float) -> StepOutcome:
        expected = self.substitute(step.value) or ""
        deadline = time.monotonic() + timeout
        found = False
        haystack = ""
        while True:
            haystack = await self._scoped_text(step, timeout)
            found = expected.casefold() in (haystack or "").casefold()
            # A positive assertion polls until the text shows up; a negative one
            # only passes if the text stays absent, so it must not exit early.
            if found != step.negate or time.monotonic() >= deadline:
                break
            await self.browser.call("browser_wait_for", {"time": 0.3}, timeout=15)

        if found and step.negate:
            return StepOutcome(step, _STATUS_FAILED,
                               reason=self.redact(f'expected NOT to see "{expected}", but it is on the page'))
        if not found and not step.negate:
            return StepOutcome(step, _STATUS_FAILED,
                               reason=self.redact(f'expected to see "{expected}", but it is not on the page'),
                               detail=self.redact(_excerpt(haystack)))
        return StepOutcome(step, _STATUS_PASSED, detail=self.redact(expected))

    def _compare(self, actual: str, expected: str, mode: str) -> bool:
        if mode == "contains":
            return expected.casefold() in actual.casefold()
        if mode == "starts_with":
            return actual.casefold().startswith(expected.casefold())
        if mode == "ends_with":
            return actual.casefold().endswith(expected.casefold())
        if mode == "matches":
            return re.search(expected, actual) is not None
        return actual == expected

    async def _op_assert_url(self, step: Step, timeout: float) -> StepOutcome:
        return await self._assert_page_field(step, timeout, "url")

    async def _op_assert_title(self, step: Step, timeout: float) -> StepOutcome:
        return await self._assert_page_field(step, timeout, "title")

    async def _assert_page_field(self, step: Step, timeout: float, field_name: str) -> StepOutcome:
        expected = self.substitute(step.value) or ""
        mode = step.mode or "contains"
        deadline = time.monotonic() + timeout
        actual = ""
        while True:
            state = await self.browser.page_state()
            actual = str(state.get(field_name) or "")
            ok = self._compare(actual, expected, mode) != step.negate
            if ok or time.monotonic() >= deadline:
                break
            await self.browser.call("browser_wait_for", {"time": 0.3}, timeout=15)
        if not ok:
            negation = "not " if step.negate else ""
            return StepOutcome(
                step, _STATUS_FAILED,
                reason=self.redact(
                    f'expected {field_name} {negation}to {mode.replace("_", " ")} "{expected}", '
                    f'but {field_name} is "{actual}"'
                ),
            )
        return StepOutcome(step, _STATUS_PASSED, detail=self.redact(actual))

    async def _op_assert_value(self, step: Step, timeout: float) -> StepOutcome:
        selector = await self._locate(step, timeout)
        expected = self.substitute(step.value) or ""
        actual = await self.browser.evaluate(
            "(element) => JSON.stringify(element.value ?? element.getAttribute('value') "
            "?? element.innerText ?? '')",
            target=selector, element=describe(step.target), timeout=timeout,
        )
        if str(actual) != expected:
            return StepOutcome(
                step, _STATUS_FAILED,
                reason=self.redact(f'expected value "{expected}", found "{actual}"'),
            )
        return StepOutcome(step, _STATUS_PASSED, detail=self.redact(expected))

    async def _op_assert_state(self, step: Step, timeout: float) -> StepOutcome:
        want = step.mode or "visible"
        require_visible = want in {"visible", "enabled", "editable"} and not step.negate
        selector = await self._locate(step, timeout, require_visible=require_visible)
        state = await self.browser.run_code(
            "async (page) => { const l = page.locator(%s).first(); return JSON.stringify({"
            "visible: await l.isVisible().catch(() => false), "
            "enabled: await l.isEnabled().catch(() => false), "
            "editable: await l.isEditable().catch(() => false), "
            "checked: await l.isChecked().catch(() => false)}); }" % json.dumps(selector),
            timeout=timeout + 10,
        )
        truth = {
            "visible": bool(state.get("visible")),
            "hidden": not bool(state.get("visible")),
            "enabled": bool(state.get("enabled")),
            "disabled": not bool(state.get("enabled")),
            "editable": bool(state.get("editable")),
            "checked": bool(state.get("checked")),
            "unchecked": not bool(state.get("checked")),
        }[want]
        if truth == step.negate:
            negation = "not " if step.negate else ""
            return StepOutcome(
                step, _STATUS_FAILED,
                reason=f"expected {describe(step.target)} {negation}to be {want}, actual state: "
                       f"{', '.join(k for k, v in state.items() if v) or 'none'}",
            )
        return StepOutcome(step, _STATUS_PASSED, detail=selector)

    async def _op_assert_no_console_errors(self, step: Step, timeout: float) -> StepOutcome:
        errors = await self.browser.console_errors()
        if errors:
            joined = "; ".join(errors[:3])
            return StepOutcome(
                step, _STATUS_FAILED,
                reason=self.redact(f"{len(errors)} console error(s): {_excerpt(joined, 300)}"),
            )
        return StepOutcome(step, _STATUS_PASSED)

    # --------------------------------------------------------------- capture

    async def _op_capture(self, step: Step, timeout: float) -> StepOutcome:
        selector = await self._locate(step, timeout)
        value = await self.browser.evaluate(
            "(element) => JSON.stringify(element.value ?? element.innerText "
            "?? element.textContent ?? '')",
            target=selector, element=describe(step.target), timeout=timeout,
        )
        value = "" if value is None else str(value).strip()
        if not value:
            return StepOutcome(
                step, _STATUS_FAILED,
                reason=f"{describe(step.target)} was found but is empty, nothing to capture",
            )
        self.ctx.captured[step.var] = value
        if _looks_secret(step.var):
            self.ctx.config.secrets.add(value)
        return StepOutcome(
            step, _STATUS_PASSED,
            captured=(step.var, self.redact(value)),
            detail=selector,
        )

    # ----------------------------------------------------------------- misc

    async def _op_screenshot(self, step: Step, timeout: float) -> StepOutcome:
        name = self.substitute(step.value) or f"{self.ctx.flow.slug}-manual"
        path = await self.take_screenshot(name)
        return StepOutcome(step, _STATUS_PASSED, screenshot=path, detail=path)

    async def _op_scroll(self, step: Step, timeout: float) -> StepOutcome:
        js = {
            "top": "() => { window.scrollTo(0, 0); return 'ok'; }",
            "up": "() => { window.scrollBy(0, -window.innerHeight); return 'ok'; }",
            "down": "() => { window.scrollBy(0, window.innerHeight); return 'ok'; }",
            "bottom": "() => { window.scrollTo(0, document.body.scrollHeight); return 'ok'; }",
        }[step.mode or "bottom"]
        await self.browser.evaluate(js, timeout=timeout)
        return StepOutcome(step, _STATUS_PASSED)

    async def _op_dialog(self, step: Step, timeout: float) -> StepOutcome:
        args: dict[str, Any] = {"accept": step.mode == "accept"}
        if step.value:
            args["promptText"] = self.substitute(step.value)
        await self.browser.call("browser_handle_dialog", args, timeout=timeout)
        return StepOutcome(step, _STATUS_PASSED)

    # -------------------------------------------------------- LLM fallback

    async def _op_llm(self, step: Step, timeout: float) -> StepOutcome:
        if self.llm_fallback is None:
            return StepOutcome(
                step, _STATUS_ERRORED,
                reason="step is not in the supported step vocabulary and the LLM "
                       "fallback is disabled (--no-llm-fallback). Rewrite it using a "
                       "supported phrasing -- see input/README.md.",
                engine="none",
            )
        resolved = self.substitute(step.raw)
        if self.contains_secret(resolved):
            return StepOutcome(
                step, _STATUS_ERRORED,
                reason="step contains a secret value and could not be parsed "
                       "deterministically; refusing to send it to the LLM fallback. "
                       "Rewrite it using a supported step phrasing.",
                engine="none",
            )
        outcome = await self.llm_fallback(step, resolved, self.ctx, timeout)
        outcome.engine = "llm"
        return outcome

    # ------------------------------------------------------------ artefacts

    async def take_screenshot(self, name: str) -> str | None:
        """Capture a screenshot and return the path it *actually* landed at.

        The MCP server resolves relative filenames against its own output
        directory, which is not always where we think it is -- so the path is
        verified on disk before it goes anywhere near a report.
        """
        safe = re.sub(r"[^A-Za-z0-9._-]+", "-", name).strip("-") or "screenshot"
        filename = f"{safe}.png"
        # Absolute, because the server resolves a relative filename against its
        # own working directory -- which is how failure screenshots used to end
        # up somewhere other than the path printed in the report.
        destination = self.ctx.config.screenshots_dir / filename
        destination.parent.mkdir(parents=True, exist_ok=True)
        try:
            response = await self.browser.call(
                "browser_take_screenshot",
                {"filename": str(destination), "scale": "css"},
                timeout=45.0,
            )
        except Exception:  # noqa: BLE001 - evidence capture must never fail a run
            return None
        return _verify_screenshot(response, filename, self.ctx.config)


def _verify_screenshot(response: str, filename: str, config: RunConfig) -> str | None:
    search: list[Path] = []
    for match in re.findall(r"\(([^)]+\.(?:png|jpe?g|webp))\)", response):
        search.append(Path(match.lstrip("./")))
    search += [
        config.screenshots_dir / filename,
        config.output_dir / filename,
        config.project_root / filename,
        Path.cwd() / filename,
    ]
    for candidate in search:
        path = candidate if candidate.is_absolute() else (config.project_root / candidate)
        if path.is_file():
            try:
                return str(path.relative_to(config.project_root))
            except ValueError:
                return str(path)
    return None


def _looks_secret(name: str) -> bool:
    lowered = name.lower()
    return any(h in lowered for h in ("password", "passwd", "secret", "token", "api_key", "apikey"))


def _excerpt(text: str, limit: int = 160) -> str:
    flat = " ".join((text or "").split())
    return flat[:limit] + ("..." if len(flat) > limit else "")


def _tidy(message: str) -> str:
    """Trim Playwright's multi-line error blocks down to the useful first lines."""
    lines = [line for line in message.splitlines() if line.strip()]
    cleaned = [line for line in lines if not line.strip().startswith(("###", "```", "- waiting"))]
    return _excerpt(" ".join(cleaned[:4]), 400)
