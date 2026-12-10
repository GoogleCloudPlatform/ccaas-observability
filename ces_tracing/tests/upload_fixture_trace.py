# Copyright 2026 Google LLC
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#      http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Step 3 of 3: uploads a fixture's OTLP trace file to Google Cloud Telemetry API or a custom OTLP endpoint.

  1. fetch_conversation.py     CES GetConversation -> fixtures/conversation_<name>.json
  2. make_fixture.py           tracer transform    -> fixtures/expected_trace_<name>.json
  3. upload_fixture_trace.py   upload that OTLP trace file              (this script)

  python3 ces_tracing/tests/upload_fixture_trace.py <name> --project <trace-project>

This script only reads fixtures/expected_trace_<name>.json (OTLP/JSON ExportTraceServiceRequest)
and POSTs it over OTLP/HTTP (`application/json`). It does not run the tracer's transform and
applies no redaction of its own: what is uploaded is what step 2 wrote.
Two adjustments are made so repeated uploads stay viewable:
  * all timestamps are shifted by one offset so the trace ends now (durations are unchanged);
  * a new random trace ID is used, so uploads do not pile up on one trace.
Span IDs, parent links and attributes are never changed.

Options:
  --endpoint URL   custom OTLP/HTTP traces URL (defaults to https://telemetry.googleapis.com/v1/traces)
  --insecure       disable TLS certificate verification for custom HTTPS endpoints
  --keep-times     upload the recorded timestamps as they are
  --keep-trace-id  upload under the trace ID stored in the file
  --dry-run        print what would be sent; do not call the API
  --adc            authenticate with Application Default Credentials (for Google Telemetry API)

When uploading to Google Cloud Telemetry API, authentication uses the active gcloud account
(gcloud auth print-access-token) by default, or Application Default Credentials with --adc;
the identity used needs telemetry.traces.write on the project (included in roles/cloudtrace.agent
and roles/telemetry.tracesWriter). Custom non-Google endpoints are called without auth headers.
"""

import argparse
import copy
import json
import os
import re
import ssl
import subprocess
import time
import urllib.error
import urllib.request
import uuid
from typing import Any, Dict, Optional
from urllib.parse import urlparse

FIXTURES_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fixtures")
DEFAULT_ENDPOINT = "https://telemetry.googleapis.com/v1/traces"
_GCP_TELEMETRY_HOST_RE = re.compile(r"^(?:[a-z0-9-]+-)?telemetry\.googleapis\.com$")


def trace_path(name: str) -> str:
    return os.path.join(FIXTURES_DIR, f"expected_trace_{name}.json")


def is_gcp_telemetry_endpoint(endpoint: str) -> bool:
    host = (urlparse(endpoint).hostname or "").lower()
    return bool(_GCP_TELEMETRY_HOST_RE.match(host))


def normalize_endpoint(endpoint: str) -> str:
    stripped = endpoint.strip().rstrip("/")
    if not stripped:
        return DEFAULT_ENDPOINT
    if stripped.endswith("/v1/traces"):
        return stripped
    return f"{stripped}/v1/traces"


def load_export_request(name: str) -> Dict[str, Any]:
    path = trace_path(name)
    if not os.path.exists(path):
        raise SystemExit(f"{path} not found; run make_fixture.py {name} first.")
    with open(path) as f:
        return json.load(f)


def prepare_request(
    payload: Dict[str, Any], project: str, keep_times: bool, keep_trace_id: bool
) -> Dict[str, Any]:
    """Returns {'trace_id', 'payload', 'spans'} with gcp.project_id retargeted and times shifted."""
    out = copy.deepcopy(payload)
    res_span = out["resourceSpans"][0]
    res_attrs = res_span.setdefault("resource", {}).setdefault("attributes", [])
    updated_proj = False
    for kv in res_attrs:
        if kv.get("key") == "gcp.project_id":
            kv["value"] = {"stringValue": project}
            updated_proj = True
    if not updated_proj and project:
        res_attrs.append({"key": "gcp.project_id", "value": {"stringValue": project}})

    spans = res_span["scopeSpans"][0]["spans"]
    trace_id = spans[0]["traceId"] if keep_trace_id else uuid.uuid4().hex

    offset_ns = 0
    if not keep_times:
        latest_ns = max(int(s["endTimeUnixNano"]) for s in spans)
        offset_ns = time.time_ns() - latest_ns

    for span in spans:
        span["traceId"] = trace_id
        if offset_ns:
            span["startTimeUnixNano"] = str(int(span["startTimeUnixNano"]) + offset_ns)
            span["endTimeUnixNano"] = str(int(span["endTimeUnixNano"]) + offset_ns)

    return {"trace_id": trace_id, "payload": out, "spans": spans}


def access_token(use_adc: bool = False) -> str:
    """Returns an access token for the active gcloud account, or for ADC if use_adc is set."""
    cmd = ["gcloud", "auth"] + (["application-default"] if use_adc else []) + ["print-access-token"]
    result = subprocess.run(cmd, capture_output=True, text=True)
    if result.returncode != 0:
        source = "Application Default Credentials" if use_adc else "the active gcloud account"
        raise SystemExit(f"Could not get an access token for {source}:\n{result.stderr.strip()}")
    return result.stdout.strip()


def send_otlp_json(
    endpoint: str,
    payload: Dict[str, Any],
    project: str,
    token: Optional[str] = None,
    insecure: bool = False,
) -> None:
    req = urllib.request.Request(
        endpoint,
        data=json.dumps(payload).encode("utf-8"),
        method="POST",
    )
    req.add_header("Content-Type", "application/json")
    is_gcp = is_gcp_telemetry_endpoint(endpoint)
    if is_gcp and token:
        req.add_header("Authorization", f"Bearer {token}")
        if project:
            req.add_header("x-goog-user-project", project)

    context = None
    if insecure and not is_gcp and endpoint.lower().startswith("https://"):
        context = ssl._create_unverified_context()

    try:
        with urllib.request.urlopen(req, timeout=30, context=context) as resp:
            body = resp.read().decode("utf-8", "replace")
            print(f"OTLP export to {endpoint}: HTTP {resp.status}")
            if body.strip():
                print(f"Response: {body.strip()}")
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8", "replace")
        raise SystemExit(f"OTLP export failed with HTTP {e.code}:\n{body}")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("name", help="fixture name, e.g. callback_openapi")
    parser.add_argument("--project", required=True, help="GCP project ID (set in resource gcp.project_id)")
    parser.add_argument("--endpoint", default=DEFAULT_ENDPOINT, help=f"OTLP/HTTP traces endpoint (default: {DEFAULT_ENDPOINT})")
    parser.add_argument("--insecure", action="store_true", help="skip TLS verification for custom HTTPS endpoints")
    parser.add_argument("--keep-times", action="store_true")
    parser.add_argument("--keep-trace-id", action="store_true")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--adc", action="store_true", help="authenticate with Application Default Credentials")
    args = parser.parse_args()

    endpoint = normalize_endpoint(args.endpoint)
    prepared = prepare_request(load_export_request(args.name), args.project, args.keep_times, args.keep_trace_id)
    spans, trace_id, payload = prepared["spans"], prepared["trace_id"], prepared["payload"]
    print(f"trace file: {trace_path(args.name)} ({len(spans)} spans)")
    print(f"endpoint: {endpoint}")
    print(f"project: {args.project}")
    print(f"trace ID: {trace_id}")

    if args.dry_run:
        print("dry run: nothing sent. First span that would be written:")
        print(json.dumps(spans[0], indent=2, ensure_ascii=False))
        return

    token = access_token(args.adc) if is_gcp_telemetry_endpoint(endpoint) else None
    send_otlp_json(endpoint, payload, args.project, token=token, insecure=args.insecure)
    if is_gcp_telemetry_endpoint(endpoint):
        print("Spans can take a few seconds to become visible.")
        print(f"https://console.cloud.google.com/traces/explorer;traceId={trace_id}?project={args.project}")


if __name__ == "__main__":
    main()
