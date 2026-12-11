"""`trace-check` — run instrumented software against a local intake, and say whether MEGA Loop could
read what it sent. It needs no platform and no key.

    trace-check --fake 'python fake_model.py' \\
        --env 'OPENAI_BASE_URL=http://127.0.0.1:{fake_port}/v1' \\
        --request 'python app.py "first question"' --request 'python app.py "second question"'

The first request runs once with no endpoint set, when nothing may be sent. Then every request runs
with the endpoint set, and each must arrive as one trace: one root carrying the request's text, the
model call under it, the name in OTEL_SERVICE_NAME, and a pass from the grader.

`--fake` starts a fake of the model provider, which writes its port to the file $PORT_FILE names.
`--serve` starts software that keeps running, and `--ready` is a URL that answers once it is up.
Commands, URLs and `--env` values may use {fake_port} and {app_port}, a free port for `--serve`.

The exit status is `validate-traces`'s: 0 pass, 1 the tracing needs work, 2 the check could not run.
"""

from __future__ import annotations

import argparse
import base64
import os
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager, nullcontext, suppress
from pathlib import Path
from typing import Any

from trace_validator.checks import grade_sample, group_by_trace
from trace_validator.cli import EXIT_CANNOT_GRADE, EXIT_NOT_READY, EXIT_OK
from trace_validator.intake import Intake
from trace_validator.report import render
from trace_validator.span import normalize

SERVICE = "trace-check"
START_SECONDS = 60.0
ARRIVAL_SECONDS = 10.0
SETTLE_SECONDS = 1.0


class CannotCheck(Exception):
    """The check itself could not run, which says nothing about the tracing."""


def main(argv: Sequence[str] | None = None) -> int:
    args = _arguments(argv)
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(EXIT_CANNOT_GRADE))
    sent = len(args.request)
    try:
        with tempfile.TemporaryDirectory() as tmp, Intake() as intake:
            threading.Thread(target=intake.serve_forever, args=(0.05,), daemon=True).start()
            try:
                leaked = _run(args, intake, Path(tmp))
            finally:
                intake.shutdown()
            spans, refused = intake.spans, intake.refused
    except CannotCheck as reason:
        print(f"trace-check: could not run · {reason}")
        return EXIT_CANNOT_GRADE

    problems = problems_of(spans, sent)
    if refused:
        problems.insert(0, f"the intake refused {len(refused)} export(s): {refused[0]}")
    if leaked:
        problems.insert(
            0,
            f"with OTEL_EXPORTER_OTLP_ENDPOINT unset the software still made {leaked} export(s): "
            "set tracing up only when that variable is set",
        )

    traces = group_by_trace([normalize(span) for span in spans])
    sample = grade_sample(traces)
    if traces:
        print(render(sample, checked=len(traces)))
    for problem in problems:
        print(f"✗ {problem}")
    if problems or sample.ok_count < len(traces):
        print(f"trace-check: not ready · {sent} requests, {len(traces)} traces")
        return EXIT_NOT_READY
    print(
        f"trace-check: pass · {sent} requests, {len(traces)} traces, each with its model call · "
        "nothing sent with the endpoint unset"
    )
    return EXIT_OK


def problems_of(spans: list[dict[str, Any]], sent: int) -> list[str]:
    """Why these spans are not `sent` requests, each with its model call. Empty when they are.

    The grader judges each trace it is given. It cannot know that a request left no trace, and it
    passes a root with nothing under it.
    """
    traces: dict[str, list[dict[str, Any]]] = {}
    for span in spans:
        traces.setdefault(span["trace_id"], []).append(span)

    problems = []
    if len(traces) != sent:
        problems.append(
            f"requests sent: {sent}, traces arrived: {len(traces)} — one request must be one "
            "trace, and its spans must be flushed before the software exits"
        )
    for trace_id, trace in traces.items():
        name = f"trace {trace_id[:8]}"
        roots = [span for span in trace if not span["parent_id"]]
        kinds = {str(span["attributes"].get("openinference.span.kind")).upper() for span in trace}
        services = {str(span["service"]) for span in trace}
        if len(roots) != 1:
            problems.append(
                f"{name} has {len(roots)} root spans: every step must be under the request's one"
            )
        elif not str(roots[0]["attributes"].get("input.value") or "").strip():
            problems.append(f"{name}: its root carries no input.value, the request's text")
        if "LLM" not in kinds:
            problems.append(f"{name} holds no LLM span: the model call is not recorded")
        if services != {SERVICE}:
            problems.append(
                f"{name}: service.name is {sorted(services)}, not OTEL_SERVICE_NAME ({SERVICE})"
            )
    return problems


def _arguments(argv: Sequence[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="trace-check", description=__doc__, formatter_class=argparse.RawTextHelpFormatter
    )
    parser.add_argument("--request", action="append", required=True, metavar="CMD")
    parser.add_argument("--env", action="append", default=[], type=_pair, metavar="K=V")
    parser.add_argument("--fake", metavar="CMD")
    parser.add_argument("--serve", metavar="CMD")
    parser.add_argument("--ready", metavar="URL")
    args = parser.parse_args(argv)
    if len(args.request) < 2:
        parser.error("give two --request or more, on different paths of the software")
    if bool(args.serve) != bool(args.ready):
        parser.error("--serve and --ready go together")
    return args


def _pair(text: str) -> tuple[str, str]:
    key, separator, value = text.partition("=")
    if not separator:
        raise argparse.ArgumentTypeError(f"{text!r} is not K=V")
    return key, value


def _run(args: argparse.Namespace, intake: Intake, tmp: Path) -> int:
    """Leave the spans of every request in the intake; return the exports made with no endpoint."""
    clean = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith(("OTEL_", "LANGFUSE_", "PHOENIX_"))
    }
    # Batch processors hold spans for five seconds, and a service that is stopped may drop them.
    clean["OTEL_BSP_SCHEDULE_DELAY"] = "100"
    ports = {"{app_port}": _free_port()}

    def fill(text: str) -> str:
        for name, port in ports.items():
            text = text.replace(name, port)
        return text

    def ask(
        commands: list[str], tracing: dict[str, str], done: Callable[[], bool], seconds: float
    ) -> None:
        env = clean | {key: fill(value) for key, value in args.env} | tracing
        service = (
            _running("--serve", fill(args.serve), env, lambda: _answers(fill(args.ready)))
            if args.serve
            else nullcontext()
        )
        with service:
            for command in commands:
                _request(fill(command), env)
            until = time.monotonic() + seconds
            while not done() and time.monotonic() < until:
                time.sleep(0.1)

    port_file = tmp / "fake.port"
    fake = (
        _running(
            "--fake",
            args.fake,
            clean | {"PORT_FILE": str(port_file)},
            lambda: port_file.exists() and port_file.read_text().strip() != "",
        )
        if args.fake
        else nullcontext()
    )
    with fake:
        if args.fake:
            ports["{fake_port}"] = port_file.read_text().strip()
        here = f"http://127.0.0.1:{intake.server_port}"

        # The kits fall back to these when no endpoint is set, so the intake stands there too.
        fallbacks = {
            "LANGFUSE_BASE_URL": here,
            "LANGFUSE_PUBLIC_KEY": "off",
            "LANGFUSE_SECRET_KEY": "off",
            "PHOENIX_HOST": here,
        }
        ask(args.request[:1], fallbacks, lambda: intake.received > 0, SETTLE_SECONDS)
        leaked = intake.received
        intake.spans.clear()
        intake.refused.clear()

        credential = base64.b64encode(b"trace:check").decode()
        endpoint = {
            "OTEL_EXPORTER_OTLP_ENDPOINT": f"{here}/api/public/otel",
            "OTEL_EXPORTER_OTLP_HEADERS": f"Authorization=Basic%20{credential}",
            "OTEL_SERVICE_NAME": SERVICE,
        }
        sent = len(args.request)
        ask(args.request, endpoint, lambda: _roots(intake) >= sent, ARRIVAL_SECONDS)
        return leaked


def _roots(intake: Intake) -> int:
    with intake.lock:
        return sum(1 for span in intake.spans if not span["parent_id"])


def _request(command: str, env: dict[str, str]) -> None:
    done = subprocess.run(command, shell=True, env=env, capture_output=True, text=True)
    if done.returncode:
        said = (done.stderr or done.stdout).strip().splitlines()[-3:]
        raise CannotCheck("\n  ".join([f"a request exited {done.returncode}: {command}", *said]))


@contextmanager
def _running(
    flag: str, command: str, env: dict[str, str], ready: Callable[[], bool]
) -> Iterator[None]:
    """Keep a command running, from when it is ready until the block ends."""
    # Its output goes to stderr: the last line of stdout is the verdict.
    process = subprocess.Popen(command, shell=True, env=env, stdout=2, start_new_session=True)
    try:
        until = time.monotonic() + START_SECONDS
        while not ready():
            if process.poll():
                raise CannotCheck(f"{flag} exited {process.returncode}: {command}")
            if time.monotonic() > until:
                raise CannotCheck(f"{flag} was not ready in {START_SECONDS:.0f} s: {command}")
            time.sleep(0.1)
        yield
    finally:
        _stop(process)


def _stop(process: subprocess.Popen[bytes]) -> None:
    """Stop a command and whatever it started, which may have outlived it."""
    for sign in (signal.SIGTERM, signal.SIGKILL):
        with suppress(ProcessLookupError, PermissionError):
            os.killpg(process.pid, sign)
        with suppress(subprocess.TimeoutExpired):
            process.wait(10)


def _answers(url: str) -> bool:
    try:
        urllib.request.urlopen(url, timeout=2).close()
    except urllib.error.HTTPError as refusal:
        return refusal.code < 500
    except OSError:
        return False
    return True


def _free_port() -> str:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return str(probe.getsockname()[1])


if __name__ == "__main__":
    raise SystemExit(main())
