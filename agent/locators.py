"""Turn a human element description into ordered Playwright selector candidates.

Flow authors write `Click "Sign in"`. Real applications render that as a
`<button>`, an `<a>`, a `<div role="button">`, or an `<input type="submit">`.
Rather than ask an LLM which one it is on every run -- the single biggest source
of nondeterminism in the old design -- we try a fixed, ordered list of selectors
and take the first that resolves. Same flow, same page, same selector, every run.
"""

from __future__ import annotations

from dataclasses import dataclass

# Prefixes that mean "the author knows exactly what they want, use it verbatim".
EXPLICIT_PREFIXES = (
    "css=", "xpath=", "text=", "role=", "id=", "data-testid=", "internal:",
    "#", ".", "//", "..", "(//",
)

# Element kinds drive which selector families are worth trying and in what order.
KIND_FIELD = "field"
KIND_CLICKABLE = "clickable"
KIND_SELECT = "select"
KIND_CHECKBOX = "checkbox"
KIND_ANY = "any"


@dataclass(frozen=True)
class Target:
    """What a step is pointing at."""

    description: str
    scope: str | None = None  # `Within "Sidebar":` -- restricts the search
    nth: int | None = None    # 0-based; from `(first)` / `(last)` / `(3rd)`
    last: bool = False

    @property
    def is_explicit(self) -> bool:
        text = self.description.strip()
        return any(text.startswith(p) for p in EXPLICIT_PREFIXES)


def quote(value: str) -> str:
    """Escape a value for use inside a Playwright selector string literal."""
    return value.replace("\\", "\\\\").replace('"', '\\"')


def _scope_selectors(scope: str) -> list[str]:
    """Selectors for a container, most specific first."""
    if any(scope.startswith(p) for p in EXPLICIT_PREFIXES):
        return [scope]
    q = quote(scope)
    return [
        f'internal:testid=[data-testid="{q}"s]',
        f'role=region[name="{q}"i]',
        f'role=navigation[name="{q}"i]',
        f'role=form[name="{q}"i]',
        f'role=dialog[name="{q}"i]',
        f'role=group[name="{q}"i]',
        f'role=table[name="{q}"i]',
        f'role=listitem >> internal:has-text="{q}"i',
        f'css=[aria-label="{q}"]',
    ]


def _base_candidates(description: str, kind: str) -> list[str]:
    q = quote(description)

    testid = f'internal:testid=[data-testid="{q}"s]'
    aria = f'css=[aria-label="{q}"]'
    by_name_attr = f'css=[name="{q}"]'
    by_id = f'css=#{q}' if description.isidentifier() else None

    if kind == KIND_FIELD:
        return _compact([
            f'internal:label="{q}"i',
            f'internal:placeholder="{q}"i',
            f'role=textbox[name="{q}"i]',
            f'role=searchbox[name="{q}"i]',
            f'role=combobox[name="{q}"i]',
            f'role=spinbutton[name="{q}"i]',
            testid,
            aria,
            by_name_attr,
            by_id,
            f'internal:label="{q}"is',
        ])

    if kind == KIND_SELECT:
        return _compact([
            f'internal:label="{q}"i',
            f'role=combobox[name="{q}"i]',
            f'role=listbox[name="{q}"i]',
            testid,
            aria,
            f'css=select[name="{q}"]',
            by_id,
        ])

    if kind == KIND_CHECKBOX:
        return _compact([
            f'internal:label="{q}"i',
            f'role=checkbox[name="{q}"i]',
            f'role=switch[name="{q}"i]',
            f'role=radio[name="{q}"i]',
            testid,
            aria,
            by_name_attr,
            by_id,
        ])

    if kind == KIND_CLICKABLE:
        return _compact([
            f'role=button[name="{q}"i]',
            f'role=link[name="{q}"i]',
            f'role=menuitem[name="{q}"i]',
            f'role=tab[name="{q}"i]',
            f'role=option[name="{q}"i]',
            f'role=checkbox[name="{q}"i]',
            f'role=radio[name="{q}"i]',
            testid,
            aria,
            f'internal:text="{q}"i',
            f'css=input[value="{q}"]',
            f'title="{q}"',
            by_id,
            # Last resort: any element whose own text matches. Broad, so it sits
            # below every semantic option above.
            f'internal:role=button[name="{q}"is]',
        ])

    return _compact([
        testid,
        aria,
        f'internal:text="{q}"i',
        f'role=heading[name="{q}"i]',
        by_id,
    ])


def _compact(items: list[str | None]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for item in items:
        if item and item not in seen:
            seen.add(item)
            out.append(item)
    return out


def candidates(target: Target, kind: str = KIND_ANY) -> list[str]:
    """Ordered selector strings to try for this target."""
    if target.is_explicit:
        base = [target.description.strip()]
    else:
        base = _base_candidates(target.description, kind)

    scoped: list[str] = []
    if target.scope:
        for scope_sel in _scope_selectors(target.scope):
            scoped.extend(f"{scope_sel} >> {c}" for c in base)
        # Fall back to an unscoped search if the container itself isn't found;
        # a missing container should not masquerade as a missing button.
        scoped.extend(base)
        base = scoped

    if target.last:
        return [f"{c} >> nth=-1" for c in base]
    if target.nth is not None:
        return [f"{c} >> nth={target.nth}" for c in base]
    return base


def describe(target: Target) -> str:
    parts = [f'"{target.description}"']
    if target.scope:
        parts.append(f'within "{target.scope}"')
    if target.last:
        parts.append("(last)")
    elif target.nth is not None:
        parts.append(f"(#{target.nth + 1})")
    return " ".join(parts)
