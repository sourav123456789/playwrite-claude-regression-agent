"""Flow files: strict schema validation, discovery, and data-driven expansion."""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Mapping

import yaml

from .errors import FlowFileError

FLOW_KEYS = {
    "name", "description", "base_url", "steps", "setup", "teardown", "tags",
    "vars", "auth", "retries", "step_timeout", "flow_timeout", "cases", "skip",
    "continue_on_failure",
}
CASE_KEYS = {"name", "vars", "tags", "skip"}


@dataclass(frozen=True)
class Flow:
    name: str
    path: Path
    steps: tuple[str, ...]
    setup: tuple[str, ...] = ()
    teardown: tuple[str, ...] = ()
    description: str | None = None
    base_url: str | None = None
    tags: frozenset[str] = frozenset()
    vars: Mapping[str, str] = field(default_factory=dict)
    auth: str | None = None
    retries: int | None = None
    step_timeout: float | None = None
    flow_timeout: float | None = None
    case_name: str | None = None
    skip: str | None = None
    continue_on_failure: bool = False

    @property
    def display_name(self) -> str:
        return f"{self.name} [{self.case_name}]" if self.case_name else self.name

    @property
    def slug(self) -> str:
        base = self.path.stem
        if self.case_name:
            safe = "".join(c if c.isalnum() else "-" for c in self.case_name).strip("-")
            return f"{base}-{safe}"
        return base


def _fail(path: Path, message: str) -> None:
    raise FlowFileError(f"{path}: {message}")


def _steps_list(value: Any, path: Path, where: str) -> tuple[str, ...]:
    if value is None:
        return ()
    # A bare string is the classic mistake -- `list("Go to /x")` would silently
    # become twelve single-character steps, so reject it loudly.
    if isinstance(value, str):
        _fail(path, f"'{where}' must be a list of steps, not a single string. "
                    f"Did you mean:\n  {where}:\n    - {value}")
    if not isinstance(value, list):
        _fail(path, f"'{where}' must be a list of steps, got {type(value).__name__}")
    steps: list[str] = []
    for i, item in enumerate(value, 1):
        if not isinstance(item, str):
            _fail(path, f"'{where}' item {i} must be a string, got "
                        f"{type(item).__name__} ({item!r}). Steps are plain English lines.")
        if not item.strip():
            _fail(path, f"'{where}' item {i} is empty")
        steps.append(item.strip())
    return tuple(steps)


def _vars_map(value: Any, path: Path, where: str) -> dict[str, str]:
    if value is None:
        return {}
    if not isinstance(value, dict):
        _fail(path, f"'{where}' must be a mapping of name -> value")
    out: dict[str, str] = {}
    for key, val in value.items():
        if not isinstance(key, str):
            _fail(path, f"'{where}' has a non-string key {key!r}")
        if isinstance(val, (dict, list)):
            _fail(path, f"'{where}.{key}' must be a scalar, got {type(val).__name__}")
        out[key] = "" if val is None else str(val)
    return out


def _tags(value: Any, path: Path, where: str) -> frozenset[str]:
    if value is None:
        return frozenset()
    if isinstance(value, str):
        return frozenset({value})
    if not isinstance(value, list) or any(not isinstance(v, str) for v in value):
        _fail(path, f"'{where}' must be a string or list of strings")
    return frozenset(value)


def _positive_number(value: Any, path: Path, where: str) -> float | None:
    if value is None:
        return None
    if not isinstance(value, (int, float)) or isinstance(value, bool) or value <= 0:
        _fail(path, f"'{where}' must be a positive number, got {value!r}")
    return float(value)


def load_flows(path: Path) -> list[Flow]:
    """Parse one flow file into one Flow per case (or a single Flow if no cases)."""
    try:
        raw = yaml.safe_load(path.read_text())
    except yaml.YAMLError as exc:
        raise FlowFileError(f"{path}: invalid YAML: {exc}") from exc
    except OSError as exc:
        raise FlowFileError(f"{path}: cannot read file: {exc}") from exc

    if raw is None:
        _fail(path, "file is empty")
    if not isinstance(raw, dict):
        _fail(path, f"top level must be a mapping of flow fields, got {type(raw).__name__}")

    unknown = set(raw) - FLOW_KEYS
    if unknown:
        _fail(path, f"unknown field(s): {', '.join(sorted(unknown))}. "
                    f"Known fields: {', '.join(sorted(FLOW_KEYS))}")

    name = raw.get("name")
    if not isinstance(name, str) or not name.strip():
        _fail(path, "missing required 'name' (a non-empty string)")

    steps = _steps_list(raw.get("steps"), path, "steps")
    if not steps:
        _fail(path, "'steps' is required and must contain at least one step")

    for scalar_field in ("description", "base_url", "auth", "skip"):
        value = raw.get(scalar_field)
        if value is not None and not isinstance(value, str):
            _fail(path, f"'{scalar_field}' must be a string, got {type(value).__name__}")

    retries = raw.get("retries")
    if retries is not None and (not isinstance(retries, int) or isinstance(retries, bool) or retries < 0):
        _fail(path, f"'retries' must be a non-negative integer, got {retries!r}")

    base = Flow(
        name=name.strip(),
        path=path,
        steps=steps,
        setup=_steps_list(raw.get("setup"), path, "setup"),
        teardown=_steps_list(raw.get("teardown"), path, "teardown"),
        description=raw.get("description"),
        base_url=raw.get("base_url"),
        tags=_tags(raw.get("tags"), path, "tags"),
        vars=_vars_map(raw.get("vars"), path, "vars"),
        auth=raw.get("auth"),
        retries=retries,
        step_timeout=_positive_number(raw.get("step_timeout"), path, "step_timeout"),
        flow_timeout=_positive_number(raw.get("flow_timeout"), path, "flow_timeout"),
        skip=raw.get("skip"),
        continue_on_failure=bool(raw.get("continue_on_failure", False)),
    )

    cases = raw.get("cases")
    if cases is None:
        return [base]
    if not isinstance(cases, list) or not cases:
        _fail(path, "'cases' must be a non-empty list of case mappings")

    flows: list[Flow] = []
    seen: set[str] = set()
    for i, case in enumerate(cases, 1):
        if not isinstance(case, dict):
            _fail(path, f"cases[{i}] must be a mapping, got {type(case).__name__}")
        unknown_case = set(case) - CASE_KEYS
        if unknown_case:
            _fail(path, f"cases[{i}]: unknown field(s): {', '.join(sorted(unknown_case))}")
        case_name = case.get("name") or f"case {i}"
        if not isinstance(case_name, str):
            _fail(path, f"cases[{i}].name must be a string")
        if case_name in seen:
            _fail(path, f"duplicate case name {case_name!r}")
        seen.add(case_name)
        flows.append(replace(
            base,
            case_name=case_name,
            vars={**base.vars, **_vars_map(case.get("vars"), path, f"cases[{i}].vars")},
            tags=base.tags | _tags(case.get("tags"), path, f"cases[{i}].tags"),
            skip=case.get("skip") or base.skip,
        ))
    return flows


def discover_flow_files(input_dir: Path) -> list[Path]:
    """Every *.yml/*.yaml under input_dir, recursively.

    Files and directories starting with `_` are skipped so shared fragments and
    scratch files can live alongside real flows.
    """
    if not input_dir.is_dir():
        raise FlowFileError(f"input directory does not exist: {input_dir}")
    files = {p for p in input_dir.rglob("*.yml")} | {p for p in input_dir.rglob("*.yaml")}
    keep = [
        p for p in files
        if not p.name.startswith("_")
        and not any(part.startswith("_") for part in p.relative_to(input_dir).parts[:-1])
    ]
    return sorted(keep)


def select(
    flows: list[Flow],
    name_filter: str | None = None,
    tags: frozenset[str] = frozenset(),
    exclude_tags: frozenset[str] = frozenset(),
    shard: tuple[int, int] | None = None,
) -> list[Flow]:
    """Filter by filename/name substring, tag include/exclude, then shard."""
    selected = flows
    if name_filter:
        needle = name_filter.lower()
        selected = [
            f for f in selected
            if needle in f.path.name.lower() or needle in f.display_name.lower()
        ]
    if tags:
        selected = [f for f in selected if f.tags & tags]
    if exclude_tags:
        selected = [f for f in selected if not (f.tags & exclude_tags)]
    if shard:
        index, total = shard
        # Deterministic round-robin: stable across machines because the input
        # list is already sorted by path, and independent of per-flow runtime.
        selected = [f for i, f in enumerate(selected) if i % total == index - 1]
    return selected
