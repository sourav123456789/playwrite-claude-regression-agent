import json
from pathlib import Path
from xml.etree import ElementTree as ET

import pytest

from agent.config import RunConfig, SecretRegistry
from agent.errors import ConfigError
from agent.executor import StepOutcome
from agent.flows import Flow
from agent.report import (
    clean_output_dir,
    render_json,
    render_junit,
    render_markdown,
    write_reports,
)
from agent.runner import FlowResult, SuiteResult
from agent.steps import parse_step


def build_suite(tmp_path):
    config = RunConfig(
        project_root=tmp_path, input_dir=tmp_path, output_dir=tmp_path / "out",
        auth_dir=tmp_path / ".auth", secrets=SecretRegistry(),
    )
    config.secrets.add("top-secret-token")

    passing = Flow(name="Login", path=tmp_path / "login.yml", steps=("Go to /",), tags=frozenset({"smoke"}))
    failing = Flow(name="Checkout", path=tmp_path / "checkout.yml", steps=("Click 'Pay'",))
    broken = Flow(name="Reports", path=tmp_path / "reports.yml", steps=("Go to /r",))

    suite = SuiteResult(started_at="2026-08-12T10:00:00+00:00", duration=12.5, config=config)
    suite.results = [
        FlowResult(flow=passing, status="passed", duration=3.0,
                   outcomes=[StepOutcome(parse_step("Go to /"), "passed", duration=1.0)]),
        FlowResult(flow=failing, status="failed", duration=4.0, screenshot="output/s.png",
                   outcomes=[StepOutcome(parse_step("Click 'Pay'"), "failed",
                                         reason="expected to see 'Receipt'")]),
        FlowResult(flow=broken, status="errored", duration=1.0,
                   outcomes=[StepOutcome(parse_step("Go to /r"), "errored",
                                         reason="leaked top-secret-token in the message")]),
    ]
    return suite


def test_exit_code_prefers_errors_over_failures(tmp_path):
    suite = build_suite(tmp_path)
    assert suite.exit_code == 3

    suite.results = [r for r in suite.results if r.status != "errored"]
    assert suite.exit_code == 1

    suite.results = [r for r in suite.results if r.status == "passed"]
    assert suite.exit_code == 0


def test_markdown_contains_verdicts_and_redacts(tmp_path):
    markdown = render_markdown(build_suite(tmp_path))
    assert "PASS" in markdown and "FAIL" in markdown and "ERROR" in markdown
    assert "1 passed, 1 failed, 1 errored" in markdown
    assert "top-secret-token" not in markdown and "***" in markdown


def test_json_is_machine_readable_and_redacted(tmp_path):
    payload = json.loads(render_json(build_suite(tmp_path)))
    assert payload["totals"] == {"passed": 1, "failed": 1, "errored": 1, "skipped": 0}
    assert payload["exit_code"] == 3
    assert [f["status"] for f in payload["flows"]] == ["passed", "failed", "errored"]
    assert "top-secret-token" not in json.dumps(payload)


def test_junit_distinguishes_failure_from_error(tmp_path):
    root = ET.fromstring(render_junit(build_suite(tmp_path)))
    cases = root.findall(".//testcase")
    assert len(cases) == 3
    assert cases[1].find("failure") is not None
    assert cases[1].find("error") is None
    assert cases[2].find("error") is not None
    assert root.get("failures") == "1" and root.get("errors") == "1"
    assert "top-secret-token" not in ET.tostring(root, encoding="unicode")


def test_clean_output_dir_removes_previous_artefacts(tmp_path):
    project = tmp_path / "project"
    output = project / "output"
    (output / "screenshots").mkdir(parents=True)
    (output / "regression-report-old.md").write_text("stale")
    (output / "regression-report-old.json").write_text("{}")
    (output / "screenshots" / "checkout-step-3.png").write_bytes(b"png")
    (output / "screenshots" / "page-snapshot.yml").write_text("- generic")
    (output / ".gitkeep").touch()
    (output / "screenshots" / ".gitkeep").touch()

    removed = clean_output_dir(output, project)

    assert removed == 4
    assert list(output.rglob("*.md")) == []
    assert list(output.rglob("*.png")) == []
    # Directory structure survives for git.
    assert (output / "screenshots").is_dir()
    assert (output / ".gitkeep").is_file()
    assert (output / "screenshots" / ".gitkeep").is_file()


def test_clean_output_dir_creates_a_missing_directory(tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    output = project / "output"
    assert clean_output_dir(output, project) == 0
    assert (output / "screenshots").is_dir()


def test_clean_output_dir_refuses_dangerous_targets(tmp_path):
    project = tmp_path / "project"
    (project / "keep.txt").parent.mkdir(parents=True)
    (project / "keep.txt").write_text("source code")

    for target in (project, Path.home(), Path("/")):
        with pytest.raises(ConfigError, match="refusing to clean"):
            clean_output_dir(target, project)

    assert (project / "keep.txt").is_file()


def test_write_reports_never_clobbers(tmp_path):
    suite = build_suite(tmp_path)
    first = write_reports(tmp_path / "out", suite, {"md", "json", "junit"})
    second = write_reports(tmp_path / "out", suite, {"md"})
    assert set(first) == {"md", "json", "junit"}
    assert first["md"] != second["md"]
    assert all(path.is_file() for path in (*first.values(), *second.values()))
