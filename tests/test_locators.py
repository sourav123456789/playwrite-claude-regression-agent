from agent.locators import KIND_CLICKABLE, KIND_FIELD, Target, candidates, describe


def test_field_candidates_prefer_label_then_placeholder_then_role():
    found = candidates(Target("Email"), KIND_FIELD)
    assert found[0].startswith("internal:label=")
    assert any(c.startswith("internal:placeholder=") for c in found)
    assert any("role=textbox" in c for c in found)


def test_clickable_candidates_cover_button_link_and_testid():
    found = candidates(Target("Sign in"), KIND_CLICKABLE)
    assert found[0] == 'role=button[name="Sign in"i]'
    assert 'role=link[name="Sign in"i]' in found
    assert any("data-testid" in c for c in found)


def test_explicit_selectors_are_used_verbatim():
    for selector in ("css=#submit", "#submit", "//button[1]", 'role=button[name="X"]'):
        assert candidates(Target(selector), KIND_CLICKABLE) == [selector]


def test_quotes_in_a_label_are_escaped():
    found = candidates(Target('He said "hi"'), KIND_FIELD)
    assert all('"hi\\"' in c or "\\\"hi\\\"" in c for c in found[:1])
    assert "\\" in found[0]


def test_scope_produces_scoped_then_unscoped_candidates():
    found = candidates(Target("Save", scope="Sidebar"), KIND_CLICKABLE)
    assert all(">>" in c for c in found[:3])
    # A missing container must not masquerade as a missing button, so the
    # unscoped candidates remain as a fallback.
    assert any(">>" not in c for c in found)


def test_nth_and_last_are_appended():
    assert all(c.endswith(">> nth=0") for c in candidates(Target("Row", nth=0), KIND_CLICKABLE))
    assert all(c.endswith(">> nth=-1") for c in candidates(Target("Row", last=True), KIND_CLICKABLE))


def test_describe_is_human_readable():
    assert describe(Target("Save")) == '"Save"'
    assert describe(Target("Save", scope="Toolbar")) == '"Save" within "Toolbar"'
    assert describe(Target("Row", nth=2)) == '"Row" (#3)'
    assert describe(Target("Row", last=True)) == '"Row" (last)'


def test_candidate_lists_have_no_duplicates():
    for kind in (KIND_FIELD, KIND_CLICKABLE):
        found = candidates(Target("Name"), kind)
        assert len(found) == len(set(found))
