# claude-playwritemcp-regression

Browser regression testing driven by YAML flows, executed against a real
browser through [Playwright MCP](https://github.com/microsoft/playwright-mcp).

Write what a user does, in plain English. The runner executes it as real code
and reports pass/fail — with a hard line between *"the application is broken"*
and *"the test rig is broken"*.

```yaml
name: Checkout
base_url: https://app.example.com
auth: standard_user
tags: [smoke, checkout]
steps:
  - Go to /cart
  - Click "Proceed to checkout"
  - Capture "Order total" as total
  - Click "Place order"
  - Expect to see "Payment received"
  - Expect to see "{{total}}"
```

```bash
python -m agent.cli --tag smoke
```

## Design

**Steps run as code, not as prompts.** Each step is parsed into a typed
operation and executed with a fixed, ordered list of Playwright selectors. The
same flow against the same page produces the same verdict every run. No API
key is needed for anything in the documented vocabulary — `--no-llm-fallback`
enforces that.

**The LLM is the exception path.** A step the parser does not recognise can
still be handed to Claude, but it is marked `llm` in every report, because such
a step is not guaranteed to be reproducible. Run `--check` to list them; treat
the count as a backlog.

**Failures and errors are different things.** `failed` means the application
under test is wrong. `errored` means the harness could not complete the check —
an expired API key, a DNS failure, a malformed flow file. They get different
exit codes so CI can page the right people:

| Exit | Meaning |
|---|---|
| 0 | everything passed |
| 1 | the application failed a check |
| 2 | bad usage or invalid configuration |
| 3 | the harness could not complete a check |

## Setup

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
npx -y playwright install     # once, fetches browser binaries
```

An `ANTHROPIC_API_KEY` (in `.env`) is needed **only** for the LLM fallback.

## Usage

```bash
python -m agent.cli                      # every flow in input/
python -m agent.cli checkout             # filename or flow-name substring
python -m agent.cli --tag smoke          # by tag
python -m agent.cli --env staging        # environment overlay
python -m agent.cli --check              # validate flows, no browser
python -m agent.cli --list               # show what would run
python -m agent.cli --headed -v          # watch it, with a step trace
python -m agent.cli --workers 4          # parallel browsers
python -m agent.cli --shard 2/5          # CI matrix slice
python -m agent.cli --no-llm-fallback    # fully deterministic or fail
```

Useful flags: `--retries N`, `--fail-fast`, `--isolation strict`,
`--step-timeout`, `--flow-timeout`, `--browser firefox`, `--device "iPhone 15"`,
`--viewport 1440x900`, `--refresh-auth`, `--report md,json,junit`.

## Layout

| Path | Purpose |
|---|---|
| `regression.yaml` | suite config: base URL, browser, auth profiles, environments, secrets |
| `input/` | flow files ([schema and step vocabulary](input/README.md)) |
| `output/` | `regression-report-*.{md,json,xml}` and failure screenshots |
| `agent/config.py` | config, environment overlays, secret registry |
| `agent/flows.py` | strict flow-file validation, discovery, data-driven cases |
| `agent/steps.py` | plain English → typed operations |
| `agent/locators.py` | element description → ordered Playwright selectors |
| `agent/browser.py` | one restartable Playwright MCP server, typed calls |
| `agent/executor.py` | executes one step; deterministic assertions |
| `agent/runner.py` | isolation, auth reuse, retries, timing, artefacts |
| `agent/report.py` | markdown, JSON, JUnit XML |
| `agent/llm.py` | the optional fallback agent |
| `tests/` | `pytest` — parser, locators, validation, redaction, reporting |

## Isolation and auth

Flows are grouped by auth profile and share a browser within a group. Between
flows, cookies and web storage are cleared (a new tab alone is *not* isolation
— tabs share a context). `--isolation strict` restarts the browser between
every flow.

A login runs once per profile; the resulting session is saved to
`.auth/<profile>.json` (gitignored, `0600`) and reused. `--refresh-auth`
forces a new login.

## CI

```yaml
- run: pip install -r requirements.txt && npx -y playwright install --with-deps
- run: python -m agent.cli --env ci --tag smoke --report junit,json --shard ${{ matrix.shard }}/4
```

The JUnit XML reports failures and errors as distinct node types, so a browser
crash never shows up as a product regression.

## Secrets

Values declared under `secrets:` in `regression.yaml` are read only via
`{{env.NAME}}`, are scrubbed by value from every report and log line, and a
step containing one is never sent to the LLM fallback — such a step errors out
and asks you to rewrite it in the deterministic vocabulary instead.

## Tests

```bash
python -m pytest
```
