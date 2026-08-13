"""Reports: human markdown, machine JSON, and JUnit XML for CI."""

from __future__ import annotations

import json
import shutil
from datetime import datetime
from pathlib import Path
from xml.etree import ElementTree as ET

from .errors import ConfigError
from .runner import (
    STATUS_ERRORED,
    STATUS_FAILED,
    STATUS_PASSED,
    STATUS_SKIPPED,
    FlowResult,
    SuiteResult,
)

_ICON = {
    STATUS_PASSED: "PASS",
    STATUS_FAILED: "FAIL",
    STATUS_ERRORED: "ERROR",
    STATUS_SKIPPED: "SKIP",
}


def _redact(suite: SuiteResult, text: str | None) -> str:
    if text is None:
        return ""
    if suite.config is not None:
        return suite.config.secrets.redact(text) or ""
    return text


def _totals_line(suite: SuiteResult) -> str:
    return (
        f"{suite.count(STATUS_PASSED)} passed, "
        f"{suite.count(STATUS_FAILED)} failed, "
        f"{suite.count(STATUS_ERRORED)} errored, "
        f"{suite.count(STATUS_SKIPPED)} skipped, "
        f"{len(suite.results)} total in {suite.duration:.1f}s"
    )


# ------------------------------------------------------------------ markdown


def render_markdown(suite: SuiteResult) -> str:
    lines = [
        f"# Regression report — {datetime.now():%Y-%m-%d %H:%M}",
        "",
        f"- Started (UTC): {suite.started_at}",
        f"- Duration: {suite.duration:.1f}s",
    ]
    if suite.config is not None:
        cfg = suite.config
        lines += [
            f"- Environment: {cfg.environment or 'default'}",
            f"- Base URL: {cfg.base_url or '(per flow)'}",
            f"- Browser: {cfg.browser.browser}"
            f"{' headless' if cfg.browser.headless else ' headed'}"
            f", isolated={cfg.browser.isolated}",
        ]
    llm_steps = sum(
        1 for r in suite.results for o in r.outcomes if o.engine == "llm"
    )
    if llm_steps:
        lines.append(
            f"- **{llm_steps} step(s) ran through the LLM fallback** and may not be "
            f"reproducible; see the `llm` markers below."
        )
    lines += ["", "| Flow | File | Status | Steps | Time |", "|---|---|---|---|---|"]
    for result in suite.results:
        counts = result.counts
        summary = (
            f"{counts[STATUS_PASSED]}/{len(result.outcomes)} passed"
            if result.outcomes else "-"
        )
        lines.append(
            f"| {result.flow.display_name} | `{_rel(result)}` | "
            f"{_ICON[result.status]} | {summary} | {result.duration:.1f}s |"
        )
    lines.append("")

    for result in suite.results:
        lines.append(f"## {result.flow.display_name} — {_ICON[result.status]}")
        lines.append("")
        if result.flow.description:
            lines.append(f"_{result.flow.description}_")
            lines.append("")
        meta = [f"file: `{_rel(result)}`"]
        if result.flow.auth:
            meta.append(f"auth: `{result.flow.auth}`")
        if result.flow.tags:
            meta.append("tags: " + ", ".join(f"`{t}`" for t in sorted(result.flow.tags)))
        if result.attempts > 1:
            meta.append(f"attempts: {result.attempts}")
        lines.append(" · ".join(meta))
        lines.append("")
        if result.message:
            lines.append(f"> {_redact(suite, result.message)}")
            lines.append("")
        for outcome in result.outcomes:
            lines.append(_markdown_step(suite, outcome))
        if result.screenshot:
            lines.append("")
            lines.append(f"Screenshot at failure: `{result.screenshot}`")
        lines.append("")

    lines += ["---", "", _totals_line(suite)]
    return "\n".join(lines)


def _markdown_step(suite: SuiteResult, outcome) -> str:
    bits = [f"- `{_ICON[outcome.status]}` {_redact(suite, outcome.step.raw)}"]
    if outcome.engine == "llm":
        bits.append(" _(llm fallback)_")
    if outcome.duration >= 0.05:
        bits.append(f" _{outcome.duration:.1f}s_")
    if outcome.captured:
        name, value = outcome.captured
        bits.append(f' — captured `{name}` = "{_redact(suite, value)}"')
    if outcome.reason:
        bits.append(f" — {_redact(suite, outcome.reason)}")
    return "".join(bits)


def _rel(result: FlowResult) -> str:
    return result.flow.path.name if result.flow.path else "-"


# ---------------------------------------------------------------------- json


def render_json(suite: SuiteResult) -> str:
    payload = {
        "started_at": suite.started_at,
        "duration_seconds": round(suite.duration, 3),
        "environment": suite.config.environment if suite.config else None,
        "totals": {
            status: suite.count(status)
            for status in (STATUS_PASSED, STATUS_FAILED, STATUS_ERRORED, STATUS_SKIPPED)
        },
        "exit_code": suite.exit_code,
        "flows": [
            {
                "name": r.flow.name,
                "case": r.flow.case_name,
                "file": str(r.flow.path),
                "tags": sorted(r.flow.tags),
                "auth": r.flow.auth,
                "status": r.status,
                "attempts": r.attempts,
                "duration_seconds": round(r.duration, 3),
                "screenshot": r.screenshot,
                "message": _redact(suite, r.message) or None,
                "steps": [
                    {
                        "step": _redact(suite, o.step.raw),
                        "op": o.step.op,
                        "engine": o.engine,
                        "status": o.status,
                        "duration_seconds": round(o.duration, 3),
                        "reason": _redact(suite, o.reason) or None,
                        "detail": _redact(suite, o.detail) or None,
                        "captured": (
                            {"name": o.captured[0], "value": _redact(suite, o.captured[1])}
                            if o.captured else None
                        ),
                    }
                    for o in r.outcomes
                ],
            }
            for r in suite.results
        ],
    }
    return json.dumps(payload, indent=2)


# --------------------------------------------------------------------- junit


def render_junit(suite: SuiteResult) -> str:
    root = ET.Element("testsuites", {
        "name": "regression",
        "tests": str(len(suite.results)),
        "failures": str(suite.count(STATUS_FAILED)),
        "errors": str(suite.count(STATUS_ERRORED)),
        "skipped": str(suite.count(STATUS_SKIPPED)),
        "time": f"{suite.duration:.3f}",
    })
    suite_el = ET.SubElement(root, "testsuite", {
        "name": "flows",
        "tests": str(len(suite.results)),
        "failures": str(suite.count(STATUS_FAILED)),
        "errors": str(suite.count(STATUS_ERRORED)),
        "skipped": str(suite.count(STATUS_SKIPPED)),
        "time": f"{suite.duration:.3f}",
        "timestamp": suite.started_at,
    })
    for result in suite.results:
        case = ET.SubElement(suite_el, "testcase", {
            "name": result.flow.display_name,
            "classname": result.flow.path.stem if result.flow.path else "flow",
            "time": f"{result.duration:.3f}",
        })
        detail = _first_problem(suite, result)
        if result.status == STATUS_FAILED:
            ET.SubElement(case, "failure", {"message": detail, "type": "AssertionError"}).text = detail
        elif result.status == STATUS_ERRORED:
            ET.SubElement(case, "error", {"message": detail, "type": "InfraError"}).text = detail
        elif result.status == STATUS_SKIPPED:
            ET.SubElement(case, "skipped", {"message": _redact(suite, result.message)})
        ET.SubElement(case, "system-out").text = "\n".join(
            f"{_ICON[o.status]} {_redact(suite, o.step.raw)}"
            + (f" -- {_redact(suite, o.reason)}" if o.reason else "")
            for o in result.outcomes
        )
    ET.indent(root, space="  ")
    return ET.tostring(root, encoding="unicode", xml_declaration=True)


def _first_problem(suite: SuiteResult, result: FlowResult) -> str:
    for outcome in result.outcomes:
        if outcome.status in (STATUS_FAILED, STATUS_ERRORED):
            return _redact(suite, f"{outcome.step.raw}: {outcome.reason}")
    return _redact(suite, result.message) or result.status


# --------------------------------------------------------------------- write


def clean_output_dir(output_dir: Path, project_root: Path) -> int:
    """Empty the output directory before a run, so it only ever holds this run.

    Stale reports and screenshots from previous runs are worse than useless --
    someone reading `output/` cannot tell which failure screenshot belongs to
    which run, and a passing run leaves the previous run's evidence lying
    around looking current.

    `.gitkeep` files are recreated so the directory structure survives in git.
    Refuses to touch anything that is not obviously a scratch directory.
    """
    resolved = output_dir.resolve()
    forbidden = {
        Path("/"), Path.home().resolve(), project_root.resolve(), Path.cwd().resolve()
    }
    if resolved in forbidden or len(resolved.parts) <= 2:
        raise ConfigError(
            f"refusing to clean '{resolved}': it is a home, project or root directory, "
            f"not a disposable output directory. Point --output-dir somewhere "
            f"dedicated, or pass --no-clean."
        )
    if not resolved.exists():
        (resolved / "screenshots").mkdir(parents=True, exist_ok=True)
        return 0

    keepers = [p.relative_to(resolved) for p in resolved.rglob(".gitkeep")]
    removed = 0
    for entry in resolved.iterdir():
        try:
            if entry.is_dir() and not entry.is_symlink():
                removed += sum(
                    1 for p in entry.rglob("*") if p.is_file() and p.name != ".gitkeep"
                )
                shutil.rmtree(entry)
            else:
                entry.unlink()
                removed += entry.name != ".gitkeep"
        except OSError as exc:
            raise ConfigError(f"could not clean {entry}: {exc}") from exc

    (resolved / "screenshots").mkdir(parents=True, exist_ok=True)
    for keeper in keepers:
        target = resolved / keeper
        target.parent.mkdir(parents=True, exist_ok=True)
        target.touch()
    return removed


def write_reports(output_dir: Path, suite: SuiteResult, formats: set[str]) -> dict[str, Path]:
    output_dir.mkdir(parents=True, exist_ok=True)
    stamp = f"{datetime.now():%Y-%m-%d-%H%M%S}"
    renderers = {"md": render_markdown, "json": render_json, "junit": render_junit}
    extensions = {"md": "md", "json": "json", "junit": "xml"}

    written: dict[str, Path] = {}
    for fmt in sorted(formats):
        if fmt not in renderers:
            continue
        path = output_dir / f"regression-report-{stamp}.{extensions[fmt]}"
        counter = 2
        while path.exists():
            path = output_dir / f"regression-report-{stamp}-{counter}.{extensions[fmt]}"
            counter += 1
        path.write_text(renderers[fmt](suite))
        written[fmt] = path
    return written


def render_console_summary(suite: SuiteResult) -> str:
    rows = [
        (r.flow.display_name, r.flow.path.name if r.flow.path else "-",
         _ICON[r.status], f"{r.duration:.1f}s")
        for r in suite.results
    ]
    headers = ("Flow", "File", "Status", "Time")
    widths = [
        max(len(headers[i]), *(len(row[i]) for row in rows)) if rows else len(headers[i])
        for i in range(len(headers))
    ]

    def fmt(row) -> str:
        return "  ".join(str(cell).ljust(width) for cell, width in zip(row, widths))

    lines = [fmt(headers), fmt(["-" * w for w in widths])]
    lines += [fmt(row) for row in rows]
    lines += ["", _totals_line(suite)]
    return "\n".join(lines)
