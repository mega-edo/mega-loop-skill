"""A local stand-in for a trace store's OTLP route.

It takes what the store takes — OTLP over HTTP, protobuf or JSON, sent whole or in chunks, with an
authorization header in HTTP basic form — and refuses the rest with the status the store would
answer. Spans are kept in the shape `--file` reads, plus the resource's `service.name`.
"""

from __future__ import annotations

import gzip
import json
import threading
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import (
    ExportTraceServiceRequest,
    ExportTraceServiceResponse,
)

ROUTE = "/api/public/otel/v1/traces"
_STATUS = {0: "UNSET", 1: "OK", 2: "ERROR"}


class Intake(ThreadingHTTPServer):
    def __init__(self) -> None:
        super().__init__(("127.0.0.1", 0), _Handler)
        self.lock = threading.Lock()
        self.received = 0
        self.refused: list[str] = []
        self.spans: list[dict[str, Any]] = []


class _Handler(BaseHTTPRequestHandler):
    server: Intake

    def do_POST(self) -> None:
        body = self._body()
        with self.server.lock:
            self.server.received += 1
        if self.path != ROUTE:
            self._refuse(404, f"sent to {self.path}, not <the endpoint>/v1/traces")
        elif self.headers.get("authorization", "").split(" ")[0].lower() != "basic":
            self._refuse(401, "sent without the header of OTEL_EXPORTER_OTLP_HEADERS")
        else:
            self._take(body)

    def _take(self, body: bytes) -> None:
        is_json = "json" in self.headers.get("content-type", "")
        try:
            if self.headers.get("content-encoding") == "gzip":
                body = gzip.decompress(body)
            spans = list(_from_json(body) if is_json else _from_protobuf(body))
        except Exception:
            spans = []
        if not spans:
            self._refuse(400, "no span could be read in the body")
            return
        with self.server.lock:
            self.server.spans.extend(spans)
        self._answer(200, b"{}" if is_json else ExportTraceServiceResponse().SerializeToString())

    def _body(self) -> bytes:
        if "chunked" not in self.headers.get("transfer-encoding", "").lower():
            return self.rfile.read(int(self.headers.get("content-length", 0)))
        body = b""
        while size := int(self.rfile.readline().split(b";")[0].strip() or b"0", 16):
            body += self.rfile.read(size)
            self.rfile.readline()
        return body

    def _refuse(self, status: int, reason: str) -> None:
        with self.server.lock:
            self.server.refused.append(f"{status}, {reason}")
        self._answer(status, reason.encode())

    def _answer(self, status: int, body: bytes) -> None:
        self.send_response(status)
        self.send_header("content-length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format: str, *args: Any) -> None:
        pass


def _from_protobuf(body: bytes) -> Iterator[dict[str, Any]]:
    for resource in ExportTraceServiceRequest.FromString(body).resource_spans:
        service = _pb_attributes(resource.resource.attributes).get("service.name")
        for scope in resource.scope_spans:
            for span in scope.spans:
                yield {
                    "trace_id": span.trace_id.hex(),
                    "span_id": span.span_id.hex(),
                    "parent_id": span.parent_span_id.hex(),
                    "name": span.name,
                    "start_time": span.start_time_unix_nano,
                    "end_time": span.end_time_unix_nano,
                    "status_code": _STATUS[span.status.code],
                    "status_message": span.status.message,
                    "attributes": _pb_attributes(span.attributes),
                    "service": service,
                }


def _pb_attributes(pairs: Any) -> dict[str, Any]:
    return {pair.key: _pb_value(pair.value) for pair in pairs}


def _pb_value(value: Any) -> Any:
    kind = value.WhichOneof("value")
    if kind == "array_value":
        return [_pb_value(item) for item in value.array_value.values]
    if kind == "kvlist_value":
        return _pb_attributes(value.kvlist_value.values)
    return getattr(value, kind) if kind else None


def _from_json(body: bytes) -> Iterator[dict[str, Any]]:
    for resource in json.loads(body)["resourceSpans"]:
        service = _json_attributes(resource.get("resource", {})).get("service.name")
        for scope in resource.get("scopeSpans", []):
            for span in scope.get("spans", []):
                status = span.get("status", {})
                yield {
                    "trace_id": span["traceId"],
                    "span_id": span["spanId"],
                    "parent_id": span.get("parentSpanId", ""),
                    "name": span["name"],
                    "start_time": int(span["startTimeUnixNano"]),
                    "end_time": int(span["endTimeUnixNano"]),
                    "status_code": _STATUS[status.get("code", 0)],
                    "status_message": status.get("message", ""),
                    "attributes": _json_attributes(span),
                    "service": service,
                }


def _json_attributes(owner: dict[str, Any]) -> dict[str, Any]:
    return {pair["key"]: _json_value(pair["value"]) for pair in owner.get("attributes", [])}


def _json_value(value: dict[str, Any]) -> Any:
    if "arrayValue" in value:
        return [_json_value(item) for item in value["arrayValue"].get("values", [])]
    if "kvlistValue" in value:
        pairs = value["kvlistValue"].get("values", [])
        return {pair["key"]: _json_value(pair["value"]) for pair in pairs}
    if "intValue" in value:
        return int(value["intValue"])
    return next(iter(value.values()), None)
