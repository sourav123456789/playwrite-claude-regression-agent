"""Parse plain-English steps into typed, deterministic operations.

Anything this module recognises runs as real code -- same selectors, same
assertions, same verdict on every run. Only genuinely unrecognised lines fall
through to the LLM, and the report always says which path a step took.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from .locators import KIND_ANY, KIND_CHECKBOX, KIND_CLICKABLE, KIND_FIELD, KIND_SELECT, Target

# An argument is a quoted string (preferred) or a bare run of characters.
_QUOTED = r'"[^"]*"|\'[^\']*\''
_ARG = rf'(?:{_QUOTED}|[^"\']+?)'

_MODIFIERS = re.compile(
    r"\s*\((?:the\s+)?(first|last|\d+(?:st|nd|rd|th)?|#\d+)\)", re.IGNORECASE
)
_WITHIN = re.compile(rf'^\s*(?:within|inside|in)\s+({_ARG})\s*[:,]\s*(.+)$', re.IGNORECASE)

_MODIFIER_KEYS = {"control", "ctrl", "shift", "alt", "meta", "cmd", "command", "controlormeta"}
_NAMED_KEYS = {
    "enter", "tab", "escape", "esc", "backspace", "delete", "space", "home",
    "end", "pageup", "pagedown", "insert", "arrowup", "arrowdown", "arrowleft",
    "arrowright", "up", "down", "left", "right",
}

OP_NAVIGATE = "navigate"
OP_RELOAD = "reload"
OP_BACK = "back"
OP_CLICK = "click"
OP_DOUBLE_CLICK = "double_click"
OP_RIGHT_CLICK = "right_click"
OP_FILL = "fill"
OP_CLEAR = "clear"
OP_SELECT = "select"
OP_CHECK = "check"
OP_UNCHECK = "uncheck"
OP_HOVER = "hover"
OP_PRESS = "press"
OP_UPLOAD = "upload"
OP_WAIT_TEXT = "wait_text"
OP_WAIT_GONE = "wait_gone"
OP_WAIT_TIME = "wait_time"
OP_ASSERT_TEXT = "assert_text"
OP_ASSERT_URL = "assert_url"
OP_ASSERT_TITLE = "assert_title"
OP_ASSERT_VALUE = "assert_value"
OP_ASSERT_STATE = "assert_state"
OP_ASSERT_NO_CONSOLE_ERRORS = "assert_no_console_errors"
OP_CAPTURE = "capture"
OP_SCREENSHOT = "screenshot"
OP_SCROLL = "scroll"
OP_DIALOG = "dialog"
OP_LLM = "llm"

# Ops that only read state; used to decide whether a cached page snapshot is
# still valid and whether a step is safe to retry.
READ_ONLY_OPS = frozenset({
    OP_ASSERT_TEXT, OP_ASSERT_URL, OP_ASSERT_TITLE, OP_ASSERT_VALUE,
    OP_ASSERT_STATE, OP_ASSERT_NO_CONSOLE_ERRORS, OP_CAPTURE, OP_SCREENSHOT,
})


@dataclass(frozen=True)
class Step:
    raw: str
    op: str
    target: Target | None = None
    value: str | None = None
    var: str | None = None
    negate: bool = False
    mode: str | None = None
    number: float | None = None

    @property
    def is_deterministic(self) -> bool:
        return self.op != OP_LLM

    @property
    def is_read_only(self) -> bool:
        return self.op in READ_ONLY_OPS


def unquote(text: str) -> str:
    text = text.strip()
    if len(text) >= 2 and text[0] == text[-1] and text[0] in "\"'":
        return text[1:-1]
    return text


def _split_modifier(text: str) -> tuple[str, int | None, bool]:
    """Pull a trailing `(first)` / `(last)` / `(3rd)` off a step line.

    Done on the whole line before op matching, so every op accepts the same
    disambiguation syntax without each pattern having to allow for it, and it
    can sit wherever it reads naturally -- `Fill "Search" (first) with "x"` as
    well as `Click "Delete" (last)`. A `(first)` inside quotes is a literal
    value, not a modifier, so it is left alone.
    """
    match = next(
        (m for m in _MODIFIERS.finditer(text) if text.count('"', 0, m.start()) % 2 == 0
         and text.count("'", 0, m.start()) % 2 == 0),
        None,
    )
    if not match:
        return text, None, False
    token = match.group(1).lower().lstrip("#")
    stripped = (text[: match.start()] + " " + text[match.end():]).strip()
    stripped = re.sub(r"\s{2,}", " ", stripped)
    if token == "first":
        return stripped, 0, False
    if token == "last":
        return stripped, None, True
    digits = re.sub(r"\D", "", token)
    return stripped, (max(int(digits) - 1, 0) if digits else None), False


def _target(text: str, scope: str | None, nth: int | None = None, last: bool = False) -> Target:
    return Target(description=unquote(text.strip()), scope=scope, nth=nth, last=last)


def _is_key_combo(text: str) -> bool:
    text = unquote(text).strip()
    if not text:
        return False
    parts = [p.strip().lower() for p in text.split("+")]
    *modifiers, key = parts
    if any(m not in _MODIFIER_KEYS for m in modifiers):
        return False
    return (
        key in _NAMED_KEYS
        or (len(key) == 1 and key.isalnum())
        or bool(re.fullmatch(r"f\d{1,2}", key))
    )


def _normalise_key(text: str) -> str:
    aliases = {
        "esc": "Escape", "up": "ArrowUp", "down": "ArrowDown",
        "left": "ArrowLeft", "right": "ArrowRight", "ctrl": "Control",
        "cmd": "Meta", "command": "Meta",
    }
    parts = []
    for part in unquote(text).split("+"):
        piece = part.strip()
        lowered = piece.lower()
        if lowered in aliases:
            parts.append(aliases[lowered])
        elif lowered in _NAMED_KEYS:
            parts.append(piece[0].upper() + piece[1:] if len(piece) > 1 else piece.upper())
        elif lowered in _MODIFIER_KEYS:
            parts.append(piece.capitalize())
        else:
            parts.append(piece if len(piece) > 1 else piece)
    return "+".join(parts)


def parse_step(raw: str) -> Step:
    """Best-effort parse. Unrecognised text becomes an OP_LLM step."""
    text = raw.strip()
    scope: str | None = None

    within = _WITHIN.match(text)
    if within and not re.match(r"^\s*in(?:put)?\s", text, re.IGNORECASE):
        scope = unquote(within.group(1))
        text = within.group(2).strip()

    text, nth, last = _split_modifier(text)

    def make(op: str, **kwargs) -> Step:
        return Step(raw=raw, op=op, **kwargs)

    def target_of(text_: str) -> Target:
        return _target(text_, scope, nth, last)

    # --- navigation -------------------------------------------------------
    if m := re.fullmatch(r"(?:go to|navigate to|open|visit|browse to)\s+(.+)", text, re.I):
        return make(OP_NAVIGATE, value=unquote(m.group(1)))
    if re.fullmatch(r"(?:reload|refresh)(?:\s+the\s+page)?", text, re.I):
        return make(OP_RELOAD)
    if re.fullmatch(r"(?:go\s+back|navigate\s+back|back)", text, re.I):
        return make(OP_BACK)

    # --- keyboard (before click, so "Press Enter" isn't read as a click) ---
    if m := re.fullmatch(r"(?:press|hit|type)(?:\s+the)?(?:\s+key)?\s+(.+?)(?:\s+key)?", text, re.I):
        if _is_key_combo(m.group(1)):
            return make(OP_PRESS, value=_normalise_key(m.group(1)))

    # --- input ------------------------------------------------------------
    if m := re.fullmatch(rf"(?:fill|set|update)(?:\s+in)?\s+({_ARG})\s+(?:with|to|=)\s+({_ARG})", text, re.I):
        return make(OP_FILL, target=target_of(m.group(1)), value=unquote(m.group(2)))
    if m := re.fullmatch(rf"(?:type|enter|input)\s+({_ARG})\s+(?:in to|into|in|to)\s+({_ARG})", text, re.I):
        return make(OP_FILL, target=target_of(m.group(2)), value=unquote(m.group(1)))
    if m := re.fullmatch(rf"(?:clear|empty)\s+({_ARG})", text, re.I):
        return make(OP_CLEAR, target=target_of(m.group(1)))
    if m := re.fullmatch(rf"(?:select|choose|pick)\s+({_ARG})\s+(?:from|in|for)\s+({_ARG})", text, re.I):
        return make(OP_SELECT, target=target_of(m.group(2)), value=unquote(m.group(1)))
    if m := re.fullmatch(rf"(?:check|tick|enable)\s+({_ARG})", text, re.I):
        return make(OP_CHECK, target=target_of(m.group(1)))
    if m := re.fullmatch(rf"(?:uncheck|untick|disable)\s+({_ARG})", text, re.I):
        return make(OP_UNCHECK, target=target_of(m.group(1)))
    if m := re.fullmatch(rf"upload\s+({_ARG})\s+(?:to|into)\s+({_ARG})", text, re.I):
        return make(OP_UPLOAD, target=target_of(m.group(2)), value=unquote(m.group(1)))

    # --- pointer ----------------------------------------------------------
    trailing_noun = r"(?:\s+(?:button|link|tab|menu item|menuitem|option|icon|element|field|checkbox|row))?"
    if m := re.fullmatch(rf"double[- ]click(?:\s+on)?(?:\s+the)?\s+({_ARG}){trailing_noun}", text, re.I):
        return make(OP_DOUBLE_CLICK, target=target_of(m.group(1)))
    if m := re.fullmatch(rf"right[- ]click(?:\s+on)?(?:\s+the)?\s+({_ARG}){trailing_noun}", text, re.I):
        return make(OP_RIGHT_CLICK, target=target_of(m.group(1)))
    if m := re.fullmatch(rf"(?:click|tap|select|press)(?:\s+on)?(?:\s+the)?\s+({_ARG}){trailing_noun}", text, re.I):
        return make(OP_CLICK, target=target_of(m.group(1)))
    if m := re.fullmatch(rf"hover(?:\s+over)?(?:\s+the)?\s+({_ARG}){trailing_noun}", text, re.I):
        return make(OP_HOVER, target=target_of(m.group(1)))

    # --- waiting ----------------------------------------------------------
    if m := re.fullmatch(r"wait\s+(?:for\s+)?(\d+(?:\.\d+)?)\s*(?:seconds?|secs?|s)", text, re.I):
        return make(OP_WAIT_TIME, number=float(m.group(1)))
    if m := re.fullmatch(rf"wait\s+(?:for|until)\s+({_ARG})\s+(?:to\s+)?(?:disappears?|is\s+gone|vanishes)", text, re.I):
        return make(OP_WAIT_GONE, value=unquote(m.group(1)))
    if m := re.fullmatch(rf"wait\s+(?:for|until)\s+({_ARG})(?:\s+(?:to\s+)?(?:appears?|is\s+visible))?", text, re.I):
        return make(OP_WAIT_TEXT, value=unquote(m.group(1)))

    # --- assertions -------------------------------------------------------
    assert_verb = r"(?:expect|assert|verify|check that|confirm|should)"

    if m := re.fullmatch(
        rf"{assert_verb}\s+(?:the\s+)?url\s+(?:to\s+|should\s+)?(not\s+)?"
        rf"(contains?|equals?|be|is|matches?|starts?\s+with|ends?\s+with)\s+({_ARG})",
        text, re.I,
    ):
        return make(OP_ASSERT_URL, negate=bool(m.group(1)),
                    mode=_normalise_mode(m.group(2)), value=unquote(m.group(3)))

    if m := re.fullmatch(
        rf"{assert_verb}\s+(?:the\s+)?(?:page\s+)?title\s+(?:to\s+|should\s+)?(not\s+)?"
        rf"(contains?|equals?|be|is|matches?|starts?\s+with|ends?\s+with)\s+({_ARG})",
        text, re.I,
    ):
        return make(OP_ASSERT_TITLE, negate=bool(m.group(1)),
                    mode=_normalise_mode(m.group(2)), value=unquote(m.group(3)))

    if m := re.fullmatch(
        rf"{assert_verb}\s+({_ARG})\s+to\s+have\s+(?:the\s+)?value\s+({_ARG})", text, re.I
    ):
        return make(OP_ASSERT_VALUE, target=target_of(m.group(1)), value=unquote(m.group(2)))

    if m := re.fullmatch(
        rf"{assert_verb}\s+({_ARG})\s+(?:to\s+be|is)\s+(not\s+)?"
        rf"(visible|hidden|enabled|disabled|checked|unchecked|editable)", text, re.I
    ):
        return make(OP_ASSERT_STATE, target=target_of(m.group(1)),
                    negate=bool(m.group(2)), mode=m.group(3).lower())

    if re.fullmatch(rf"{assert_verb}\s+(?:there\s+are\s+)?no\s+console\s+errors?", text, re.I):
        return make(OP_ASSERT_NO_CONSOLE_ERRORS)

    if m := re.fullmatch(
        rf"{assert_verb}\s+(?:to\s+)?(not\s+)?(?:to\s+)?(?:see|find)\s+({_ARG})", text, re.I
    ):
        return make(OP_ASSERT_TEXT, negate=bool(m.group(1)), value=unquote(m.group(2)),
                    target=target_of(m.group(2)))

    if m := re.fullmatch(rf"(?:do\s+)?not\s+(?:see|expect\s+to\s+see)\s+({_ARG})", text, re.I):
        return make(OP_ASSERT_TEXT, negate=True, value=unquote(m.group(1)),
                    target=target_of(m.group(1)))

    if m := re.fullmatch(rf"{assert_verb}\s+({_ARG})\s+(?:to\s+be|is)\s+(?:present|shown|displayed)", text, re.I):
        return make(OP_ASSERT_TEXT, value=unquote(m.group(1)), target=target_of(m.group(1)))

    # --- misc -------------------------------------------------------------
    if m := re.fullmatch(rf"capture\s+({_ARG})\s+as\s+([A-Za-z_][A-Za-z0-9_]*)", text, re.I):
        return make(OP_CAPTURE, target=target_of(m.group(1)), var=m.group(2))
    if m := re.fullmatch(rf"(?:take\s+)?(?:a\s+)?screenshot(?:\s+(?:named|as)\s+({_ARG}))?", text, re.I):
        return make(OP_SCREENSHOT, value=unquote(m.group(1)) if m.group(1) else None)
    if m := re.fullmatch(r"scroll\s+(?:to\s+(?:the\s+)?)?(top|bottom|up|down)", text, re.I):
        return make(OP_SCROLL, mode=m.group(1).lower())
    if m := re.fullmatch(rf"(accept|dismiss)\s+(?:the\s+)?(?:dialog|alert|confirm|prompt)(?:\s+with\s+({_ARG}))?", text, re.I):
        return make(OP_DIALOG, mode=m.group(1).lower(),
                    value=unquote(m.group(2)) if m.group(2) else None)

    return make(OP_LLM)


def _normalise_mode(word: str) -> str:
    word = word.lower().strip()
    if word.startswith("contain"):
        return "contains"
    if word.startswith("match"):
        return "matches"
    if word.startswith("start"):
        return "starts_with"
    if word.startswith("end"):
        return "ends_with"
    return "equals"


def parse_steps(raws: list[str] | tuple[str, ...]) -> list[Step]:
    return [parse_step(r) for r in raws]


TARGET_KINDS = {
    OP_FILL: KIND_FIELD,
    OP_CLEAR: KIND_FIELD,
    OP_CAPTURE: KIND_FIELD,
    OP_ASSERT_VALUE: KIND_FIELD,
    OP_UPLOAD: KIND_FIELD,
    OP_SELECT: KIND_SELECT,
    OP_CHECK: KIND_CHECKBOX,
    OP_UNCHECK: KIND_CHECKBOX,
    OP_CLICK: KIND_CLICKABLE,
    OP_DOUBLE_CLICK: KIND_CLICKABLE,
    OP_RIGHT_CLICK: KIND_CLICKABLE,
    OP_HOVER: KIND_CLICKABLE,
    OP_ASSERT_STATE: KIND_ANY,
}


def kind_for(step: Step) -> str:
    return TARGET_KINDS.get(step.op, KIND_ANY)
