"""`trace-check` runs real commands: the software under test here is `traced_software.py`."""

from __future__ import annotations

import os
import signal
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import pytest

from trace_validator import trace_check
from trace_validator.cli import EXIT_CANNOT_GRADE, EXIT_NOT_READY, EXIT_OK
from trace_validator.trace_check import main, problems_of

TESTS = Path(__file__).resolve().parent
SOFTWARE = f"'{sys.executable}' '{TESTS / 'traced_software.py'}'"
GET = f"'{sys.executable}' -c 'import sys, urllib.request as u; u.urlopen(sys.argv[1])'"


@pytest.fixture(autouse=True)
def short_waits(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(trace_check, "START_SECONDS", 1)
    monkeypatch.setattr(trace_check, "ARRIVAL_SECONDS", 1)
    monkeypatch.setattr(trace_check, "SETTLE_SECONDS", 0.5)


def check(*faults: str) -> int:
    return main([arg for fault in faults for arg in ("--request", f"{SOFTWARE} {fault}")])


def last_line(capsys: pytest.CaptureFixture[str]) -> str:
    return capsys.readouterr().out.strip().splitlines()[-1]


def test_software_that_sends_each_request_as_one_whole_trace_passes(capsys) -> None:
    assert check("", "") == EXIT_OK
    assert last_line(capsys).startswith("trace-check: pass · 2 requests, 2 traces")


@pytest.mark.parametrize(
    ("second", "problem"),
    [
        pytest.param("mute", "requests sent: 2, traces arrived: 1", id="a request lost"),
        pytest.param("no-llm", "holds no LLM span", id="the model call missing"),
        pytest.param("no-auth", "refused 1 export", id="the header left out"),
    ],
)
def test_one_bad_request_after_a_good_one_fails_and_is_named(
    capsys, second: str, problem: str
) -> None:
    """The grader alone passes all three: it grades what arrived, and takes a root on its own."""
    assert check("", second) == EXIT_NOT_READY
    out = capsys.readouterr().out
    assert [line for line in out.splitlines() if line.startswith("✗") and problem in line]
    assert out.strip().splitlines()[-1].startswith("trace-check: not ready")


def spans(trace_id: str = "t1", **root: Any) -> list[dict[str, Any]]:
    """One good trace; an argument overrides a field of its root."""
    base = {"trace_id": trace_id, "service": "trace-check"}
    chain = {"openinference.span.kind": "CHAIN", "input.value": "How many orders shipped late?"}
    return [
        base | {"parent_id": "", "attributes": chain} | root,
        base | {"parent_id": "s1", "attributes": {"openinference.span.kind": "LLM"}},
    ]


def test_whole_traces_have_no_problem() -> None:
    assert problems_of(spans("t1") + spans("t2"), sent=2) == []


@pytest.mark.parametrize(
    ("trace", "problem"),
    [
        pytest.param(spans() + spans()[:1], "has 2 root spans", id="a step outside the request"),
        pytest.param(spans()[1:], "has 0 root spans", id="the root missing"),
        pytest.param(spans()[:1], "holds no LLM span", id="the model call missing"),
        pytest.param(
            spans(attributes={"input.value": " "}), "no input.value", id="the request's text blank"
        ),
        pytest.param(spans(service="orders"), "['orders', 'trace-check']", id="a name of its own"),
        pytest.param(spans("t1") + spans("t2"), "traces arrived: 2", id="a request in two traces"),
    ],
)
def test_a_broken_trace_is_named(trace: list[dict[str, Any]], problem: str) -> None:
    (found,) = problems_of(trace, sent=1)
    assert problem in found


def test_a_trace_the_grader_refuses_fails(capsys, monkeypatch: pytest.MonkeyPatch) -> None:
    """The grader's word counts even when nothing above it is wrong."""
    monkeypatch.setattr(trace_check, "problems_of", lambda spans, sent: [])
    assert check("no-input", "no-input") == EXIT_NOT_READY


def test_software_that_sends_with_no_endpoint_set_fails(capsys) -> None:
    """The kits fall back to other addresses, so software that calls their setup with no guard
    sends traces nobody asked for."""
    assert check("unguarded", "unguarded") == EXIT_NOT_READY
    out = capsys.readouterr().out
    assert "with OTEL_EXPORTER_OTLP_ENDPOINT unset" in out
    assert "2 requests, 2 traces" in out, "the trace of the run with no endpoint is not a request's"


def test_a_setting_of_the_callers_own_never_reaches_the_software(monkeypatch) -> None:
    """Someone with tracing configured in their shell must not have the check send there."""
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", "http://127.0.0.1:9")
    assert check("", "") == EXIT_OK


def test_the_fakes_port_reaches_the_software() -> None:
    request = f'test "$MODEL" = http://127.0.0.1:4242/v1 && {SOFTWARE}'
    code = main(
        [
            "--fake",
            'echo 4242 > "$PORT_FILE"; exec sleep 60',
            "--env",
            "MODEL=http://127.0.0.1:{fake_port}/v1",
            "--request",
            request,
            "--request",
            request,
        ]
    )
    assert code == EXIT_OK


def check_service(fault: str = "") -> int:
    ask = f"{GET} 'http://127.0.0.1:{{app_port}}/ask'"
    return main(
        [
            *("--serve", f"{SOFTWARE} serve {{app_port}} {fault}"),
            *("--ready", "http://127.0.0.1:{app_port}/ready"),
            *("--request", ask, "--request", ask),
        ]
    )


def test_a_service_passes_though_it_sends_its_traces_later(capsys) -> None:
    """A service exports in the background, so stopping it at the last answer loses its traces."""
    assert check_service() == EXIT_OK, capsys.readouterr().out


def test_a_service_that_sends_with_no_endpoint_set_fails(capsys) -> None:
    assert check_service("unguarded") == EXIT_NOT_READY
    assert "with OTEL_EXPORTER_OTLP_ENDPOINT unset" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("args", "reason"),
    [
        pytest.param(["--fake", "sleep 60"], "--fake", id="the fake gives no port"),
        pytest.param(["--fake", "exit 3"], "--fake exited 3", id="the fake dies"),
        pytest.param(
            ["--serve", "sleep 60", "--ready", "http://127.0.0.1:{app_port}/"],
            "--serve",
            id="the service never answers",
        ),
        pytest.param(["--request", "echo broken >&2; exit 7"], "broken", id="a request fails"),
    ],
)
def test_a_check_that_could_not_run_is_not_called_a_tracing_fault(
    capsys, args: list[str], reason: str
) -> None:
    code = main([*args, "--request", SOFTWARE, "--request", SOFTWARE])
    assert code == EXIT_CANNOT_GRADE
    out = capsys.readouterr().out
    assert out.startswith("trace-check: could not run · ")
    assert reason in out


@pytest.mark.parametrize(
    "args",
    [
        pytest.param(["--request", "true"], id="one request"),
        pytest.param(["--request", "true", "--request", "true", "--serve", "x"], id="no --ready"),
        pytest.param(["--request", "true", "--request", "true", "--env", "x"], id="no value"),
    ],
)
def test_a_call_that_proves_nothing_is_refused(args: list[str]) -> None:
    with pytest.raises(SystemExit) as refusal:
        main(args)
    assert refusal.value.code == EXIT_CANNOT_GRADE


def test_a_stopped_check_leaves_nothing_behind(tmp_path: Path) -> None:
    """A caller with a time limit stops a check part-way; a fake or a service left running
    would hold its port for whatever runs next."""
    fake = (
        f'echo $$ > {tmp_path}/fake; dirname "$PORT_FILE" > {tmp_path}/dir; echo 1 > "$PORT_FILE"'
    )
    serve = f"echo $$ > {tmp_path}/service; exec {SOFTWARE} serve {{app_port}}"
    process = subprocess.Popen(
        [
            *(sys.executable, "-m", "trace_validator.trace_check"),
            *("--fake", f"{fake}; exec sleep 60"),
            *("--serve", serve, "--ready", "http://127.0.0.1:{app_port}/ready"),
            *("--request", f"touch {tmp_path}/asked; exec sleep 60", "--request", "true"),
        ],
        env=os.environ | {"PYTHONPATH": str(TESTS.parent / "src")},
    )
    until = time.monotonic() + 20
    while not (tmp_path / "asked").exists() and time.monotonic() < until:
        time.sleep(0.05)
    process.send_signal(signal.SIGTERM)

    assert process.wait(20) == EXIT_CANNOT_GRADE
    for name in ("fake", "service"):
        with pytest.raises(ProcessLookupError):
            os.kill(int((tmp_path / name).read_text()), 0)
    assert not Path((tmp_path / "dir").read_text().strip()).exists()
