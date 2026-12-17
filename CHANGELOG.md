## Unreleased

**Bug Fixes & Improvements**
*   **CXAS Tracer — Allowlisted Session Variable Root Span Attributes (`ces_tracing`, `modules/ces_tracer`, PREVIEW):** Added an opt-in `session_variable_attributes` map input (`SESSION_VARIABLE_ATTRIBUTES` JSON environment variable, default `{}`) to expose specific CXAS session variables as queryable attributes on the Conversation root span (for example, mapping telephony SIP headers like `"x-headers.x-call-correlation-id" = "call.correlation_id"` or top-level variables like `"route" = "ces.session.route"`).
    *   **Chronological State Reconstruction & Nested Lookup:** Reconstructs final session variable state by deep-merging `defaultVariables` and `updatedVariables` across all conversation turns in order, supporting both top-level keys and dot-separated nested paths (including case-insensitive and dotted header matching inside `x-headers`). Missing, `null`, and empty/whitespace-only values are omitted.
    *   **Explicit Allowlist Privacy Model:** No session variables are read or emitted unless explicitly listed. Allowlisted variables bypass `redact_pii = true` so operational correlation identifiers remain searchable in Cloud Trace and external OTLP backends while conversation content stays redacted.
*   **CXAS Tracer — OpenTelemetry GenAI Semantic Conventions (`ces_tracing`, `modules/ces_tracer`, PREVIEW):** Annotated reconstructed CXAS traces with [OpenTelemetry GenAI semantic conventions](https://github.com/open-telemetry/semantic-conventions-genai) so traces integrate natively with Cloud Trace Explorer's GenAI views and external OTLP backends (such as Dynatrace):
    *   **Span Kinds & Core Attributes:** Sets explicit OTLP `SpanKind` (`CLIENT` on `LLM`, `TTS`, and `McpTool`; `INTERNAL` on Conversation, Turn, other `Tool`/`Async Tool`, `VAD`, `Callback`, and audit spans), `gen_ai.operation.name` (`invoke_agent`, `realtime_inference`, `generate_content`, `execute_tool`, `user_speech`), `gen_ai.provider.name` (`gcp.gen_ai`), `gen_ai.conversation.id`, `gen_ai.agent.{id,name,invocation.root}`, `gen_ai.request.model`/`gen_ai.response.model`, `gen_ai.request.stream`, `gen_ai.response.time_to_first_chunk` (native OTLP `doubleValue` in seconds), `gen_ai.output.type`, `gen_ai.usage.*` (including per-modality `text.input_tokens` / `audio.output_tokens` on model-backed `TTS` spans and summed token counts on Turn and Conversation spans), `gen_ai.tool.{name,type,call.id}`, `gen_ai.transfer.{mode,target.name}`, `mcp.method.name` (`tools/call`), `server.address`/`server.port`/`url.full` (with query parameters stripped when `redact_pii = true`), `error.type` on failing CES and audit spans, and resource-level `gen_ai.main_agent.{id,name}`. Replaces redundant raw CES attribute keys (`model`, `agent`, `input token count`, `output token count`, `cached token count`, `thought token count`, `tts input token count`, `tts output token count`, `time to first chunk (ms)`, `time to first audio (ms)` on `TTS`, `name`, `tool call id`, `request uri`, `args`, `response`) while preserving CES-specific attributes (`type`, `stdout`, `stage`, `voice`, `barge-in`, `audio duration (ms)`, `error`, `errorCode`, etc.).
    *   **Opt-In Structured Content Capture & Span Naming Toggle:** Added recursive OTLP `AnyValue` (`kvlistValue`/`arrayValue`) serialization for `gen_ai.input.messages`, `gen_ai.output.messages`, `gen_ai.tool.call.arguments`, and `gen_ai.tool.call.result`, gated by `OTEL_INSTRUMENTATION_GENAI_CAPTURE_CONTENT` / Terraform `genai_capture_content` (auto-enabled as `SPAN_ONLY` when `redact_pii = false`, and always suppressed when `redact_pii = true`). Keeps human-readable CXAS span display names by default, with an opt-in `OTEL_GENAI_SPAN_NAMES=true` / Terraform `genai_span_names = true` toggle for strict OTel spec span names (`invoke_agent <agent>`, `realtime_inference <model>`, `execute_tool <tool>`, `tools/call <tool>`, `user_speech`).
*   **CXAS Tracer — Native OTLP/HTTP Export & Custom Collector Support (`ces_tracing`, `modules/ces_tracer`, PREVIEW):** Migrated trace export from legacy Cloud Trace v2 (`BatchWriteSpans`) to native **OTLP/HTTP** (`ExportTraceServiceRequest` via `opentelemetry-proto`), lifting legacy 128-byte span name and 256-byte attribute truncation caps (to 1 KiB / 16 KiB) and preserving native `doubleValue` floats and OTLP `STATUS_CODE_ERROR` span statuses.
    *   **Default Google Cloud Export:** Targets `https://telemetry.googleapis.com/v1/traces` with Google ADC authentication and `gcp.project_id` + `service.name` resource attributes (`roles/cloudtrace.agent` already includes `telemetry.traces.write`; `telemetry.googleapis.com` is now included when `enable_apis = true`).
    *   **Custom Unauthenticated OTLP Collectors (e.g. In-VPC Collector / Dynatrace Forwarder):** Added standard OTel env vars (`OTEL_EXPORTER_OTLP_TRACES_ENDPOINT`, `OTEL_EXPORTER_OTLP_ENDPOINT`, `OTEL_EXPORTER_OTLP_PROTOCOL` [`http/protobuf` | `http/json`], `OTEL_EXPORTER_OTLP_INSECURE`, `OTEL_SERVICE_NAME`) and matching Terraform inputs (`otlp_endpoint`, `otlp_protocol`, `otlp_insecure`, `otlp_service_name`). Custom endpoints never receive Google ADC Bearer tokens and automatically bypass the Cloud Trace v1 `skip_if_trace_exists` check.
*   **CXAS Tracer — Cloud Trace Error Status on Failing Spans (`ces_tracing`, PREVIEW):** Populates Cloud Trace v2 `Span.status` (`google.rpc.Status`) for failing CXAS spans (such as OpenAPI/MCP/Python tool calls or callbacks reporting `attributes.error` or an error response, e.g. VPC-SC `PERMISSION_DENIED` or HTTP 500 `INTERNAL`) and non-zero Dialogflow audit log spans (`protoPayload.status.code != 0`). Failing spans now appear with Cloud Trace Explorer's error indicator, are filterable by error status, and retain up to 1024 characters of the error message in `status.message`.
*   **CXAS Tracer — Descriptive Span Display Names (`ces_tracing`, PREVIEW):** Cloud Trace span display names for CXAS callbacks, tools, async tools, and LLM invocations now include their non-PII identifying attributes when present: `Callback (<stage>)` (e.g. `Callback (BeforeModel)`), `<type> (<name>)` for tools (e.g. `OpenApiTool (fetch_customer_profile)`, `PythonFunctionTool (greet_user)`, `McpTool (...)`, falling back to `Tool (<name>)` when `type` is absent), `Async <type> (<name>)` for async tools, and `LLM (<agent>)`. Span ID calculation and async tool pairing still use the raw CXAS span name, so span IDs and W3C `traceparent` correlation are unchanged, and display names remain readable when `redact_pii = true`.
*   **CXAS Tracer — Tool Names No Longer Redacted (`ces_tracing`, PREVIEW):** With `redact_pii = true` (the default), the `name` attribute of tool spans was replaced with `<REDACTED>`, so a trace did not show which tool a span belonged to. A span's own `name` attribute (the tool name) is now always written. A top-level `name` key inside a tool's arguments or response (for example a user's name) is still redacted (redaction remains one level deep inside JSON values). With `redact_pii = false`, the output is unchanged.
*   **CXAS Tracer — Golden-File Fixture Tests (`ces_tracing/tests`):** Added regression tests that convert a recorded, scrubbed `GetConversation` response into a full expected trace, starting with a conversation in which `BeforeAgent` callbacks call an OpenAPI tool directly with a propagated `traceparent`. Added helper scripts to fetch a conversation (`fetch_conversation.py`, scrubbing enabled by default), build a fixture (`make_fixture.py`), and upload a fixture trace to Cloud Trace for viewing (`upload_fixture_trace.py`). See [`ces_tracing/tests/README.md`](ces_tracing/tests/README.md).
*   **CXAS Tracer — Optional VPC Egress (`modules/ces_tracer`):** Added an optional `vpc_access` input (`connector`, `egress`, `network`, `subnet`, `tags`) on `modules/ces_tracer` and the root `ces_tracer` configuration object so the Cloud Run service can attach to a VPC via **Direct VPC Egress** or a **Serverless VPC Access connector** (defaulting to `egress = "ALL_TRAFFIC"` when configured). This supports organizations where Cloud Run cannot egress directly to the internet — for example, under Cloud Run VPC egress Organization Policies (`constraints/run.allowedVPCEgress`) or inside a VPC Service Controls perimeter.
*   **Cloud Run Optional `ingress` & `metadata_logger` `vpc_access` (`modules/metadata_logger`, `modules/ces_tracer`):**
    *   Added an optional `ingress` input (default `"INGRESS_TRAFFIC_ALL"`, supported values `"INGRESS_TRAFFIC_ALL"`, `"INGRESS_TRAFFIC_INTERNAL_ONLY"`, `"INGRESS_TRAFFIC_INTERNAL_LOAD_BALANCER"`) to both `modules/metadata_logger` and `modules/ces_tracer` (and root `metadata_logger` / `ces_tracer` variables) to support `constraints/run.allowedIngress` Organization Policies and internal-only Eventarc/Pub/Sub delivery.
    *   Added optional `vpc_access` (`connector`, `egress`, `network`, `subnet`, `tags`, default `null`) to `modules/metadata_logger` and the root `metadata_logger` object, matching `modules/ces_tracer`, for `constraints/run.allowedVPCEgress` and VPC Service Controls perimeters.
*   **Metadata Logger — State Bucket Public Access Prevention (`modules/metadata_logger`):** Added `state_bucket.public_access_prevention` (default `"enforced"`, valid values `"enforced"` or `"inherited"`) on the module-managed interaction state tracking GCS bucket (`google_storage_bucket.state_bucket`) to align with `constraints/storage.publicAccessPrevention` Organization Policies.
*   **Metadata Logger — Drop CSAT `feedback`, Emit `has_feedback`, & Generalized PII Key Matching (`metadata_logging`):**
    *   **Unconditional `feedback` Removal & `has_feedback` Boolean:** Free-text CSAT `feedback` is no longer emitted on `call_ended` / `chat_ended` (even when `redact_pii = false`), because unstructured end-user comments can carry PII and have unbounded cardinality. Replaced it with the structured `has_feedback` boolean (from the metadata root) on `call_ended`, `chat_ended`, and `csat_session_completed`.
    *   **Token-Suffix Phone & Person/Email Redaction (`redact_pii = true`):** Phone-key matching now tokenizes keys on `_`, `-`, punctuation, and camelCase and matches suffixes (`phone`, `mobile`, `ani`, `dnis`, `clid`, `phone_number`, `caller_id`, `from_number`, `to_number`, `outbound_number`), catching prefixed custom keys in `participants[].virtual_agent_params` such as `ccaas_ani`, `ccaas_dnis`, `X-PSTN-ANI`, `X-DNIS`, `userPhone`, `telephony-caller-id`, and `outbound_number` without redacting non-phone keys like `phone_type` or `agent_number`. Person-object keys are now matched case-insensitively across snake_case and camelCase (`firstName`, `lastName`, `middleName`, `Email`), standalone `*_email` and person-name keys (`userName`, `full_name`, `customer_name`, `caller_name`) are redacted at any depth, and any nested `feedback` key is redacted as defense-in-depth.

**Rollout & Upgrade Instructions**
*   **CXAS Tracer (Allowlisted Session Variables):** Optional and backwards-compatible (`session_variable_attributes = {}` by default). To expose allowlisted session variables on the Conversation root span, build and push a new `ces-tracer` container image using `ces_tracing/build_and_push.sh`, update `ces_tracer.image_url`, set `ces_tracer.session_variable_attributes` (e.g. `{"x-headers.x-call-correlation-id" = "call.correlation_id"}`), and run `terraform apply`.
*   **CXAS Tracer (GenAI Semantic Conventions):** Build and push a new `ces-tracer` container image using `ces_tracing/build_and_push.sh` and update `ces_tracer.image_url` (plus optional `genai_capture_content` / `genai_span_names` inputs) via `terraform apply`. Note that redundant raw CES span attribute keys (such as `model`, `input token count`, `output token count`, `name`, `args`, `response`) are replaced by their standard OpenTelemetry `gen_ai.*` / `server.*` / `url.full` equivalents; update any saved filters or queries referencing those legacy keys.
*   **CXAS Tracer (OTLP Export):** Enable `telemetry.googleapis.com` in your target project if `enable_apis = false` (already covered by `roles/cloudtrace.agent`), build and push a new `ces-tracer` container image using `ces_tracing/build_and_push.sh`, and update `ces_tracer.image_url` (plus optional `otlp_endpoint` / `otlp_insecure` / `otlp_protocol` / `otlp_service_name` inputs) via `terraform apply` or `gcloud run services update`. Existing traces are unaffected.
*   **CXAS Tracer:** Build and push a new `ces-tracer` container image using `ces_tracing/build_and_push.sh`, update `ces_tracer.image_url` in your Terraform configuration (or run `gcloud run services update`), and redeploy the Cloud Run service. Tool names, descriptive span display names, and error span statuses appear in traces written after the upgrade; existing traces are unchanged.
*   **CXAS Tracer VPC Egress:** Optional and backwards-compatible (`vpc_access = null` by default). Existing deployments are unaffected; to route `ces-tracer` egress through a VPC, set `ces_tracer.vpc_access` and run `terraform apply`. No container image rebuild is required for the VPC egress change alone.
*   **Cloud Run `ingress` & `metadata_logger` `vpc_access`:** Optional and backwards-compatible (`ingress = "INGRESS_TRAFFIC_ALL"` and `vpc_access = null` by default, so existing deployments see no changes). Both update Cloud Run services in-place on `terraform apply` without container image rebuilds or service recreation. Note that setting `ces_tracer.ingress = "INGRESS_TRAFFIC_INTERNAL_ONLY"` blocks external `curl` invocations from outside the project's VPC while keeping same-project Pub/Sub push delivery working.
*   **Metadata Logger State Bucket PAP:** Updates the existing state bucket in-place to `public_access_prevention = "enforced"` on `terraform apply` without recreating the bucket or rebuilding the container image. Set `metadata_logger.state_bucket.public_access_prevention = "inherited"` to keep the previous inherited behavior.
*   **Metadata Logger:** Build and push a new `metadata-logger` container image using `metadata_logging/build_and_push.sh`, update `metadata_logger.image_url` in your Terraform configuration, and run `terraform apply`. `call_ended`, `chat_ended`, `csat_session_completed`, and entries with newly redacted keys get a different `insertId`, because `insertId` is derived from the entry payload.

---

## Release 2026-10.1

**Bug Fixes & Improvements**
*   **CXAS Tracer — Span ID Fixes (`ces_tracing`, PREVIEW):** Fixed duplicate span IDs and broken parent links in traces rebuilt by the CXAS Tracer. Cloud Trace never overwrites a span (writing an existing span ID stores an additional copy), so colliding IDs showed up as duplicated spans, and mismatched IDs left downstream spans without a parent.
    *   **Async Tools:** CXAS records an async tool call twice, a short "scheduled" span (response `{"result": "pending"}`) and a "completed" span for the background run in a later turn, and both carry the same `tool call id` when the LLM starts the tool. The completed span now keeps `SHA-256(tool call id)[:16]`, so downstream calls made by the tool still attach to it, and the scheduled span gets `SHA-256("{tool call id}/scheduled")[:16]`. The completed span is nested under its scheduled span (`Turn → Async Tool (scheduled) → Async Tool (run)`). Callback-started async tools, which only carry a `tool call id` on the completed span, are paired by tool name and start time.
    *   **Repeated Child Tool Calls:** A Python tool or callback calling the same OpenAPI or MCP tool more than once (one lookup per item, retries, regional failover) produced child tool spans with the same ID. Child tool spans without a `tool call id` are now keyed by `{parent span ID}/{tool name}/{n}`, where `n` is 1 for the first call of that tool under the same parent, 2 for the second, and so on, in start-time order.
    *   **Downstream Correlation Without a Function Call ID:** Tools invoked from callbacks have no `function_call_id`, so CXAS cannot derive a deterministic span ID and propagates a random one; downstream spans then pointed at a parent that did not exist in the trace. The tracer now uses the span ID CXAS actually propagated to a child tool: the OpenAPI `traceparent` argument (declared `in: header`), which CXAS records in the tool span's arguments, or, for MCP tools, whose custom headers are not recorded, a `traceparent tool=<tool_name> <traceparent>` line printed by the calling Python tool or callback. A propagated ID is only used if its trace ID matches the conversation's trace ID and it is not already used in the trace; otherwise the derived IDs apply as before.
*   **Metadata Logger — Extended PII Redaction (`metadata_logging`):** With `redact_pii = true` (the default), milestone logs now also redact:
    *   Phone numbers under any phone-like key at any depth, not only `phone_number`: `phone`, `mobile`, `ani`, `dnis`, `caller_id`, `from_number`, and `to_number`. Keys are matched case-insensitively, ignoring `_`, `-`, and camelCase (e.g. `callerId`, `ANI`). This covers the caller and dialed numbers in `participants[].virtual_agent_params`.
    *   `participants[].sip_headers` (and any `sip_headers` object), replaced as a whole, because carriers and SBCs may send caller ID in SIP headers.
    *   `middle_name` in person objects. A dict containing `middle_name` is now also treated as a person object.
    *   `null` values are kept as `null`. With `redact_pii = false`, the output is unchanged.

**Rollout & Upgrade Instructions**
*   **CXAS Tracer:** Build and push a new `ces-tracer` container image using `ces_tracing/build_and_push.sh`, update `ces_tracer.image_url` in your Terraform configuration (or run `gcloud run services update`), and redeploy the Cloud Run service.
*   **Python Tools Propagating `traceparent` to Child Tools:** Update your tracing helper to derive child span IDs as `SHA-256("{wrapper span ID}/{tool name}/{n}")[:16]`, counting calls per child tool within one tool execution starting at 1. OpenAPI child tools keep correlating with the previous derivation, because the tracer uses the `traceparent` argument that was sent; MCP child tools need the new derivation or the `traceparent tool=...` stdout line.
*   **Tools Called From Callbacks:** To correlate their downstream calls, pass a `traceparent` (trace ID `MD5(session_id)`, any span ID) as the OpenAPI `traceparent` header argument, or print `traceparent tool=<tool_name> <traceparent>` for MCP tools.
*   **Existing Traces:** Conversations traced before the upgrade keep their previous span IDs. Do not re-trace them with `"force": true`; Cloud Trace keeps the existing spans, so the conversation would show both the old and the new spans.
*   **Metadata Logger:** Build and push a new `metadata-logger` container image using `metadata_logging/build_and_push.sh`, update `metadata_logger.image_url` in your Terraform configuration, and run `terraform apply`. Log entries that contain newly redacted fields get a different `insertId`, because the `insertId` is derived from the entry payload.

---

## Release 2026-10

> **Product rebranding:** References to **Gemini Enterprise for Customer Experience (GECX)** have been changed to **Gemini for customer experience** (**Gemini for CX**), and references to **Contact Center Insights / CCAI Insights** have been changed to **CX Insights**.

**New Features & Modules**
*   **CXAS Tracer — PREVIEW (`ces_tracing`, `modules/ces_tracer`):** Added a Cloud Run service and Terraform module that rebuild completed **CX Agent Studio (CXAS)** conversations as hierarchical distributed traces in Google Cloud Trace.
    > **PREVIEW:** The CXAS Tracer is a preview feature. Its configuration surface, span structure, attribute names, and trace/span ID derivation may change in backwards-incompatible ways in future releases. Validate it in a non-production environment before relying on it. It is disabled by default (`enable_ces_tracer = false`).
    *   **Audit Log Delivery Pipeline:** A Log Router sink routes Dialogflow `Conversations.CompleteConversation` Data Access audit logs (`v2` and `v2beta1`) to a module-owned Pub/Sub topic and OIDC-authenticated push subscription. The ack deadline is configurable (`ack_deadline_seconds`, default 300s) and is also used as the Cloud Run request timeout. Eventarc audit-log triggers are intentionally not used: their managed subscription has a fixed 10s ack deadline, shorter than trace processing time, which causes endless redeliveries and duplicated spans.
    *   **CXAS App Resolution:** Resolves the target CXAS app dynamically from the Dialogflow ConversationProfile (`automatedAgentConfig.agent`), skipping non-CXAS agents, or from static `app_configs` mappings. Project numbers in agent references are converted to project IDs via Cloud Resource Manager, because Cloud Logging and Cloud Trace require project IDs.
    *   **Trace Reconstruction:** Builds a conversation root span with Dialogflow operation spans (`CreateConversation`, `CreateParticipant`, `BidiStreamingAnalyzeContent`/`AnalyzeContent`, `CompleteConversation`), Dialogflow Telephony `incoming_call` events, and per-turn CXAS spans (LLM, TTS, VAD, tools, callbacks, data store search). Turns are enriched with CXAS response log data (`turn_completed`, supervisor issue detections).
    *   **W3C Trace Context Correlation:** Uses deterministic IDs (Trace ID = `MD5(session_id)`, Span ID = `SHA-256[:16]`, tool spans keyed by `tool call id`) so downstream services called by CXAS Python tools with W3C `traceparent` headers can be correlated with the conversation trace.
    *   **Reliability:** Best-effort idempotency guard that skips writing when the conversation's root span already exists (`skip_if_trace_exists`, bypassable with `"force": true` for direct invocations). Non-retryable `400 InvalidArgument` / `BadRequest` responses from Cloud Trace are acknowledged (`HTTP 200`) to prevent retry loops, while retryable errors still return `HTTP 500`.
    *   **Privacy & Factory Compatibility:** PII redaction of user utterances and sensitive span attributes, enabled by default (`redact_pii = true`). IAM bindings (including `roles/logging.privateLogViewer` for Data Access audit logs) and API enablement are gated by `grant_project_iam_roles` and `enable_apis`.

**Bug Fixes & Improvements**
*   **Metadata Logger — Configurable PII Redaction (`metadata_logging`, `modules/metadata_logger`):** PII redaction of extracted milestone logs can now be controlled via `metadata_logger.redact_pii` (`REDACT_PII` environment variable on the Cloud Run service). It defaults to `true`, preserving the previous always-on behavior. When enabled, `phone_number` is redacted wherever it appears, and `first_name`, `last_name`, `name`, and `email` are redacted in person objects (objects containing `first_name`, `last_name`, or `email`); other `name` fields, such as queue names, are kept. Any `REDACT_PII` value other than `false`, `0`, or `no` keeps redaction enabled.
*   **Documentation — Product Rebranding:** Updated documentation, skill descriptions, and script help text to the new product branding: **Gemini for customer experience** (Gemini for CX) replaces Gemini Enterprise for Customer Experience / GECX, and **CX Insights** replaces Contact Center Insights / CCAI Insights. Technical identifiers are unchanged for backwards compatibility: the `discover-gecx-environments` and `query-gecx-logs` skill names, the `gecx_environments.yaml` configuration file, and Google Cloud API names (e.g. `contactcenterinsights.googleapis.com`).

**Rollout & Upgrade Instructions**
*   **CXAS Tracer (optional, PREVIEW):** Enable Data Read / Data Write audit logs for `dialogflow.googleapis.com` in the Dialogflow project. Build and push the `ces-tracer` image using `ces_tracing/build_and_push.sh`, then set `enable_ces_tracer = true` and `ces_tracer.image_url`, and run `terraform apply`. See [`modules/ces_tracer/README.md`](modules/ces_tracer/README.md).
*   Existing deployments that do not enable the CXAS Tracer are unaffected.
*   **Metadata Logger PII Redaction:** No action required; redaction stays enabled by default. To disable it, build and push a new `metadata-logger` container image using `metadata_logging/build_and_push.sh` (older images ignore `REDACT_PII` and always redact), update `metadata_logger.image_url`, set `metadata_logger.redact_pii = false`, and run `terraform apply`.
*   **Product Rebranding:** No action required. Existing `gecx_environments.yaml` files, skill names, and Terraform inputs continue to work unchanged.

---

## Release 2026-09.1

**Bug Fixes & Improvements**
*   **Metadata Logger Future Timestamp Handling & Retry Storm Prevention (`metadata_logging`):** Prevented infinite Eventarc/Pub/Sub retry loops (`400 Timestamp is over a day in the future`) when ingesting scheduled interactions or clock-skewed metadata exports.
    *   **Scheduled Milestone Timestamps (`call_scheduled`, `chat_scheduled`):** Updated `call_scheduled` and `chat_scheduled` milestone extraction to use `created_at` (when the interaction was scheduled, falling back to `scheduled_at` if absent) as the Cloud Logging entry timestamp, while preserving the target future appointment time in `details.scheduled_for`.
    *   **Future Timestamp Clamping:** Added defensive validation in `parse_timestamp` to clamp timestamps more than 23 hours in the future to the current UTC ingestion time (with a warning log) to satisfy Cloud Logging API limits.
    *   **Non-Retryable `400 Bad Request` Acknowledgment:** Narrowed Cloud Logging batch write error handling to acknowledge (`HTTP 200`) non-retryable `400 InvalidArgument` / `BadRequest` rejections so malformed payloads do not block the subscription queue, while continuing to return `HTTP 500` for retryable errors (`429 TooManyRequests`, `5xx`).

**Rollout & Upgrade Instructions**
*   Build and push a new `metadata-logger` container image using `metadata_logging/build_and_push.sh`, update `metadata_logger.image_url` in your Terraform configuration (or run `gcloud run services update`), and redeploy the Cloud Run service.

---

## Release 2026-09

**New Features & Modules**
*   **GECX Observability Skills:** Added skills and automation tools for interacting with GECX environments.
    *   **Environment Discovery Skill (`skills/discover-gecx-environments`):** Automatically discovers CCaaS contact centers, Dialogflow CX agents, Dialogflow Conversation Profiles, CX Agent Studio apps, Contact Center Insights (multi-location settings, conversation TTL, and summarization generators), and central log destinations across GCP projects via REST APIs, generating structured environment configurations (`gecx_environments.yaml`).
    *   **Log Query Skill (`skills/query-gecx-logs`):** Curated query templates and diagnostic workflows for analyzing CCaaS session lifecycles, Dialogflow Telephony (Phone Gateway and SIP Telephony Integration `incoming_call`) ingestion logs, virtual agent interactions, Contact Center Insights ingestion/update logs, cross-product correlation (CCaaS, Dialogflow Telephony, Dialogflow CX/CES, and Insights), and error logs across Cloud Logging and BigQuery Log Analytics.
    *   **Environment Configuration Template:** Added `gecx_environments.yaml.sample` template for multi-environment deployments.

*   **CCaaS Platform Dashboard Module (`modules/platform_dashboard`):** Added a dedicated module and dashboard for monitoring CCaaS platform-level events.
    *   **CCaaS Version Updates Metric (`ccaas_version_updates`):** Added a log-based metric extracting target version and instance domain prefix from platform upgrade completion events.
    *   **Platform Updates Widgets:** Features a daily update count scorecard, a stacked bar chart of platform updates over time broken down by target version and instance domain prefix, and a Log Analytics (SQL) table widget for querying upgrade event details.

*   **CCaaS Telemetry Milestone Logger Updates (`metadata_logging`):**
    *   **Virtual Agent Escalation Deflection Milestone (`virtual_agent_escalation_deflected`):** Added milestone extraction for virtual agent escalation deflections across calls and chats. Emits deflection details (e.g. deflection mechanism, target menu path, escalation reason) alongside virtual agent attributes and suppresses duplicate milestone emissions on subsequent metadata updates.
    *   **Chat Duration Extraction on `chat_ended`:** Fixed `chat_ended` milestone extraction to populate `details.chat_duration` from root chat metadata instead of `details.call_duration`, and updated the `chat_ended` log schema and documentation accordingly.
    *   **Agent Handle Indicators on `call_ended` and `chat_ended`:** Added `details.has_virtual_agent_handle` and `details.has_human_agent_handle` boolean flags to `call_ended` and `chat_ended` milestone events based on the presence of virtual agent and human agent handle durations.

*   **Metadata Log-Based Dashboards & Metrics (`modules/metadata_calls_dashboard`, `modules/metadata_chats_dashboard`):** Added Cloud Monitoring dashboards and log-based metrics extracted directly from CCaaS metadata milestone logs.
    *   **Calls Monitoring (Metadata Logs):** Visualizes call volume over time (established, successful, transferred, abandoned, failed), queue wait durations (p50 and p95), current established call rate gauge, and virtual agent session completion breakdown (by finish reason and virtual agent).
    *   **Chats Monitoring (Metadata Logs):** Visualizes chat session volume over time (successful, escalated, abandoned, failed), transfer wait durations, current escalated chat rate gauge, and virtual agent session completion breakdown (by finish reason and virtual agent).
    *   **Abandonment & Failure Metrics Refinements:** Refined `ccaas_metadata_calls_abandoned` and `ccaas_metadata_chats_abandoned` metrics to capture abandonments via failure reasons (`eu_abandoned`, `eu_in_menu_abandoned`) and chat customer timeouts (`no_response`). Scoped failed call/chat dashboard widgets to exclude abandonments while retaining genuine end-user errors (such as `eu_no_answer`, `eu_busy`, `eu_wrong_number`).
    *   **Virtual Agent Escalation Deflection Metrics & Dashboard Widgets:** Added `ccaas_metadata_calls_va_deflected` and `ccaas_metadata_chats_va_deflected` log-based metrics tracking `virtual_agent_escalation_deflected` events with labels for deflection mechanism, target menu path, virtual agent name, escalation reason, and channel type, alongside dashboard widgets visualizing deflection volume over time and breakdown by deflection mechanism.
    *   **Agent Handle Metrics & Dashboard Scorecards:** Added `ccaas_metadata_calls_va_handled`, `ccaas_metadata_calls_human_handled`, `ccaas_metadata_chats_va_handled`, and `ccaas_metadata_chats_human_handled` log-based metrics labeled by channel type (`call_type` / `chat_type`) and final interaction `status`, along with corresponding total volume scorecards on the Calls and Chats Metadata dashboards.
    *   **Configurable Ingestion:** Enabled conditionally via `var.enable_metadata_dashboards` with customizable log bucket, custom log name, and rate gauge upper bounds.

---

## Release 2026-05.1

**Bug Fixes & Improvements**
*   **Metadata Logger Duplicate Suppression:** Prevented duplicate milestone log generation caused by asynchronous CCaaS post-interaction metadata re-exports (e.g. wrap-up completion and CSAT survey submissions).
    *   **GCS State Tracking:** Added state marker tracking (`<bucket>/<object>.marker`) in a dedicated GCS bucket to definitively identify initial exports versus subsequent updates.
    *   **Heuristic Fallback:** Added automatic timestamp differential detection (`updated_at` vs `ends_at`) as a zero-dependency fallback when the state bucket is not configured.
    *   **Milestone Categorization:** Filtered out live-interaction milestones (`INITIAL_ONLY_MILESTONES`) on subsequent updates, preventing double-counting in downstream dashboards and metrics.
    *   **Stable `insertId`:** Excluded transient transport metadata (`gcs_source`) from the `insertId` hash computation to ensure robust log deduplication by Cloud Logging.
    *   **Terraform Module Support:** Added `state_bucket` input variable to `modules/metadata_logger` with automated bucket creation, lifecycle retention rules, and IAM permissions.

**Rollout & Upgrade Instructions**
*   Deploying this fix requires a two-step rollout:
    1. **Phase 1 (Bucket & Build):** Configure `state_bucket` in your Terraform inputs and run `terraform apply` to provision the state tracking bucket and IAM bindings. Next, build and push the new container image to Artifact Registry using `metadata_logging/build_and_push.sh`.
    2. **Phase 2 (Service Update):** Update `metadata_logger.image_url` to the new container image tag built in Phase 1, then run `terraform apply` again to deploy the Cloud Run service revision with the new image and state tracking enabled.

---

## Release 2026-05

**✨ New Features & Modules**
*   **CCaaS Telemetry Milestone Logger:** Added an automated GCS ingestion pipeline (Terraform module, Eventarc trigger, and Cloud Run service) to transform raw session metadata uploads into structured telemetry milestones. This brings call/chat interaction metrics that were previously locked in metadata files directly into Google Cloud Observability (Cloud Logging and Monitoring).
    *   **Consistently Matched Schemas:** The generated logs conform to a strict, well-defined schema (published under `metadata_logging/schema` and `docs`) where fields are consistently mapped to the same path, simplifying log-based metrics extraction.
    *   **Regression Testing & Paths Routing:** Includes a zero-dependency local regression test suite (`test_milestones.py`) using PII-redacted fixtures, and supports dynamic path-to-resource routing (`path_configs`) to handle multi-tenant setups.
    *   **Dashboards & Metrics:** Standardized log-based metrics and dashboards built on top of these milestone logs will be delivered in an upcoming release based on customer feedback.

**🙏 A shoutout to**
*   Our partners who generously provided sample CCaaS session metadata payloads to help us validate, generalize, and refine the milestone schemas!

---

## Release 2026-04

**✨ New Features & Modules**
*   **CCaaS Log Analytics Dashboard (`modules/analytics_dashboard`):** Added a new dashboard with 6 tables using Log Analytics (SQL) to trace interactions across CCaaS and Dialogflow.
    *   Widget 1: Interaction Aggregate Events Timeline.
    *   Widget 2: Interaction Mapping Table.
    *   Widget 3-6: Raw logs for CCaaS Activity, Events, DF Audit, and Runtime.
    *   Fully supports UI time-range selector by removing hardcoded time filters.

**🛠 Directory Restructuring**
*   Renamed `call_analysis` directory to `interaction_tracing` to be channel-neutral (supporting both calls and chats).
*   Created BigQuery versions of the SQL scripts in `interaction_tracing/bq/`.

**🐛 Bug Fixes & Improvements**
*   Fixed prefix bug in SQL scripts (`ccaip_events.sql`, etc.) where `call_` or `chat_` prefixes were duplicated.
*   Refactored `main.tf` in `analytics_dashboard` to use `jsonencode` and Heredoc for SQL queries to fix escaping issues and permanent diffs.

**📈 Metric Enhancements (`modules/calls_dashboard/metrics.tf`)**
*   **Virtual Join Errors v2:** Added `ccaas_call_virtual_join_errors_v2` and `ccaas_chat_virtual_join_errors_v2` metrics to extract `virtual_agent_id` from logs.

**🖥 Dashboard Updates (`modules/errors_dashboard/main.tf`)**
*   **Virtual Join Errors by Agent ID:** Added two new widgets (13 and 14) to display call and chat virtual join errors grouped by `virtual_agent_id`.
*   **Documentation:** Updated the dashboard documentation to include the new charts.

**🙏 A shoutout to**
*   **Bruno and Pranjal:** Thank you for all your support in bringing this toolkit to life!

## Release 2026-03

**✨ New Features & Modules**
*   **CCaaS Errors Dashboard (`modules/errors_dashboard`):** Added a comprehensive, fully managed dashboard dedicated to tracking failures across the platform. It features 13 structured widgets including:
    *   Topline scorecards for Calls Failed, Chats Failed, and Virtual Agent Errors.
    *   Join Error Breakdowns for both Calls and Chats (Total vs. Human vs. Virtual Agent).
    *   Rolling 5m and 60m Failure Ratios for Calls, Chats, and Virtual Agent (Streaming) errors using advanced MQL queries.
    *   A breakdown of Virtual Agent errors grouped by gRPC error type.
    *   A "1d Platform Trend" Prometheus chart tracking global failure ratio drift.
    *   A built-in Markdown widget explaining the entire dashboard layout.

**📈 Metric Enhancements (`modules/calls_dashboard/metrics.tf`)**
*   **`ccaas_streaming_errors_v2`:** Created a new, enriched streaming error metric that extracts `resource_id`, `location`, and `error_type` labels directly from the logs.
*   **`ccaas_va_errors` (Fixed):** Replaced the empty `ccaas_voice_platform_errors` metric with the correct filter (`"error in voice platform"`) and matching label extractors.
*   **Channel-Specific Join Errors:** Added 6 new granular metrics to replace generic join errors. These correctly filter on the `channel` payload field and are mapped to the logging bucket:
    *   `ccaas_call_participant_join_errors` & `ccaas_chat_participant_join_errors`
    *   `ccaas_call_human_join_errors` & `ccaas_chat_human_join_errors`
    *   `ccaas_call_virtual_join_errors` & `ccaas_chat_virtual_join_errors`

**🛠 Dashboard Updates (`modules/calls_dashboard/main.tf`)**
*   **Calls Monitoring:** Migrated the line charts on the primary Calls Dashboard to use the new, labeled `ccaas_streaming_errors_v2` metric.
