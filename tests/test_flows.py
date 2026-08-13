import pytest

from agent.errors import FlowFileError
from agent.flows import discover_flow_files, load_flows, select


def write(tmp_path, name, text):
    path = tmp_path / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    return path


def test_minimal_flow_loads(tmp_path):
    path = write(tmp_path, "a.yml", "name: A\nsteps:\n  - Go to /\n")
    (flow,) = load_flows(path)
    assert flow.name == "A" and flow.steps == ("Go to /",)


def test_steps_as_a_bare_string_is_rejected(tmp_path):
    """The old loader turned this into twelve single-character steps."""
    path = write(tmp_path, "a.yml", 'name: A\nsteps: "Go to /login"\n')
    with pytest.raises(FlowFileError, match="must be a list of steps"):
        load_flows(path)


def test_non_string_step_is_rejected(tmp_path):
    path = write(tmp_path, "a.yml", 'name: A\nsteps:\n  - Go to /\n  - {click: "Save"}\n')
    with pytest.raises(FlowFileError, match="item 2 must be a string"):
        load_flows(path)


def test_unknown_field_is_rejected(tmp_path):
    """A typo'd key must not be silently ignored."""
    path = write(tmp_path, "a.yml", "name: A\nsteps:\n  - Go to /\nbaseurl: https://x\n")
    with pytest.raises(FlowFileError, match="unknown field"):
        load_flows(path)


def test_missing_name_and_steps(tmp_path):
    with pytest.raises(FlowFileError, match="name"):
        load_flows(write(tmp_path, "a.yml", "steps:\n  - Go to /\n"))
    with pytest.raises(FlowFileError, match="steps"):
        load_flows(write(tmp_path, "b.yml", "name: B\n"))


def test_empty_and_malformed_files(tmp_path):
    with pytest.raises(FlowFileError, match="empty"):
        load_flows(write(tmp_path, "a.yml", ""))
    with pytest.raises(FlowFileError, match="invalid YAML"):
        load_flows(write(tmp_path, "b.yml", "name: [unclosed\n"))


def test_cases_expand_into_one_flow_each(tmp_path):
    path = write(tmp_path, "a.yml", """
name: Checkout
vars:
  plan: base
cases:
  - name: US
    vars: {country: US}
    tags: [tax]
  - name: DE
    vars: {country: DE}
steps:
  - Go to /checkout
""")
    us, de = load_flows(path)
    assert us.case_name == "US" and us.vars == {"plan": "base", "country": "US"}
    assert de.vars["country"] == "DE"
    assert "tax" in us.tags and "tax" not in de.tags
    assert us.display_name == "Checkout [US]"
    assert us.slug != de.slug  # distinct screenshot names


def test_duplicate_case_names_rejected(tmp_path):
    path = write(tmp_path, "a.yml", """
name: A
cases:
  - name: X
  - name: X
steps:
  - Go to /
""")
    with pytest.raises(FlowFileError, match="duplicate case name"):
        load_flows(path)


def test_discovery_is_recursive_and_skips_underscored(tmp_path):
    write(tmp_path, "a.yml", "name: A\nsteps:\n  - Go to /\n")
    write(tmp_path, "suite/b.yaml", "name: B\nsteps:\n  - Go to /\n")
    write(tmp_path, "_partial.yml", "name: P\nsteps:\n  - Go to /\n")
    write(tmp_path, "_scratch/c.yml", "name: C\nsteps:\n  - Go to /\n")
    found = {p.name for p in discover_flow_files(tmp_path)}
    assert found == {"a.yml", "b.yaml"}


def test_selection_by_tag_and_shard(tmp_path):
    flows = []
    for i in range(6):
        path = write(tmp_path, f"f{i}.yml",
                     f"name: F{i}\ntags: [{'smoke' if i % 2 == 0 else 'slow'}]\nsteps:\n  - Go to /\n")
        flows.extend(load_flows(path))

    smoke = select(flows, tags=frozenset({"smoke"}))
    assert {f.name for f in smoke} == {"F0", "F2", "F4"}

    assert len(select(flows, exclude_tags=frozenset({"slow"}))) == 3

    shards = [select(flows, shard=(i, 3)) for i in (1, 2, 3)]
    assert sum(len(s) for s in shards) == len(flows)
    assert {f.name for s in shards for f in s} == {f.name for f in flows}
