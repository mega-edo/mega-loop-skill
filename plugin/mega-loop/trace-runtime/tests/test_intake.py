"""The intake takes what a trace store takes and refuses what one refuses."""

from __future__ import annotations

import gzip
import http.client
import json
import threading
from collections.abc import Iterator

import pytest
from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import ExportTraceServiceRequest

from trace_validator.intake import ROUTE, Intake

AUTH = {"Authorization": "Basic dGVzdA=="}
JSON_TYPE = {"Content-Type": "application/json"}

TRACE_ID = "0af7651916cd43dd8448eb211c80319c"
SPAN_ID = "b7ad6b7169203331"
PARENT_ID = "00f067aa0ba902b7"

WANT = {
    "trace_id": TRACE_ID,
    "span_id": SPAN_ID,
    "parent_id": PARENT_ID,
    "name": "ask",
    "start_time": 1000,
    "end_time": 2000,
    "status_code": "ERROR",
    "status_message": "boom",
    "attributes": {"input.value": "hi", "tokens": 7, "tags": ["a", "b"], "meta": {"ok": True}},
    "service": "shop",
}


def json_body() -> bytes:
    span = {
        "traceId": TRACE_ID,
        "spanId": SPAN_ID,
        "parentSpanId": PARENT_ID,
        "name": "ask",
        "startTimeUnixNano": "1000",
        "endTimeUnixNano": "2000",
        "status": {"code": 2, "message": "boom"},
        "attributes": [
            {"key": "input.value", "value": {"stringValue": "hi"}},
            {"key": "tokens", "value": {"intValue": "7"}},
            {
                "key": "tags",
                "value": {"arrayValue": {"values": [{"stringValue": "a"}, {"stringValue": "b"}]}},
            },
            {
                "key": "meta",
                "value": {"kvlistValue": {"values": [{"key": "ok", "value": {"boolValue": True}}]}},
            },
        ],
    }
    resource = {"attributes": [{"key": "service.name", "value": {"stringValue": "shop"}}]}
    resource_spans = {"resource": resource, "scopeSpans": [{"spans": [span]}]}
    return json.dumps({"resourceSpans": [resource_spans]}).encode()


def protobuf_body() -> bytes:
    request = ExportTraceServiceRequest()
    resource_spans = request.resource_spans.add()
    resource_spans.resource.attributes.add(key="service.name").value.string_value = "shop"
    span = resource_spans.scope_spans.add().spans.add(
        trace_id=bytes.fromhex(TRACE_ID),
        span_id=bytes.fromhex(SPAN_ID),
        parent_span_id=bytes.fromhex(PARENT_ID),
        name="ask",
        start_time_unix_nano=1000,
        end_time_unix_nano=2000,
    )
    span.status.code = 2
    span.status.message = "boom"
    span.attributes.add(key="input.value").value.string_value = "hi"
    span.attributes.add(key="tokens").value.int_value = 7
    tags = span.attributes.add(key="tags").value.array_value.values
    tags.add().string_value = "a"
    tags.add().string_value = "b"
    meta = span.attributes.add(key="meta").value.kvlist_value.values
    meta.add(key="ok").value.bool_value = True
    return bytes(request.SerializeToString())


@pytest.fixture
def intake() -> Iterator[Intake]:
    server = Intake()
    threading.Thread(target=server.serve_forever, args=(0.05,), daemon=True).start()
    yield server
    server.shutdown()
    server.server_close()


def post(
    intake: Intake, body: bytes, headers: dict[str, str], path: str = ROUTE, chunked: bool = False
) -> int:
    connection = http.client.HTTPConnection("127.0.0.1", intake.server_port, timeout=5)
    # http.client sends an iterable without a length, so it goes out chunked.
    connection.request("POST", path, iter([body[:40], body[40:]]) if chunked else body, headers)
    status = connection.getresponse().status
    connection.close()
    return status


@pytest.mark.parametrize("transport", ["length", "chunked", "gzip"])
@pytest.mark.parametrize("encoding", ["json", "protobuf"])
def test_an_export_is_read_whatever_its_encoding_and_transport(
    intake: Intake, encoding: str, transport: str
) -> None:
    """The Node kit sends JSON in chunks and the Python kit protobuf with a length. An intake that
    reads only one of them reports "no traces" for software whose tracing works."""
    body = json_body() if encoding == "json" else protobuf_body()
    headers = AUTH | {"Content-Type": "application/x-protobuf"}
    if encoding == "json":
        headers |= JSON_TYPE
    if transport == "gzip":
        body = gzip.compress(body)
        headers |= {"Content-Encoding": "gzip"}

    assert post(intake, body, headers, chunked=transport == "chunked") == 200
    assert intake.spans == [WANT]
    assert intake.refused == []


@pytest.mark.parametrize(
    ("path", "headers", "body", "status"),
    [
        pytest.param(ROUTE, {}, json_body(), 401, id="no authorization header"),
        pytest.param(ROUTE, {"Authorization": "Bearer x"}, json_body(), 401, id="not basic"),
        pytest.param("/v1/traces", AUTH, json_body(), 404, id="another path"),
        pytest.param(ROUTE, AUTH, b"", 400, id="empty"),
        pytest.param(ROUTE, AUTH, b"\xff\xff", 400, id="unreadable"),
        pytest.param(
            ROUTE, AUTH | {"Content-Encoding": "gzip"}, b"not gzip", 400, id="not the gzip it says"
        ),
    ],
)
def test_an_export_a_store_would_refuse_is_refused_and_keeps_no_span(
    intake: Intake, path: str, headers: dict[str, str], body: bytes, status: int
) -> None:
    assert post(intake, body, headers | JSON_TYPE, path=path) == status
    assert intake.spans == []
    assert [refusal[:3] for refusal in intake.refused] == [str(status)]


def test_every_export_is_counted_even_a_refused_one(intake: Intake) -> None:
    """With tracing switched off nothing may be sent at all, so a refused export still counts."""
    post(intake, json_body(), {})
    post(intake, json_body(), AUTH | JSON_TYPE)
    assert intake.received == 2
