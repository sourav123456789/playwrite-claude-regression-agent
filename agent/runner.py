"""Suite orchestration: isolation, auth reuse, retries, timing, artefacts."""

from __future__ import annotations

import asyncio
import json
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from itertools import groupby
from pathlib import Path

from .browser import Browser
from .config import AuthProfile, RunConfig
from .errors import ConfigError, InfraError
from .executor import ExecutionContext, Executor, StepOutcome
from .flows import Flow
from .steps import Step, parse_step, parse_steps

STATUS_PASSED = "passed"
STATUS_FAILED = "failed"
STATUS_ERRORED = "errored"
STATUS_SKIPPED = "skipped"

# Worst-first, so a suite's headline status is the most alarming thing in it.
_SEVERITY = {STATUS_ERRORED: 3, STATUS_FAILED: 2, STATUS_PASSED: 1, STATUS_SKIPPED: 0}


@dataclass
class FlowResult:
    flow: Flow
    status: str
    outcomes: list[StepOutcome] = field(default_factory=list)
    duration: float = 0.0
    attempts: int = 1
    screenshot: str | None = None
    started_at: str = ""
    message: str | None = None

    @property
    def counts(self) -> dict[str, int]:
        out = {STATUS_PASSED: 0, STATUS_FAILED: 0, STATUS_ERRORED: 0, STATUS_SKIPPED: 0}
        for outcome in self.outcomes:
            out[outcome.status] = out.get(outcome.status, 0) + 1
        return out


@dataclass
class SuiteResult:
    results: list[FlowResult] = field(default_factory=list)
    started_at: str = ""
    duration: float = 0.0
    config: RunConfig | None = None

    def count(self, status: str) -> int:
        return sum(1 for r in self.results if r.status == status)

    @property
    def exit_code(self) -> int:
        # 0 = clean, 1 = the app failed a check, 3 = the harness could not tell.
        # Distinct codes let CI treat "our test rig broke" differently from
        # "someone shipped a regression".
        if self.count(STATUS_ERRORED):
            return 3
        if self.count(STATUS_FAILED):
            return 1
        return 0


class Runner:
    def __init__(self, config: RunConfig, isolation: str = "context") -> None:
        self.config = config
        self.isolation = isolation  # "context" | "strict"
        self._auth_cache: dict[str, Path] = {}

    # ------------------------------------------------------------------ api

    async def run(self, flows: list[Flow]) -> SuiteResult:
        started = time.monotonic()
        suite = SuiteResult(
            started_at=datetime.now(timezone.utc).isoformat(timespec="seconds"),
            config=self.config,
        )
        workers = max(1, self.config.workers)
        partitions = [flows[i::workers] for i in range(workers)] if workers > 1 else [flows]
        partitions = [p for p in partitions if p]

        if len(partitions) == 1:
            suite.results = await self._run_partition(partitions[0], 0)
        else:
            gathered = await asyncio.gather(
                *(self._run_partition(part, i) for i, part in enumerate(partitions))
            )
            by_path = {(f.path, f.case_name): i for i, f in enumerate(flows)}
            merged = [r for group in gathered for r in group]
            merged.sort(key=lambda r: by_path.get((r.flow.path, r.flow.case_name), 0))
            suite.results = merged

        suite.duration = time.monotonic() - started
        return suite

    # ------------------------------------------------------------ internals

    async def _run_partition(self, flows: list[Flow], worker: int) -> list[FlowResult]:
        results: list[FlowResult] = []
        # Flows sharing an auth profile also share a browser: establishing a
        # logged-in session is the expensive part, so we do it once per group.
        keyed = sorted(flows, key=lambda f: f.auth or "")
        for auth_name, group in groupby(keyed, key=lambda f: f.auth or ""):
            group_flows = list(group)
            try:
                storage = await self._ensure_auth(auth_name, worker) if auth_name else None
            except Exception as exc:  # noqa: BLE001
                for flow in group_flows:
                    results.append(self._errored_flow(
                        flow, f"auth profile '{auth_name}' could not be established: {exc}"
                    ))
                continue

            browser = Browser(
                self.config.browser, self.config.screenshots_dir,
                storage_state=storage, cwd=self.config.project_root,
            )
            try:
                await browser.start()
            except InfraError as exc:
                for flow in group_flows:
                    results.append(self._errored_flow(flow, str(exc)))
                continue

            try:
                for index, flow in enumerate(group_flows):
                    if index and self.isolation == "strict":
                        await browser.restart()
                    result = await self._run_flow_with_retries(browser, flow, fresh=bool(index))
                    results.append(result)
                    self._print_progress(result, worker)
                    if self.config.fail_fast and result.status in (STATUS_FAILED, STATUS_ERRORED):
                        remaining = group_flows[index + 1:]
                        results.extend(
                            self._skipped_flow(f, "skipped: --fail-fast after an earlier failure")
                            for f in remaining
                        )
                        break
            finally:
                await browser.stop()
        return results

    async def _isolate(self, browser: Browser, keep_session: bool) -> None:
        """Reset per-flow browser state.

        A new tab alone is NOT isolation -- tabs share cookies and storage with
        the whole context. Anonymous flows therefore get cookies and web storage
        wiped; authenticated flows keep their session on purpose (they are all
        "logged in as the same user") and rely on --isolation strict for a hard
        reset between them.
        """
        try:
            await browser.call("browser_tabs", {"action": "new"}, timeout=30)
        except Exception:  # noqa: BLE001
            pass
        if keep_session:
            return
        try:
            await browser.run_code(
                "async (page) => { await page.context().clearCookies(); "
                "try { await page.evaluate(() => { localStorage.clear(); "
                "sessionStorage.clear(); }); } catch (e) {} return 'ok'; }",
                timeout=30,
            )
        except Exception:  # noqa: BLE001 - best effort; strict mode is the guarantee
            pass

    async def _run_flow_with_retries(self, browser: Browser, flow: Flow, fresh: bool) -> FlowResult:
        retries = flow.retries if flow.retries is not None else self.config.retries
        attempt = 0
        result: FlowResult | None = None
        while attempt <= retries:
            attempt += 1
            if fresh or attempt > 1:
                await self._isolate(browser, keep_session=bool(flow.auth))
            result = await self._run_flow(browser, flow)
            result.attempts = attempt
            if result.status in (STATUS_PASSED, STATUS_SKIPPED):
                return result
            if attempt <= retries:
                print(
                    f"  retrying {flow.display_name} (attempt {attempt + 1} of {retries + 1})",
                    file=sys.stderr,
                )
        return result

    async def _run_flow(self, browser: Browser, flow: Flow) -> FlowResult:
        started_wall = datetime.now(timezone.utc).isoformat(timespec="seconds")
        started = time.monotonic()

        if flow.skip:
            return FlowResult(
                flow=flow, status=STATUS_SKIPPED, started_at=started_wall,
                message=f"skipped: {flow.skip}",
                outcomes=[
                    StepOutcome(parse_step(raw), STATUS_SKIPPED, reason=flow.skip)
                    for raw in flow.steps
                ],
            )

        ctx = ExecutionContext(flow=flow, config=self.config)
        executor = Executor(browser, ctx, llm_fallback=self._llm_fallback(browser))
        step_timeout = flow.step_timeout or self.config.step_timeout
        flow_deadline = started + (flow.flow_timeout or self.config.flow_timeout)

        outcomes: list[StepOutcome] = []
        status = STATUS_PASSED
        screenshot: str | None = None
        message: str | None = None

        # --- setup: a precondition, so its failure is an error, not a regression
        for raw in flow.setup:
            outcome = await executor.run(parse_step(raw), step_timeout)
            if not outcome.ok:
                outcome.status = STATUS_ERRORED
                outcome.reason = f"setup step failed: {outcome.reason}"
                outcomes.append(outcome)
                screenshot = await executor.take_screenshot(f"{flow.slug}-setup-failure")
                await self._teardown(executor, flow, step_timeout, outcomes)
                return FlowResult(
                    flow=flow, status=STATUS_ERRORED, outcomes=outcomes,
                    duration=time.monotonic() - started, screenshot=screenshot,
                    started_at=started_wall, message="setup failed",
                )
            outcomes.append(outcome)

        # --- the flow itself
        parsed = parse_steps(flow.steps)
        for index, step in enumerate(parsed):
            if time.monotonic() > flow_deadline:
                status = STATUS_ERRORED
                message = (
                    f"flow exceeded its time budget of "
                    f"{flow.flow_timeout or self.config.flow_timeout:.0f}s"
                )
                outcomes.append(StepOutcome(step, STATUS_ERRORED, reason=message))
                outcomes.extend(
                    StepOutcome(s, STATUS_SKIPPED) for s in parsed[index + 1:]
                )
                break

            outcome = await executor.run(step, step_timeout)
            outcomes.append(outcome)
            if outcome.ok:
                continue

            status = _worse(status, outcome.status)
            if screenshot is None:
                screenshot = await executor.take_screenshot(f"{flow.slug}-step-{index + 1}")
                outcome.screenshot = screenshot
            if not flow.continue_on_failure:
                outcomes.extend(StepOutcome(s, STATUS_SKIPPED) for s in parsed[index + 1:])
                break

        await self._teardown(executor, flow, step_timeout, outcomes)
        return FlowResult(
            flow=flow, status=status, outcomes=outcomes,
            duration=time.monotonic() - started, screenshot=screenshot,
            started_at=started_wall, message=message,
        )

    async def _teardown(
        self, executor: Executor, flow: Flow, timeout: float, outcomes: list[StepOutcome]
    ) -> None:
        """Teardown always runs and never changes the verdict.

        Cleanup that fails after a genuine regression must not overwrite the
        regression with a cleanup error -- but it is still recorded so nobody
        wonders why the test data is dirty.
        """
        for raw in flow.teardown:
            try:
                outcome = await executor.run(parse_step(raw), timeout)
            except Exception as exc:  # noqa: BLE001
                outcome = StepOutcome(parse_step(raw), STATUS_ERRORED, reason=str(exc))
            if not outcome.ok:
                outcome.reason = f"teardown (does not affect the verdict): {outcome.reason}"
            outcome.status = STATUS_SKIPPED if not outcome.ok else STATUS_PASSED
            outcomes.append(outcome)

    # --------------------------------------------------------------- auth

    async def _ensure_auth(self, name: str, worker: int) -> Path:
        if name in self._auth_cache:
            return self._auth_cache[name]
        profile = self.config.auth_profiles.get(name)
        if profile is None:
            available = ", ".join(sorted(self.config.auth_profiles)) or "(none defined)"
            raise ConfigError(
                f"flow requires auth profile '{name}' but it is not defined in "
                f"regression.yaml. Defined profiles: {available}"
            )
        path = Path(profile.storage_state)
        if profile.reuse and path.is_file():
            self._auth_cache[name] = path
            return path

        print(f"  establishing auth profile '{name}'...", file=sys.stderr)
        state = await self._login(profile)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(state, indent=2))
        # Cookies for a live session -- keep them off group-readable disks.
        try:
            path.chmod(0o600)
        except OSError:
            pass
        self._auth_cache[name] = path
        return path

    async def _login(self, profile: AuthProfile) -> dict:
        flow = Flow(
            name=f"auth:{profile.name}",
            path=self.config.project_root / f"auth-{profile.name}.yml",
            steps=profile.steps,
            base_url=profile.base_url or self.config.base_url,
        )
        browser = Browser(
            self.config.browser, self.config.screenshots_dir,
            storage_state=None, cwd=self.config.project_root,
        )
        await browser.start()
        try:
            ctx = ExecutionContext(flow=flow, config=self.config)
            executor = Executor(browser, ctx, llm_fallback=self._llm_fallback(browser))
            for raw in profile.steps:
                outcome = await executor.run(parse_step(raw), self.config.step_timeout)
                if not outcome.ok:
                    shot = await executor.take_screenshot(f"auth-{profile.name}-failure")
                    where = f" (screenshot: {shot})" if shot else ""
                    raise InfraError(f"login step '{raw}' failed: {outcome.reason}{where}")
            state = await browser.storage_state()
            if not isinstance(state, dict) or not state.get("cookies"):
                raise InfraError(
                    "login completed but the browser stored no cookies -- the session "
                    "would not survive, so the profile was not saved"
                )
            return state
        finally:
            await browser.stop()

    # ---------------------------------------------------------------- misc

    def _llm_fallback(self, browser: Browser):
        if not self.config.llm_fallback:
            return None
        try:
            from .llm import LLMFallback

            return LLMFallback(
                browser.tools, self.config.model, self.config.max_tool_calls,
                verbose=self.config.verbose,
            )
        except InfraError:
            # No API key: deterministic steps still run, unparseable ones are
            # reported as errors explaining exactly why.
            return None

    def _errored_flow(self, flow: Flow, message: str) -> FlowResult:
        return FlowResult(
            flow=flow, status=STATUS_ERRORED, message=message,
            started_at=datetime.now(timezone.utc).isoformat(timespec="seconds"),
            outcomes=[StepOutcome(parse_step(r), STATUS_SKIPPED) for r in flow.steps],
        )

    def _skipped_flow(self, flow: Flow, message: str) -> FlowResult:
        return FlowResult(
            flow=flow, status=STATUS_SKIPPED, message=message,
            started_at=datetime.now(timezone.utc).isoformat(timespec="seconds"),
            outcomes=[StepOutcome(parse_step(r), STATUS_SKIPPED) for r in flow.steps],
        )

    def _print_progress(self, result: FlowResult, worker: int) -> None:
        tag = f"[w{worker}] " if self.config.workers > 1 else ""
        marks = {STATUS_PASSED: "PASS", STATUS_FAILED: "FAIL",
                 STATUS_ERRORED: "ERROR", STATUS_SKIPPED: "SKIP"}
        print(f"{tag}{marks[result.status]:5}  {result.flow.display_name}  "
              f"({result.duration:.1f}s, {result.attempts} attempt"
              f"{'s' if result.attempts > 1 else ''})")
        if result.status in (STATUS_FAILED, STATUS_ERRORED):
            for outcome in result.outcomes:
                if outcome.status in (STATUS_FAILED, STATUS_ERRORED):
                    print(f"       at: {outcome.step.raw}")
                    print(f"       {outcome.reason}")
                    break
            if result.screenshot:
                print(f"       screenshot: {result.screenshot}")


def _worse(current: str, candidate: str) -> str:
    return candidate if _SEVERITY[candidate] > _SEVERITY[current] else current
