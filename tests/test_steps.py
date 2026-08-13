from agent import steps as S
from agent.steps import parse_step


def op(text: str) -> str:
    return parse_step(text).op


def test_navigation_forms():
    assert op("Go to /login") == S.OP_NAVIGATE
    assert op("Navigate to https://x.com") == S.OP_NAVIGATE
    assert op("Open /checkout") == S.OP_NAVIGATE
    assert parse_step("Go to /login").value == "/login"
    assert op("Reload") == S.OP_RELOAD
    assert op("Go back") == S.OP_BACK


def test_fill_variants_agree():
    a = parse_step('Fill "Email" with "x@y.com"')
    b = parse_step('Type "x@y.com" into "Email"')
    assert a.op == b.op == S.OP_FILL
    assert a.target.description == b.target.description == "Email"
    assert a.value == b.value == "x@y.com"


def test_press_vs_click_disambiguation():
    assert op("Press Enter") == S.OP_PRESS
    assert parse_step("Press Enter").value == "Enter"
    assert parse_step('Press "Control+A"').value == "Control+A"
    assert parse_step("Press ctrl+s").value == "Control+s"
    # A quoted non-key argument is a button, not a keystroke.
    assert op('Press "Sign in"') == S.OP_CLICK


def test_assertions():
    negative = parse_step('Expect not to see "Error"')
    assert negative.op == S.OP_ASSERT_TEXT and negative.negate
    assert parse_step('Expect to not see "Error"').negate
    assert not parse_step('Expect to see "Welcome"').negate

    url = parse_step('Expect URL to contain "/dashboard"')
    assert url.op == S.OP_ASSERT_URL and url.mode == "contains" and url.value == "/dashboard"
    assert parse_step('Expect URL to be "https://x.com"').mode == "equals"
    assert parse_step('Verify title to start with "Home"').mode == "starts_with"

    value = parse_step('Expect "Email" to have value "a@b.com"')
    assert value.op == S.OP_ASSERT_VALUE and value.value == "a@b.com"

    state = parse_step('Expect "Submit" to be disabled')
    assert state.op == S.OP_ASSERT_STATE and state.mode == "disabled"


def test_modifiers_anywhere_outside_quotes():
    mid = parse_step('Fill "Search" (first) with "x"')
    assert mid.op == S.OP_FILL and mid.target.nth == 0 and mid.value == "x"

    end = parse_step('Click "Delete" (last)')
    assert end.target.last is True

    nth = parse_step('Click "Row" (3rd)')
    assert nth.target.nth == 2

    # A parenthesised value inside quotes is data, not a modifier.
    literal = parse_step('Fill "Note" with "(first)"')
    assert literal.value == "(first)" and literal.target.nth is None


def test_within_scoping():
    step = parse_step('Within "Order summary": Expect to see "Tax"')
    assert step.op == S.OP_ASSERT_TEXT
    assert step.target.scope == "Order summary"
    assert step.value == "Tax"

    click = parse_step('Within "Sidebar": Click "Settings"')
    assert click.target.scope == "Sidebar" and click.target.description == "Settings"


def test_capture_and_waits():
    cap = parse_step('Capture "Order total" as order_total')
    assert cap.op == S.OP_CAPTURE and cap.var == "order_total"

    assert parse_step("Wait 3 seconds").number == 3.0
    assert op('Wait for "Dashboard"') == S.OP_WAIT_TEXT
    assert op('Wait until "Spinner" disappears') == S.OP_WAIT_GONE


def test_explicit_selectors_pass_through():
    step = parse_step("Click css=#submit")
    assert step.op == S.OP_CLICK
    assert step.target.is_explicit


def test_unrecognised_falls_back_to_llm():
    assert op("Frobnicate the widget until it sings") == S.OP_LLM
    assert not parse_step("Frobnicate the widget").is_deterministic


def test_every_example_vocabulary_line_is_deterministic():
    """The documented vocabulary must never silently need the LLM."""
    documented = [
        "Go to /login",
        'Click "Sign in"',
        'Fill "Email" with "a@b.com"',
        'Select "India" from "Country"',
        'Check "I agree"',
        'Uncheck "Subscribe"',
        "Press Enter",
        'Hover over "Profile"',
        'Wait for "Dashboard"',
        'Expect to see "Welcome"',
        'Expect not to see "Error"',
        'Expect URL to contain "/home"',
        'Capture "Total" as total',
        'Upload "file.pdf" to "Attachment"',
        "Scroll to bottom",
        "Accept the dialog",
        "Expect no console errors",
        "Take screenshot",
    ]
    undetermined = [line for line in documented if parse_step(line).op == S.OP_LLM]
    assert undetermined == []
