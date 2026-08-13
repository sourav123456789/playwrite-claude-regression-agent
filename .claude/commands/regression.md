---
description: Run the regression suite (delegates to the Python runner)
argument-hint: [optional filename/name filter or flags]
---

Run the suite with the project's own runner and report the outcome:

```bash
python -m agent.cli $ARGUMENTS
```

The runner does all the work — flow discovery, execution, retries, isolation,
screenshots, and writing `output/regression-report-*.{md,json,xml}`. Do not
re-implement any of that by driving the browser tools yourself.

Read the exit code and report it faithfully:

- `0` everything passed
- `1` the application under test failed a check
- `2` bad usage or invalid configuration
- `3` the harness could not complete a check (browser, network, API key, bad flow file)

Then print the console summary the runner produced, and for anything that was
not `passed`, quote the failing step and its reason from the report. `1` and
`3` mean different things: never describe an infrastructure error as a
regression in the application.
