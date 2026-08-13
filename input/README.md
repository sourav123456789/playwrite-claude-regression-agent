# Flow files

One YAML file per regression flow, anywhere under `input/` (subdirectories are
discovered recursively). Files and folders starting with `_` are ignored, so
drafts and shared fragments can live alongside real flows.

Validate everything without launching a browser:

```bash
python -m agent.cli --check
```

That reports malformed files **and** every step that has no deterministic
handler — steps which would otherwise fall through to the LLM.

## Schema

```yaml
name: Checkout                       # required
description: Card checkout, EU VAT   # optional
tags: [smoke, checkout]              # optional; --tag / --exclude-tag select on these
base_url: https://app.example.com    # optional; overrides regression.yaml
auth: standard_user                  # optional; a profile from regression.yaml
retries: 1                           # optional; re-run this flow on failure
step_timeout: 30                     # optional; seconds per step
flow_timeout: 300                    # optional; seconds for the whole flow
continue_on_failure: false           # optional; keep going past a failed step
skip: "blocked by JIRA-1234"         # optional; reports as SKIP with this reason

vars:                                # optional; referenced as {{name}}
  sku: ABC-123

setup:                               # optional; preconditions
  - Go to /reset-test-data           # a setup failure is an ERROR, not a FAIL

steps:                               # required
  - Go to /checkout
  - Expect to see "Order summary"

teardown:                            # optional; always runs, never changes the verdict
  - Go to /logout
```

## Step vocabulary

Every line below runs as real code — same selectors, same assertions, same
verdict on every run. Quote your arguments.

**Navigation** — `Go to /path` · `Go to https://...` · `Reload` · `Go back`

**Interaction** — `Click "Sign in"` · `Double click "Row"` · `Right click "Row"`
· `Hover over "Profile"` · `Fill "Email" with "a@b.com"` ·
`Type "a@b.com" into "Email"` · `Clear "Email"` ·
`Select "India" from "Country"` · `Check "I agree"` · `Uncheck "Subscribe"` ·
`Press Enter` · `Press Control+A` · `Upload "invoice.pdf" to "Attachment"` ·
`Scroll to bottom` · `Accept the dialog` · `Dismiss the dialog`

**Waiting** — `Wait for "Dashboard"` · `Wait until "Spinner" disappears` ·
`Wait 3 seconds`

**Assertions** — `Expect to see "Welcome"` · `Expect not to see "Error"` ·
`Expect URL to contain "/home"` · `Expect URL to be "..."` ·
`Expect title to start with "..."` · `Expect "Email" to have value "a@b"` ·
`Expect "Submit" to be disabled` (also `visible`, `hidden`, `enabled`,
`checked`, `unchecked`, `editable`) · `Expect no console errors`

**Other** — `Capture "Order total" as order_total` ·
`Take screenshot named "after-login"`

`Expect`, `Assert`, `Verify` and `Confirm` are interchangeable.

### Finding the right element

Elements are found by how a user sees them — label, placeholder, button text,
ARIA label, `data-testid` — never by DOM structure. Several strategies are
tried in a fixed order, so the same page always resolves the same way.

If a description matches **more than one visible element** the step fails with
an explicit ambiguity error rather than silently picking one. Disambiguate:

```yaml
- Click "Delete" (first)              # also (last), (2nd), (#3)
- Within "Order summary": Click "Edit"
- Click css=#checkout-submit          # explicit selector escape hatch
```

Hidden duplicates (mobile/desktop variants, sticky headers) are ignored, so
you only disambiguate when a human would have to.

Explicit selectors are passed straight to Playwright, so `css=`, `xpath=`,
`role=`, `text=`, `data-testid=` and `#id` all work.

## Variables

`{{name}}` resolves against values captured earlier in the flow, then the
flow's `vars:`. It **never** reads the process environment — a typo cannot
inject a host variable into a live application.

Environment variables are read only through `{{env.NAME}}`, and only when
`NAME` is declared in `regression.yaml`:

```yaml
# regression.yaml
env: [BASE_PATH]
secrets: [TEST_PASSWORD]
```

```yaml
# a flow
- Fill "Password" with "{{env.TEST_PASSWORD}}"
```

Anything declared under `secrets:` is scrubbed by **value** from every report,
log line and LLM prompt — no matter which field it travels through.

## Data-driven flows

`cases:` runs the same steps once per case, each reported separately:

```yaml
name: Tax calculation
cases:
  - name: US
    vars: {country: US, expected: "8.25"}
  - name: Germany
    vars: {country: DE, expected: "19.00"}
steps:
  - Select "{{country}}" from "Country"
  - Expect to see "{{expected}}"
```

## Authentication

Define the login once in `regression.yaml`, then declare `auth:` on any flow.
The session is established once, saved to `.auth/<profile>.json`, and reused —
flows do not each re-type the login form.

```yaml
# regression.yaml
auth:
  standard_user:
    steps:
      - Go to /login
      - Fill "Email" with "qa-bot@example.com"
      - Fill "Password" with "{{env.TEST_PASSWORD}}"
      - Click "Sign in"
      - Expect to see "Dashboard"
```

Use `--refresh-auth` to force a fresh login.

## Failure handling

A flow stops at its first failing step (unless `continue_on_failure: true`);
later steps report as `skipped`. The first failure captures a screenshot into
`output/screenshots/`, and the report links the path the file **actually**
landed at.

Statuses are distinct on purpose:

| Status | Meaning |
|---|---|
| `passed` | the check held |
| `failed` | **the application is wrong** — an assertion did not hold, an element is missing |
| `errored` | **the harness could not tell** — browser crash, network, bad flow file, expired API key |
| `skipped` | not run |
