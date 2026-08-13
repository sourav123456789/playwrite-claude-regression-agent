"""Command line entry point: `python -m agent.cli`."""

from __future__ import annotations

import argparse
import asyncio
import shutil
import sys
from pathlib import Path

from dotenv import load_dotenv

if __package__ in (None, ""):  # `python agent/cli.py` and IDE run buttons
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agent.config import ConfigError, find_config_file, load_config, override
from agent.errors import FlowFileError
from agent.flows import Flow, discover_flow_files, load_flows, select
from agent.report import clean_output_dir, render_console_summary, write_reports
from agent.runner import STATUS_ERRORED, STATUS_FAILED, Runner
from agent.steps import OP_LLM, parse_steps

PROJECT_ROOT = Path(__file__).resolve().parent.parent

EXIT_OK = 0
EXIT_TEST_FAILURES = 1
EXIT_BAD_USAGE = 2
EXIT_INFRA = 3


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m agent.cli",
        description="Run YAML regression flows against a real browser via Playwright MCP.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "Exit codes:\n"
            "  0  everything passed\n"
            "  1  the application under test failed a check\n"
            "  2  bad usage or invalid configuration\n"
            "  3  the harness itself could not complete a check (browser, API, network)\n"
        ),
    )
    parser.add_argument("filter", nargs="?", help="only run flows whose filename or name contains this")
    parser.add_argument("--config", help="path to regression.yaml (default: auto-discover)")
    parser.add_argument("--env", dest="environment", help="environment name from `environments:`")
    parser.add_argument("--input-dir", help="directory of flow YAML files")
    parser.add_argument("--output-dir", help="directory for reports and screenshots")
    parser.add_argument("--base-url", help="override base_url for every flow")

    parser.add_argument("--tag", action="append", default=[], help="only run flows with this tag (repeatable)")
    parser.add_argument("--exclude-tag", action="append", default=[], help="skip flows with this tag (repeatable)")
    parser.add_argument("--shard", help="run a slice of the suite, e.g. 2/5")

    parser.add_argument("--retries", type=int, help="re-run a failing flow this many times")
    parser.add_argument("--step-timeout", type=float, help="seconds allowed per step")
    parser.add_argument("--flow-timeout", type=float, help="seconds allowed per flow")
    parser.add_argument("--workers", type=int, help="run this many browsers in parallel")
    parser.add_argument("--fail-fast", action="store_true", help="stop after the first failing flow")
    parser.add_argument("--isolation", choices=("context", "strict"), default="context",
                        help="'context' clears cookies/storage between flows (default); "
                             "'strict' restarts the browser for every flow")

    parser.add_argument("--headed", action="store_true", help="show the browser window")
    parser.add_argument("--browser", dest="browser_browser", help="chrome, firefox, webkit, msedge")
    parser.add_argument("--device", dest="browser_device", help='emulate a device, e.g. "iPhone 15"')
    parser.add_argument("--viewport", dest="browser_viewport", help='viewport size, e.g. "1440x900"')

    parser.add_argument("--no-llm-fallback", action="store_true",
                        help="fail unparseable steps instead of handing them to the LLM")
    parser.add_argument("--model", help="Anthropic model for the LLM fallback")
    parser.add_argument("--report", default="md,json,junit",
                        help="comma-separated report formats: md, json, junit (default: all)")
    parser.add_argument("--refresh-auth", action="store_true",
                        help="re-run login flows instead of reusing saved auth state")
    parser.add_argument("--no-clean", action="store_true",
                        help="keep previous reports and screenshots (the output directory "
                             "is emptied before every run by default)")
    parser.add_argument("--list", action="store_true", help="list the selected flows and exit")
    parser.add_argument("--check", action="store_true",
                        help="validate flow files and report unparseable steps, without a browser")
    parser.add_argument("-v", "--verbose", action="store_true")
    return parser


def _parse_shard(value: str | None) -> tuple[int, int] | None:
    if not value:
        return None
    try:
        index, total = (int(part) for part in value.split("/", 1))
    except ValueError as exc:
        raise ConfigError(f"--shard must look like 2/5, got {value!r}") from exc
    if not 1 <= index <= total:
        raise ConfigError(f"--shard index must be between 1 and {total}, got {index}")
    return index, total


def _collect_flows(input_dir: Path) -> tuple[list[Flow], list[str]]:
    flows: list[Flow] = []
    problems: list[str] = []
    for path in discover_flow_files(input_dir):
        try:
            flows.extend(load_flows(path))
        except FlowFileError as exc:
            problems.append(str(exc))
    return flows, problems


def _check_only(flows: list[Flow], problems: list[str]) -> int:
    for problem in problems:
        print(f"INVALID  {problem}", file=sys.stderr)
    unparsed = 0
    for flow in flows:
        for step in parse_steps(flow.steps + flow.setup + flow.teardown):
            if step.op == OP_LLM:
                unparsed += 1
                print(f"LLM-ONLY {flow.path.name}: {step.raw}")
    print()
    print(f"{len(flows)} flow(s) validated, {len(problems)} invalid file(s), "
          f"{unparsed} step(s) with no deterministic handler")
    if problems:
        return EXIT_BAD_USAGE
    return EXIT_OK


async def main_async(args: argparse.Namespace) -> int:
    load_dotenv(PROJECT_ROOT / ".env")

    try:
        config_path = find_config_file(PROJECT_ROOT, args.config)
        config = load_config(PROJECT_ROOT, config_path, args.environment)
        config = override(
            config,
            input_dir=Path(args.input_dir) if args.input_dir else None,
            output_dir=Path(args.output_dir) if args.output_dir else None,
            base_url=args.base_url,
            name_filter=args.filter,
            tags=frozenset(args.tag) if args.tag else None,
            exclude_tags=frozenset(args.exclude_tag) if args.exclude_tag else None,
            shard=_parse_shard(args.shard),
            retries=args.retries,
            step_timeout=args.step_timeout,
            flow_timeout=args.flow_timeout,
            workers=args.workers,
            fail_fast=True if args.fail_fast else None,
            llm_fallback=False if args.no_llm_fallback else None,
            model=args.model,
            verbose=True if args.verbose else None,
            clean_output=False if args.no_clean else None,
            browser_headless=False if args.headed else None,
            browser_browser=args.browser_browser,
            browser_device=args.browser_device,
            browser_viewport=args.browser_viewport,
        )
    except ConfigError as exc:
        print(f"Configuration error: {exc}", file=sys.stderr)
        return EXIT_BAD_USAGE

    try:
        flows, problems = _collect_flows(config.input_dir)
    except FlowFileError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return EXIT_BAD_USAGE

    if args.check:
        return _check_only(flows, problems)

    selected = select(flows, config.name_filter, config.tags, config.exclude_tags, config.shard)

    if args.list:
        for flow in selected:
            tags = f"  [{', '.join(sorted(flow.tags))}]" if flow.tags else ""
            print(f"{flow.path.name:34} {flow.display_name}{tags}")
        print(f"\n{len(selected)} flow(s) selected of {len(flows)}")
        return EXIT_OK

    # A malformed flow file is an infrastructure problem, not a passing suite:
    # never let a suite go green because a file failed to parse.
    for problem in problems:
        print(f"Invalid flow file: {problem}", file=sys.stderr)

    if not selected:
        criteria = args.filter or ", ".join(args.tag) or "the given filters"
        print(f"No flows matched {criteria} in {config.input_dir}/", file=sys.stderr)
        return EXIT_BAD_USAGE if not problems else EXIT_INFRA

    if shutil.which("npx") is None:
        print("Error: `npx` is not on PATH. Install Node.js to run the Playwright MCP server.",
              file=sys.stderr)
        return EXIT_INFRA

    if args.refresh_auth:
        for profile in config.auth_profiles.values():
            if profile.storage_state and Path(profile.storage_state).exists():
                Path(profile.storage_state).unlink()

    # Cleaned here, after every check that could abort the run: a failed
    # preflight must never destroy the previous run's evidence.
    if config.clean_output:
        try:
            removed = clean_output_dir(config.output_dir, config.project_root)
        except ConfigError as exc:
            print(f"Configuration error: {exc}", file=sys.stderr)
            return EXIT_BAD_USAGE
        if removed:
            print(f"Cleaned {config.output_dir} ({removed} file(s) from previous runs)")

    runner = Runner(config, isolation=args.isolation)
    print(f"Running {len(selected)} flow(s) from {config.input_dir}"
          f"{' [' + config.environment + ']' if config.environment else ''}\n")
    suite = await runner.run(selected)

    formats = {f.strip() for f in args.report.split(",") if f.strip()}
    written = write_reports(config.output_dir, suite, formats)

    print()
    print(render_console_summary(suite))
    print()
    for fmt, path in written.items():
        print(f"{fmt:5} report: {path}")

    if problems:
        return EXIT_INFRA
    return suite.exit_code


def main() -> None:
    args = build_parser().parse_args()
    try:
        code = asyncio.run(main_async(args))
    except KeyboardInterrupt:
        print("\nInterrupted.", file=sys.stderr)
        code = 130
    sys.exit(code)


if __name__ == "__main__":
    main()
