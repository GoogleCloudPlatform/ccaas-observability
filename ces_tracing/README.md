# CXAS Tracing Service

This folder contains the source code, build scripts, and unit test suites for the **CXAS Tracer** (`ces-tracer`) service. The service runs as a lightweight Cloud Run container triggered by Dialogflow `CompleteConversation` Cloud Audit Logs delivered by a Log Router sink and Pub/Sub push subscription (or direct HTTP invocation). When a conversation finishes, the service:

1. Resolves the target **CX Agent Studio (CXAS)** app either dynamically from the Dialogflow `ConversationProfile` (`automatedAgentConfig.agent`) or via static configuration overrides (`APP_CONFIGS`). Non-CXAS conversations (e.g., standard Dialogflow CX agents) are automatically skipped.
2. Fetches the completed CXAS conversation turns and nested spans from the Customer Engagement Suite (CES) v1 REST API (`ces.googleapis.com`).
3. Unless `INCLUDE_CLOUD_LOGS=false`, fetches correlated Cloud Logging entries for the session in a single batched `entries:list` query when Dialogflow and CXAS share a project (2 when cross-project), bounded to a padded conversation timestamp window:
   * Dialogflow Cloud Audit Logs (`cloudaudit.googleapis.com%2Fdata_access`), grouping streaming operations (`BidiStreamingAnalyzeContent`) into operation spans and point events (`CreateConversation`, `CompleteConversation`) into short spans.
   * Dialogflow Telephony incoming call events (`dialogflow.googleapis.com%2Fincoming_call`, such as `connectCall` and `disconnectCall`).
   * CXAS response logs (`ces.googleapis.com%2Fresponses`) to enrich turn spans with `turn_completed` status and supervisor issue detections (`supervisor.has_issue`, `supervisor.detection[i].issue_type`, `supervisor.detection[i].details`).
   *(When `INCLUDE_CLOUD_LOGS=false`, no Cloud Logging read queries are executed and `INITIAL_DELAY_SECONDS` is skipped; traces are reconstructed directly from the triggering `CompleteConversation` event and the CES `GetConversation` API.)*
4. Exports the reconstructed hierarchical trace over **OTLP/HTTP** (`ExportTraceServiceRequest`, `http/protobuf` by default or `http/json`), annotated with **OpenTelemetry GenAI semantic conventions** (`gen_ai.*`, `mcp.method.name`, `server.*`/`url.full`, `error.type`, explicit `SpanKind`, resource `gen_ai.main_agent.*`, opt-in structured `AnyValue` messages/tool I/O via `OTEL_INSTRUMENTATION_GENAI_CAPTURE_CONTENT`, optional strict span naming via `OTEL_GENAI_SPAN_NAMES`, and optional allowlisted CXAS session variables mapped onto the Conversation root span via `SESSION_VARIABLE_ATTRIBUTES`), targeting **Google Cloud Telemetry API** (`https://telemetry.googleapis.com/v1/traces`) by default or any custom OTLP collector configured via `OTEL_EXPORTER_OTLP_TRACES_ENDPOINT` / `OTEL_EXPORTER_OTLP_ENDPOINT` (with optional `OTEL_EXPORTER_OTLP_INSECURE=true` to bypass TLS verification for internal self-signed collectors).

---

## W3C `traceparent` Correlation with Downstream CXAS Tools

To enable end-to-end distributed tracing across CXAS Python tools and downstream HTTP services (such as Cloud Run microservices), `ces-tracer` uses deterministic hashing:

* **Trace ID (128-bit / 32 hex chars):** `MD5(session_id)`
* **Span ID (64-bit / 16 hex chars):** `SHA256(identifier)[:16]`
* **CXAS span IDs**, in order of precedence:
  1. **Propagated `traceparent`:** for a child tool span (a tool called by a Python tool or callback), the span ID CXAS actually sent downstream, if its trace ID matches `MD5(session_id)`. For OpenAPI tools this is the `traceparent` argument (declared `in: header`), which CES records in the tool span's arguments. For MCP tools, whose custom headers are not recorded, it is the n-th `traceparent tool=<tool_name> <traceparent>` line printed by the calling Python tool or callback.
  2. **Tool call ID:** when a CXAS span contains the attribute `"tool call id"`, `SHA256(tool_call_id)[:16]`. CES records an async tool twice (a short "scheduled" span and the completed run in a later turn); the completed run keeps this ID and is nested under the scheduled span, which gets `SHA256(f"{tool_call_id}/scheduled")[:16]`.
  3. **Child tool call:** for a child tool span without a tool call ID, `SHA256(f"{parent_span_id}/{tool_name}/{n}")[:16]`, where `n` is 1 for the first call of that tool under the same parent, 2 for the second, and so on (in start-time order).
  4. **Fallback:** `SHA256(f"{parent_span_id}/{span_name}/{start_time}")[:16]`.

When a CXAS Python tool called by the LLM injects `traceparent: 00-{MD5(session_id)}-{SHA256(function_call_id)[:16]}-01` on its own outbound HTTP requests, or `00-{MD5(session_id)}-{SHA256(f"{SHA256(function_call_id)[:16]}/{tool_name}/{n}")[:16]}-01` on the n-th call of a child OpenAPI or MCP tool, Google Cloud Trace parents the downstream Cloud Run HTTP spans directly under the corresponding CXAS span. Tools called from callbacks have no `function_call_id`; they can send any span ID, as long as it is propagated as described in 1.

---

## Directory Structure

* `src/`: The Python Flask application (`main.py`), transformation and correlation engine (`transform.py`), `Dockerfile`, and `requirements.txt`.
* `tests/`: Unit test suites for trace span transformation (`test_transform.py`), event handling / ConversationProfile resolution / idempotency guard (`test_main.py`), and golden-file conversation fixtures (`test_fixtures.py`), plus fixture helper scripts (`fetch_conversation.py`, `make_fixture.py`, `upload_fixture_trace.py`). See [`tests/README.md`](./tests/README.md).
* `build_and_push.sh`: Build automation script to containerize and publish the service to Artifact Registry.

---

## How to Build and Push the Container Image

The Cloud Run service requires the container image to be hosted in an Artifact Registry repository. Use the provided [build_and_push.sh](./build_and_push.sh) script to build and push the container:

```bash
# Give execution permission to the script if not already done
chmod +x ces_tracing/build_and_push.sh

# Run the build script (uses Google Cloud Build by default)
./ces_tracing/build_and_push.sh <REGION> <PROJECT_ID> <REPOSITORY_NAME> <TAG>
```

To build locally using Docker instead of Cloud Build, append `--local`:

```bash
./ces_tracing/build_and_push.sh <REGION> <PROJECT_ID> <REPOSITORY_NAME> <TAG> --local
```

---

## Running Unit Tests

No external cloud dependencies are required to run the test suite locally. Run the tests from the repository root directory:

```bash
python3 -m unittest discover -s ces_tracing/tests -v
```

---

## Manual / On-Demand Invocation

In addition to handling Pub/Sub push envelopes (and Eventarc CloudEvents), the service also accepts direct JSON `POST` requests to trace or backfill a specific conversation session on demand:

```bash
curl -X POST "${CLOUD_RUN_URL}/" \
  -H "Authorization: Bearer $(gcloud auth print-identity-token)" \
  -H "Content-Type: application/json" \
  -d '{
    "session_id": "<SESSION_ID>",
    "project_id": "<CES_PROJECT_ID>",
    "location": "eu",
    "app_id": "<CES_APP_ID>"
  }'
```

By default (`SKIP_IF_TRACE_EXISTS=true`), the service skips conversations whose root span already exists in Cloud Trace. Add `"force": true` to the request body to re-trace a conversation anyway.

---

## Deploying the Service

To provision the Cloud Run service, Log Router sink, Pub/Sub topic and push subscription, service accounts, and IAM bindings, use the Terraform module in [`modules/ces_tracer/`](../modules/ces_tracer/README.md).
