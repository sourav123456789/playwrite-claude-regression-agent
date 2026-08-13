"""Failure taxonomy.

The single most important distinction in this tool: a *test failure* means the
application under test did something wrong; an *infrastructure error* means our
own harness (the API, the MCP server, the browser, the network, a bad flow file)
could not complete the check at all.

Conflating them is what makes a regression suite untrustworthy -- a report that
says "checkout FAILED" when the real cause was an expired API key trains people
to ignore the report.
"""

from __future__ import annotations

# Fragments that identify an error raised *by the page/app*, i.e. a real test
# failure. Playwright surfaces these as ordinary tool errors, so we match on the
# message. Ordering matters: checked before the infra patterns below.
_TEST_FAILURE_MARKERS = (
    "strict mode violation",
    "waiting for locator",
    "waiting for get",
    "element is not visible",
    "element is not enabled",
    "element is not attached",
    "element is outside of the viewport",
    "not a checkbox",
    "not a combobox",
    "did not find some options",
    "resolved to 0 elements",
    "no element matching",
    "intercepts pointer events",
    "timeout 5000ms exceeded",
    "timeout exceeded while waiting for event",
)

# Fragments that identify our own plumbing breaking.
_INFRA_MARKERS = (
    "credit balance",
    "rate limit",
    "rate_limit",
    "overloaded",
    "authentication_error",
    "invalid x-api-key",
    "permission_error",
    "connection closed",
    "connection reset",
    "broken pipe",
    "server disconnected",
    "closedresourceerror",
    "brokenresourceerror",
    "session closed",
    "target page, context or browser has been closed",
    "browser has been closed",
    "executable doesn't exist",
    "playwright install",
    "enoent",
    "econnrefused",
    "net::err_connection_refused",
    "net::err_name_not_resolved",
    "net::err_internet_disconnected",
    "net::err_proxy",
    "js-rpc",
    "task group",
    "cancel scope",
)


class FlowFileError(Exception):
    """A flow YAML file is malformed. Always an infrastructure error."""


class ConfigError(Exception):
    """The run configuration is unusable. Always an infrastructure error."""


class InfraError(Exception):
    """Harness/environment failure -- never counts as a test failure."""


class TestFailure(Exception):
    """The application under test failed a check."""

    __test__ = False  # not a pytest test class, despite the name


def classify(exc: BaseException) -> str:
    """Return "failed" (the app is at fault) or "errored" (we are at fault).

    Unknown errors are classified as "errored" on purpose: a false "errored"
    costs someone five minutes of investigation, while a false "failed" sends
    them hunting a regression that does not exist.
    """
    if isinstance(exc, TestFailure):
        return "failed"
    if isinstance(exc, (InfraError, ConfigError, FlowFileError)):
        return "errored"

    message = f"{type(exc).__name__}: {exc}".lower()
    for marker in _TEST_FAILURE_MARKERS:
        if marker in message:
            return "failed"
    for marker in _INFRA_MARKERS:
        if marker in message:
            return "errored"
    return "errored"
