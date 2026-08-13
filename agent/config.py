"""Run configuration: `regression.yaml`, environments, auth profiles, secrets."""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

import yaml

from .errors import ConfigError

CONFIG_NAMES = ("regression.yaml", "regression.yml")

# Pinned on purpose. `@latest` means a publish by someone else silently changes
# how your regression suite behaves -- and tool names really do get renamed
# between versions.
DEFAULT_MCP_VERSION = "0.0.79"

_ENV_REF = re.compile(r"\{\{\s*env\.([A-Za-z_][A-Za-z0-9_]*)\s*\}\}")


class SecretRegistry:
    """Values that must never reach a report, a log line, or an LLM prompt.

    Redaction is by *value*, not by variable name: once a secret is registered
    its literal text is scrubbed from every string we emit, no matter which
    field it travelled through.
    """

    def __init__(self) -> None:
        self._values: set[str] = set()

    def add(self, value: str | None) -> None:
        # Very short values would scrub harmless substrings out of every report.
        if value and len(value) >= 4:
            self._values.add(value)

    def redact(self, text: str | None) -> str | None:
        if not text or not self._values:
            return text
        for value in sorted(self._values, key=len, reverse=True):
            text = text.replace(value, "***")
        return text

    def __len__(self) -> int:
        return len(self._values)


@dataclass(frozen=True)
class BrowserConfig:
    browser: str = "chrome"
    headless: bool = True
    isolated: bool = True
    viewport: str | None = "1280x720"
    device: str | None = None
    user_agent: str | None = None
    locale: str | None = None
    ignore_https_errors: bool = False
    proxy_server: str | None = None
    proxy_bypass: str | None = None
    test_id_attribute: str = "data-testid"
    timeout_action_ms: int = 10000
    timeout_navigation_ms: int = 60000
    timeout_settle_ms: int = 500
    grant_permissions: tuple[str, ...] = ()
    init_scripts: tuple[str, ...] = ()
    block_service_workers: bool = False
    no_sandbox: bool = False
    blocked_origins: str | None = None
    allowed_origins: str | None = None
    console_level: str | None = "error"
    # The deterministic executor never reads the accessibility snapshot the
    # MCP server would otherwise attach to (and write to disk for) every
    # navigate/click/type/etc. response -- it locates elements itself via
    # browser_evaluate. "none" stops that write-to-disk-on-every-action
    # behaviour, which is what filled output/screenshots/ with page-*.yml
    # files that were never actual screenshots. The LLM fallback still gets a
    # full tree because it calls the dedicated browser_snapshot tool
    # explicitly, which is unaffected by this setting.
    snapshot_mode: str = "none"
    extra_args: tuple[str, ...] = ()
    mcp_version: str = DEFAULT_MCP_VERSION

    def to_args(self, output_dir: Path, storage_state: Path | None) -> list[str]:
        args = ["--output-dir", str(output_dir.resolve())]
        if self.browser:
            args += ["--browser", self.browser]
        if self.headless:
            args.append("--headless")
        # --isolated and --storage-state go together: an in-memory profile
        # seeded from a saved auth state. Without --isolated the browser keeps a
        # profile on disk and flows leak state into each other.
        if self.isolated:
            args.append("--isolated")
        if storage_state is not None:
            args += ["--storage-state", str(Path(storage_state).resolve())]
        if self.device:
            args += ["--device", self.device]
        elif self.viewport:
            args += ["--viewport-size", self.viewport]
        if self.user_agent:
            args += ["--user-agent", self.user_agent]
        if self.ignore_https_errors:
            args.append("--ignore-https-errors")
        if self.proxy_server:
            args += ["--proxy-server", self.proxy_server]
        if self.proxy_bypass:
            args += ["--proxy-bypass", self.proxy_bypass]
        if self.test_id_attribute:
            args += ["--test-id-attribute", self.test_id_attribute]
        args += ["--timeout-action", str(self.timeout_action_ms)]
        args += ["--timeout-navigation", str(self.timeout_navigation_ms)]
        args += ["--timeout-settle", str(self.timeout_settle_ms)]
        if self.grant_permissions:
            args += ["--grant-permissions", *self.grant_permissions]
        for script in self.init_scripts:
            args += ["--init-script", str(Path(script).resolve())]
        if self.block_service_workers:
            args.append("--block-service-workers")
        if self.no_sandbox:
            args.append("--no-sandbox")
        if self.blocked_origins:
            args += ["--blocked-origins", self.blocked_origins]
        if self.allowed_origins:
            args += ["--allowed-origins", self.allowed_origins]
        if self.console_level:
            args += ["--console-level", self.console_level]
        if self.snapshot_mode:
            args += ["--snapshot-mode", self.snapshot_mode]
        args += list(self.extra_args)
        return args


@dataclass(frozen=True)
class AuthProfile:
    """A named logged-in state, established once and reused by many flows."""

    name: str
    steps: tuple[str, ...]
    base_url: str | None = None
    storage_state: Path | None = None
    reuse: bool = True  # reuse a storage state file from an earlier run if present


@dataclass(frozen=True)
class RunConfig:
    project_root: Path
    input_dir: Path
    output_dir: Path
    auth_dir: Path
    base_url: str | None = None
    environment: str | None = None

    browser: BrowserConfig = field(default_factory=BrowserConfig)
    auth_profiles: dict[str, AuthProfile] = field(default_factory=dict)

    # Selection
    name_filter: str | None = None
    tags: frozenset[str] = frozenset()
    exclude_tags: frozenset[str] = frozenset()
    shard: tuple[int, int] | None = None  # (index, total), 1-based index

    # Execution
    retries: int = 0
    step_timeout: float = 45.0
    flow_timeout: float = 900.0
    fail_fast: bool = False
    workers: int = 1
    # Wipe the output directory before each run so it only ever contains the
    # artefacts of the run you are looking at.
    clean_output: bool = True

    # LLM fallback
    llm_fallback: bool = True
    model: str = "claude-sonnet-4-5-20250929"
    max_tool_calls: int = 15

    # Variables
    env_allowlist: frozenset[str] = frozenset()
    secret_names: frozenset[str] = frozenset()
    secrets: SecretRegistry = field(default_factory=SecretRegistry)

    verbose: bool = False

    @property
    def screenshots_dir(self) -> Path:
        return self.output_dir / "screenshots"

    def resolve_env(self, name: str) -> str:
        """Resolve `{{env.NAME}}`.

        Only names the config explicitly declares are readable. Without this
        allowlist any typo'd variable in a flow file would happily resolve
        against the host environment and type PATH -- or an API key -- into a
        form field on a live application.
        """
        if name not in self.env_allowlist and name not in self.secret_names:
            raise ConfigError(
                f"'{name}' is not a declared environment variable. Add it to the "
                f"`env:` (or `secrets:`) list in regression.yaml before using "
                f"{{{{env.{name}}}}} in a flow."
            )
        value = os.environ.get(name)
        if value is None:
            raise ConfigError(
                f"environment variable {name} is declared in regression.yaml but "
                f"is not set in this environment"
            )
        if name in self.secret_names:
            self.secrets.add(value)
        return value

    def register_declared_secrets(self) -> None:
        for name in self.secret_names:
            self.secrets.add(os.environ.get(name))


def find_config_file(project_root: Path, explicit: str | None = None) -> Path | None:
    if explicit:
        path = Path(explicit)
        if not path.is_file():
            raise ConfigError(f"config file not found: {path}")
        return path
    for name in CONFIG_NAMES:
        candidate = project_root / name
        if candidate.is_file():
            return candidate
    return None


def _require_mapping(value: Any, where: str) -> dict:
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise ConfigError(f"{where} must be a mapping, got {type(value).__name__}")
    return value


def _str_list(value: Any, where: str) -> tuple[str, ...]:
    if value is None:
        return ()
    if isinstance(value, str):
        return (value,)
    if not isinstance(value, list) or any(not isinstance(v, str) for v in value):
        raise ConfigError(f"{where} must be a list of strings")
    return tuple(value)


def load_config(
    project_root: Path,
    config_path: Path | None = None,
    environment: str | None = None,
) -> RunConfig:
    """Build a RunConfig from `regression.yaml` (CLI flags are layered on top)."""
    raw: dict = {}
    if config_path is not None:
        try:
            raw = _require_mapping(yaml.safe_load(config_path.read_text()), str(config_path))
        except yaml.YAMLError as exc:
            raise ConfigError(f"{config_path}: invalid YAML: {exc}") from exc

    known = {
        "base_url", "input_dir", "output_dir", "auth_dir", "browser", "auth",
        "environments", "env", "secrets", "retries", "step_timeout",
        "flow_timeout", "llm_fallback", "model", "max_tool_calls", "workers",
        "clean_output",
    }
    unknown = set(raw) - known
    if unknown:
        raise ConfigError(
            f"{config_path}: unknown top-level key(s): {', '.join(sorted(unknown))}. "
            f"Known keys: {', '.join(sorted(known))}"
        )

    # Environment overlay (staging/prod/...): shallow-merged over the base.
    environments = _require_mapping(raw.get("environments"), "environments")
    if environment:
        if environment not in environments:
            available = ", ".join(sorted(environments)) or "(none defined)"
            raise ConfigError(f"unknown environment '{environment}'. Defined: {available}")
        overlay = _require_mapping(environments[environment], f"environments.{environment}")
        merged_browser = {**_require_mapping(raw.get("browser"), "browser"),
                          **_require_mapping(overlay.get("browser"), "browser")}
        raw = {**raw, **overlay, "browser": merged_browser}

    browser_raw = _require_mapping(raw.get("browser"), "browser")
    browser_fields = {f for f in BrowserConfig.__dataclass_fields__}
    unknown_browser = set(browser_raw) - browser_fields
    if unknown_browser:
        raise ConfigError(
            f"unknown browser option(s): {', '.join(sorted(unknown_browser))}. "
            f"Known: {', '.join(sorted(browser_fields))}"
        )
    for tuple_field in ("grant_permissions", "init_scripts", "extra_args"):
        if tuple_field in browser_raw:
            browser_raw[tuple_field] = _str_list(browser_raw[tuple_field], f"browser.{tuple_field}")
    browser = BrowserConfig(**browser_raw)

    auth_dir = Path(raw.get("auth_dir") or (project_root / ".auth"))
    profiles: dict[str, AuthProfile] = {}
    for name, spec in _require_mapping(raw.get("auth"), "auth").items():
        spec = _require_mapping(spec, f"auth.{name}")
        unknown_auth = set(spec) - {"steps", "base_url", "storage_state", "reuse"}
        if unknown_auth:
            raise ConfigError(f"auth.{name}: unknown key(s): {', '.join(sorted(unknown_auth))}")
        steps = _str_list(spec.get("steps"), f"auth.{name}.steps")
        if not steps:
            raise ConfigError(f"auth.{name}.steps must be a non-empty list of steps")
        profiles[name] = AuthProfile(
            name=name,
            steps=steps,
            base_url=spec.get("base_url"),
            storage_state=Path(spec["storage_state"]) if spec.get("storage_state") else auth_dir / f"{name}.json",
            reuse=bool(spec.get("reuse", True)),
        )

    env_allowlist = frozenset(_str_list(raw.get("env"), "env"))
    secret_names = frozenset(_str_list(raw.get("secrets"), "secrets"))

    config = RunConfig(
        project_root=project_root,
        input_dir=Path(raw.get("input_dir") or (project_root / "input")),
        output_dir=Path(raw.get("output_dir") or (project_root / "output")),
        auth_dir=auth_dir,
        base_url=raw.get("base_url"),
        environment=environment,
        browser=browser,
        auth_profiles=profiles,
        retries=int(raw.get("retries", 0)),
        step_timeout=float(raw.get("step_timeout", 45.0)),
        flow_timeout=float(raw.get("flow_timeout", 900.0)),
        llm_fallback=bool(raw.get("llm_fallback", True)),
        model=str(raw.get("model", "claude-sonnet-4-5-20250929")),
        max_tool_calls=int(raw.get("max_tool_calls", 15)),
        workers=int(raw.get("workers", 1)),
        clean_output=bool(raw.get("clean_output", True)),
        env_allowlist=env_allowlist,
        secret_names=secret_names,
    )
    config.register_declared_secrets()
    return config


def override(config: RunConfig, **kwargs: Any) -> RunConfig:
    """Apply CLI overrides, ignoring None (meaning "flag not passed")."""
    changes = {k: v for k, v in kwargs.items() if v is not None}
    browser_changes = {
        k[len("browser_"):]: changes.pop(k)
        for k in list(changes)
        if k.startswith("browser_")
    }
    if browser_changes:
        changes["browser"] = replace(config.browser, **browser_changes)
    return replace(config, **changes)


def env_references(text: str) -> list[str]:
    return _ENV_REF.findall(text)
