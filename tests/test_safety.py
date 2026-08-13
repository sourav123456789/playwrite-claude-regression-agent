"""Variable resolution, secret redaction, and failure classification."""

import pytest

from agent.config import RunConfig, SecretRegistry
from agent.errors import ConfigError, InfraError, TestFailure, classify
from agent.executor import ExecutionContext, Executor
from agent.flows import Flow


def make_executor(tmp_path, env=(), secrets=(), flow_vars=None, captured=None):
    config = RunConfig(
        project_root=tmp_path,
        input_dir=tmp_path,
        output_dir=tmp_path / "out",
        auth_dir=tmp_path / ".auth",
        env_allowlist=frozenset(env),
        secret_names=frozenset(secrets),
        secrets=SecretRegistry(),
    )
    config.register_declared_secrets()
    flow = Flow(name="F", path=tmp_path / "f.yml", steps=("Go to /",), vars=flow_vars or {})
    ctx = ExecutionContext(flow=flow, config=config)
    ctx.captured.update(captured or {})
    return Executor(browser=None, context=ctx)


def test_bare_variable_never_reads_the_environment(tmp_path, monkeypatch):
    """The old resolver would happily substitute PATH or an API key."""
    monkeypatch.setenv("PATH_LIKE_SECRET", "super-secret")
    executor = make_executor(tmp_path)
    with pytest.raises(ConfigError, match="unresolved variable"):
        executor.substitute("Fill x with {{PATH_LIKE_SECRET}}")


def test_env_reference_requires_declaration(tmp_path, monkeypatch):
    monkeypatch.setenv("UNDECLARED", "value")
    executor = make_executor(tmp_path)
    with pytest.raises(ConfigError, match="not a declared environment variable"):
        executor.substitute("{{env.UNDECLARED}}")


def test_declared_env_resolves(tmp_path, monkeypatch):
    monkeypatch.setenv("BASE_PATH", "/app")
    executor = make_executor(tmp_path, env=["BASE_PATH"])
    assert executor.substitute("Go to {{env.BASE_PATH}}/home") == "Go to /app/home"


def test_declared_but_unset_env_is_a_clear_error(tmp_path, monkeypatch):
    monkeypatch.delenv("NOT_SET_ANYWHERE", raising=False)
    executor = make_executor(tmp_path, env=["NOT_SET_ANYWHERE"])
    with pytest.raises(ConfigError, match="is not set"):
        executor.substitute("{{env.NOT_SET_ANYWHERE}}")


def test_captured_and_flow_vars_resolve(tmp_path):
    executor = make_executor(tmp_path, flow_vars={"plan": "gold"}, captured={"total": "42.00"})
    assert executor.substitute("{{plan}} costs {{total}}") == "gold costs 42.00"


def test_secrets_are_redacted_by_value_not_by_name(tmp_path, monkeypatch):
    monkeypatch.setenv("LOGIN_PWD", "hunter2-very-secret")
    executor = make_executor(tmp_path, secrets=["LOGIN_PWD"])
    resolved = executor.substitute('Fill "Password" with "{{env.LOGIN_PWD}}"')
    assert "hunter2-very-secret" in resolved  # the browser gets the real value
    # ...but nothing we emit does, regardless of which field it travels through.
    assert "hunter2-very-secret" not in executor.redact(resolved)
    assert executor.redact("error near hunter2-very-secret here") == "error near *** here"
    assert executor.contains_secret(resolved)


def test_short_values_are_not_registered_as_secrets(tmp_path):
    """Redacting a 2-character value would scrub half of every report."""
    registry = SecretRegistry()
    registry.add("ab")
    assert registry.redact("ab cd") == "ab cd"


def test_classification_separates_app_faults_from_harness_faults():
    assert classify(TestFailure("nope")) == "failed"
    assert classify(InfraError("nope")) == "errored"
    assert classify(Exception("strict mode violation: resolved to 2 elements")) == "failed"
    assert classify(Exception("Timeout 5000ms exceeded waiting for locator")) == "failed"

    # The exact failure that made every historical report untrustworthy.
    assert classify(Exception("Your credit balance is too low to access the API")) == "errored"
    assert classify(Exception("net::ERR_NAME_NOT_RESOLVED")) == "errored"
    assert classify(Exception("Connection closed")) == "errored"

    # Unknown errors default to "errored": a false regression alert is worse.
    assert classify(Exception("something nobody has seen before")) == "errored"
