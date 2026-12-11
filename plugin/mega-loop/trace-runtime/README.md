# trace-runtime

The trace validator that the **trace-analyze** and **trace-fix** skills share. It grades a trace
against the eleven readiness checks MEGA Loop runs internally (R0–R3, M1–M7), plus five of its own
(S1–S5) for what MEGA Loop's detection and replay read, which MEGA Loop does not run — and, unlike
the upstream grader, every check also says what to change.

This directory is the maintained home of the validator (mega-loop-skill is its source of truth).
The two skills call it in place through
`${CLAUDE_PLUGIN_ROOT}/trace-runtime/scripts/validate_traces.py`; only `trace-check`, below, is
installed.

## Run it

```bash
uv run scripts/validate_traces.py --file assets/good-trace.json          # one exported trace
uv run scripts/validate_traces.py --source examples/orders-agent         # source, before traces exist
uv run scripts/validate_traces.py --platform langfuse --last 50          # live traces (needs read creds)
```

`uv run` reads the script's inline dependency metadata and provisions pydantic/httpx in a throwaway
environment — nothing installs into the caller's project. No `uv`? `pip install pydantic httpx` once,
then use `python`.

## Check software without a platform

`validate-traces` grades traces that already exist. `trace-check` makes them: it runs the software
against a local stand-in for the trace store, so it needs no platform, no key and no model. Install
it from a commit, so the check stays the same:

```bash
pip install "git+https://github.com/mega-edo/mega-loop-skill@<commit>#subdirectory=plugin/mega-loop/trace-runtime"

trace-check \
  --fake 'python fake_model.py' \
  --env 'OPENAI_BASE_URL=http://127.0.0.1:{fake_port}/v1' \
  --request 'python app.py "How many orders shipped late?"' \
  --request 'python app.py "Which of them were refunded?"'
```

`fake_model.py` is yours: a fake of the model provider's HTTP API, on a free port it writes to the
file `$PORT_FILE` names. For software that keeps running, add
`--serve 'python server.py {app_port}' --ready 'http://127.0.0.1:{app_port}/health'` and make each
request a call to it.

It passes when nothing is sent with `OTEL_EXPORTER_OTLP_ENDPOINT` unset and, with it set, every
request arrives as one trace: one root with the request's text, the model call under it, the
service name of `OTEL_SERVICE_NAME`, and a pass from the validator. Two of those the validator
cannot see: a request that left no trace, and a root with nothing under it, which it passes.

The exit status is the validator's: 0 pass, 1 the tracing needs work, 2 the check could not run.

## Maintain it

```bash
uv run --extra dev pytest        # the sixteen checks, plus the contract-drift guardrail
```

- `src/trace_validator/contract.py` — the single file mirroring MEGA Loop's contract, each constant
  cited to its upstream source. Change checks here and nowhere else.
- `tests/test_contract_drift.py` — pins the three rules that look like oversights; it fails loudly,
  with the reason attached, if anyone "fixes" them. Run the suite after any contract change.
- `references/` — the trace spec, span kinds, and context propagation the checks and skills point at.
- `kits/{python,node,rust}/` — instrumentation templates a developer copies into their own repo.
