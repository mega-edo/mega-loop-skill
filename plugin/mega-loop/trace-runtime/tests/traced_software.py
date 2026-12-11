"""A stand-in for software somebody instrumented; `test_trace_check.py` runs it as a command.

One run is one request, which sends one trace the way the kits do. An argument breaks one thing:

    python traced_software.py [unguarded | mute | no-llm | no-input | no-auth]
    python traced_software.py serve PORT [unguarded]

The service takes GET /ask as a request and GET /ready as a sign of life. It exports as the SDKs'
batch processor does: in the background, after a delay, and never when it is simply killed.
"""

from __future__ import annotations

import json
import os
import secrets
import sys
import threading
import urllib.error
import urllib.parse
import urllib.request
from contextlib import suppress
from http.server import BaseHTTPRequestHandler, HTTPServer


def attribute(key: str, value: str) -> dict[str, object]:
    return {"key": key, "value": {"stringValue": value}}


def span(kind: str, trace_id: str, parent: str, **attributes: str) -> dict[str, object]:
    return {
        "traceId": trace_id,
        "spanId": secrets.token_hex(8),
        "parentSpanId": parent,
        "name": kind.lower(),
        "startTimeUnixNano": "1765000000000000000",
        "endTimeUnixNano": "1765000001000000000",
        "status": {"code": 1},
        "attributes": [
            attribute("openinference.span.kind", kind),
            *(attribute(k.replace("_", "."), v) for k, v in attributes.items()),
        ],
    }


def ask(fault: str) -> None:
    endpoint = os.environ.get("OTEL_EXPORTER_OTLP_ENDPOINT")
    if not endpoint and fault == "unguarded":
        endpoint = os.environ["LANGFUSE_BASE_URL"] + "/api/public/otel"
    if not endpoint or fault == "mute":
        return

    trace_id = secrets.token_hex(16)
    request = {} if fault == "no-input" else {"input_value": "How many orders shipped late?"}
    root = span("CHAIN", trace_id, "", output_value="2 orders.", **request)
    spans = [root]
    if fault != "no-llm":
        spans.append(
            span(
                "LLM",
                trace_id,
                str(root["spanId"]),
                input_value="How many orders shipped late?",
                output_value="2 orders.",
            )
        )

    name = os.environ.get("OTEL_SERVICE_NAME", "orders")
    resource = {"attributes": [attribute("service.name", name)]}
    body = {"resourceSpans": [{"resource": resource, "scopeSpans": [{"spans": spans}]}]}
    headers = {"Content-Type": "application/json"}
    if fault != "no-auth":
        pairs = os.environ.get("OTEL_EXPORTER_OTLP_HEADERS", "Authorization=Basic%20off")
        key, _, value = pairs.partition("=")
        headers[key] = urllib.parse.unquote(value)
    export = urllib.request.Request(endpoint + "/v1/traces", json.dumps(body).encode(), headers)
    # An OpenTelemetry exporter logs a refusal and carries on.
    with suppress(urllib.error.HTTPError):
        urllib.request.urlopen(export, timeout=5).close()


class Service(BaseHTTPRequestHandler):
    fault = ""

    def do_GET(self) -> None:
        if self.path == "/ask":
            delay = float(os.environ.get("OTEL_BSP_SCHEDULE_DELAY", "5000")) / 1000
            threading.Timer(delay, ask, [self.fault]).start()
        self.send_response(200)
        self.end_headers()

    def log_message(self, *args: object) -> None:
        pass


if __name__ == "__main__":
    fault, *rest = sys.argv[1:] or [""]
    if fault == "serve":
        Service.fault = "".join(rest[1:])
        HTTPServer(("127.0.0.1", int(rest[0])), Service).serve_forever()
    ask(fault)
