# CXAS Tracer Terraform Module

This module deploys the **CXAS Tracer** (`ces-tracer`) — a lightweight, secure Cloud Run service (written in Python) and a Log Router sink → Pub/Sub push delivery pipeline inside a Dialogflow / **CX Agent Studio (CXAS)** project. Whenever a conversation finishes and emits a `google.cloud.dialogflow.v2beta1.Conversations.CompleteConversation` audit log, the service automatically resolves the associated CXAS App, retrieves the conversation turns and spans via the Customer Engagement Suite (CES) v1 REST API (`ces.googleapis.com`), correlates Dialogflow audit logs, `incoming_call` logs, and `ces.googleapis.com%2Fresponses` logs, and exports the reconstructed hierarchical trace over **OTLP/HTTP** (defaulting to Google Cloud Telemetry API `https://telemetry.googleapis.com/v1/traces`, or any custom in-VPC OpenTelemetry Collector).

---

## Architecture Design

1. **Log Router Sink → Pub/Sub Push Delivery:** A Log Router sink routes Dialogflow Data Access audit log entries matching `protoPayload.serviceName = "dialogflow.googleapis.com"` and `protoPayload.methodName:"Conversations.CompleteConversation"` (both `v2` and `v2beta1`) to a module-owned Pub/Sub topic. A module-owned push subscription (OIDC-authenticated) delivers each entry to Cloud Run with a configurable ack deadline (`ack_deadline_seconds`, default 300s), which is also used as the Cloud Run request timeout.
   > **Why not Eventarc?** Eventarc audit-log triggers deliver through an Eventarc-managed Pub/Sub subscription with a fixed 10s ack deadline that isn't configurable from Terraform. Building a trace takes longer than 10s (several Logging/CES API calls), so Pub/Sub treats every response, even HTTP 200, as a nack and redelivers the event repeatedly for up to 24 hours, duplicating spans.
   > **Idempotency:** Pub/Sub delivery is at-least-once. With `skip_if_trace_exists = true` (default), the service checks Cloud Trace for the conversation's root span before writing and skips if it's already there. Cloud Trace writes take a few seconds to become readable, so the guard is best-effort: near-simultaneous duplicates can still be written. Direct invocations can pass `"force": true` to re-trace.
2. **Dynamic CXAS App Resolution:** By default, the service inspects `protoPayload.response.conversationProfile` from the `CompleteConversation` audit event, queries the Dialogflow `ConversationProfile` API (`automatedAgentConfig.agent`), and dynamically resolves the CXAS project, location, and app ID (`projects/{project}/locations/{location}/apps/{app}`). If the profile points to a non-CXAS agent (such as a standard Dialogflow CX agent), the service safely skips it. You can also provide static overrides or fallback mappings via `app_configs`.
3. **W3C `traceparent` Correlation:** Uses `MD5(session_id)` for the 128-bit Trace ID and deterministic span IDs for CXAS spans (`SHA256(tool_call_id)[:16]` for tool spans, `SHA256("{parent_span_id}/{tool_name}/{n}")[:16]` for the n-th call of a child tool), and adopts the span ID propagated in a child tool's `traceparent` when available, so that downstream Cloud Run services invoked by CXAS Python tools or callbacks with W3C `traceparent` headers appear as child spans under the corresponding CXAS span in Cloud Trace. See [W3C `traceparent` Correlation](../../ces_tracing/README.md#w3c-traceparent-correlation-with-downstream-cxas-tools) for the full derivation.

---

## Prerequisites

1. **Container Image:** Before deploying the Terraform resources, build and push the Cloud Run container image to Artifact Registry. See the [CXAS Tracing Service README](../../ces_tracing/README.md) for instructions.
2. **Dialogflow Data Access Audit Logs:** The `CompleteConversation` delivery pipeline and the Dialogflow operation spans require **Data Read / Data Write** Cloud Audit Logs to be enabled for `dialogflow.googleapis.com` in the target project (`IAM & Admin > Audit Logs > Dialogflow API`). Review the cost and privacy considerations below before enabling them.

---

## Cost & Privacy Considerations

> **Warning:** Review these with the data owner before enabling the CXAS Tracer, even in non-production projects.

* **Audit log volume and cost:** Data Read / Data Write audit logs apply to **all** Dialogflow API calls in the project, not only those of traced conversations. Streaming methods such as `BidiStreamingAnalyzeContent` and `AnalyzeContent` can produce a large number of entries per conversation, which increases Cloud Logging ingestion and storage cost. Consider adding [exclusion filters](https://cloud.google.com/logging/docs/routing/overview#exclusions) on the `_Default` sink for entries the tracer does not need, and estimate the impact on a representative traffic sample first.
* **Conversation content in logs:** Dialogflow Data Access audit logs can contain request/response payloads, including end-user utterances and agent responses. They are retained according to the destination log bucket's retention policy (30 days for `_Default` by default) and are readable by anyone with `roles/logging.privateLogViewer` on the project.
* **Cloud Logging read quota (`60 reads/min` default):** By default (`include_cloud_logs = true`), `ces-tracer` batches Dialogflow audit, `incoming_call`, and `ces.googleapis.com/responses` lookups into 1 `logging.googleapis.com/v2/entries:list` request per traced CXAS conversation (2 when Dialogflow and CXAS are in different projects) and skips non-CXAS/duplicate calls with 0 reads. If Cloud Logging returns transient HTTP `429` or `5xx` errors, `ces-tracer` defers the event to Pub/Sub's native exponential backoff (`10s–600s`, 24h retention — well within Cloud Trace's 14-day past-timestamp limit) by returning HTTP `429`/`503` before writing spans, while permanent `4xx` errors (such as missing IAM permissions) fail open and still emit the core trace. For sustained high-volume CXAS deployments exceeding the default `ReadRequestsPerMinutePerProject` quota (60/min), or environments that prefer not to grant `roles/logging.privateLogViewer`, set `include_cloud_logs = false` to reconstruct the full CXAS turn/LLM/tool/callback trace purely from the `CompleteConversation` trigger and CES `GetConversation` API with **0** Cloud Logging read requests (omitting Dialogflow RPC wrapper spans, Telephony `incoming_call` spans, and `turn_completed`/`supervisor.detections` attributes).
* **Conversation content in Cloud Trace:** By default (`redact_pii = true`), user utterances are omitted from turn span display names, GenAI content attributes (`gen_ai.input.messages`, `gen_ai.output.messages`, `gen_ai.tool.call.arguments`, `gen_ai.tool.call.result`) are suppressed regardless of `genai_capture_content`, query parameters are stripped from `url.full`, and remaining span attributes with known sensitive keys (e.g. `user_input`, `input`, `output`, `text`, `transcript`, `utterance`, `phone_number`, `email`, `request_body`, `response_body`) and supervisor detection details are replaced with `<REDACTED>`. Redaction is best-effort and key-based for non-GenAI attributes. Note that CXAS session variables explicitly allowlisted via `session_variable_attributes` are **not** redacted when `redact_pii = true`, because they are opt-in operational fields (such as telephony call correlation IDs); only allowlist variables safe to expose to trace readers. Setting `redact_pii = false` writes utterances, full attribute values, and (unless `genai_capture_content = "NO_CONTENT"`) structured `gen_ai.input.messages`, `gen_ai.output.messages`, `gen_ai.tool.call.arguments`, and `gen_ai.tool.call.result` to the trace backend, visible to anyone with trace read access (e.g. `roles/cloudtrace.user`); only do this if all of them may see conversation content. Cloud Trace retains spans for 30 days.

---

## Quick Start Guide

### 1. Configure Terraform Inputs
Add the following configuration in your root `terraform.tfvars` or `project.auto.tfvars`:

```hcl
enable_ces_tracer = true

ces_tracer = {
  project_id = "my-ces-project"
  region     = "europe-west1"
  image_url  = "europe-west1-docker.pkg.dev/my-ces-project/my-repo/ces-tracer:latest"
}
```

Or with optional static `app_configs` overrides:

```hcl
enable_ces_tracer = true

ces_tracer = {
  project_id = "my-ces-project"
  region     = "europe-west1"
  image_url  = "europe-west1-docker.pkg.dev/my-ces-project/my-repo/ces-tracer:latest"

  app_configs = [
    {
      conversation_profile = "*"
      ces_location         = "eu"
      ces_app_id           = "weather-eu"
    }
  ]
}
```

### 2. Apply the Terraform Configuration
```bash
terraform init
terraform apply
```

---

## Inputs

| Name | Type | Description | Default | Required |
| :--- | :--- | :--- | :--- | :--- |
| **project_id** | `string` | The Google Cloud project ID hosting Dialogflow/CXAS, the Log Router sink, Pub/Sub, and the Cloud Run service. | n/a | **yes** |
| **region** | `string` | The region to deploy the Cloud Run service. | `"us-central1"` | no |
| **image_url** | `string` | The container image path in Artifact Registry. | n/a | **yes** |
| **trace_project_id** | `string` | Optional target Google Cloud project ID where Cloud Trace spans are written. Defaults to the resolved CXAS project ID or `project_id`. | `null` | no |
| **app_configs** | `list(object)` | Optional static mappings from Dialogflow ConversationProfile to target CXAS App configurations (`conversation_profile`, `ces_project_id`, `ces_location`, `ces_app_id`, `trace_project_id`). | `[]` | no |
| **ack_deadline_seconds** | `number` | Ack deadline of the Pub/Sub push subscription (10–600), also used as the Cloud Run request timeout. Must exceed end-to-end trace processing time. | `300` | no |
| **skip_if_trace_exists** | `bool` | Skip writing spans if the conversation's root span already exists in Cloud Trace (best-effort idempotency). | `true` | no |
| **redact_pii** | `bool` | Whether to redact user utterances in turn span display names and sensitive PII fields in span attributes (best-effort, key-based). | `true` | no |
| **initial_delay_seconds** | `number` | Number of seconds to wait before querying Cloud Logging so final conversation log entries are indexed. | `2` | no |
| **include_cloud_logs** | `bool` | Whether to query Cloud Logging for Dialogflow audit, `incoming_call`, and CES response logs. Set to `false` on high-volume deployments for 0 Cloud Logging reads and to omit `roles/logging.viewer` and `roles/logging.privateLogViewer` IAM bindings. | `true` | no |
| **grant_project_iam_roles** | `bool` | Whether to let the module automatically create project-level IAM role bindings. | `true` | no |
| **enable_apis** | `bool` | Whether to let the module automatically enable necessary Google Cloud service APIs. | `true` | no |
| **service_name** | `string` | The name of the Cloud Run service and prefix for related resources (max 20 chars). | `"ces-tracer"` | no |
| **ingress** | `string` | Cloud Run ingress traffic setting (`INGRESS_TRAFFIC_ALL`, `INGRESS_TRAFFIC_INTERNAL_ONLY`, or `INGRESS_TRAFFIC_INTERNAL_LOAD_BALANCER`). | `"INGRESS_TRAFFIC_ALL"` | no |
| **vpc_access** | `object` | Optional Direct VPC Egress or Serverless VPC Access connector configuration for the Cloud Run service (`connector`, `egress`, `network`, `subnet`, `tags`). | `null` | no |
| **otlp_endpoint** | `string` | Optional custom OTLP/HTTP endpoint URL for trace export (base URL or full `/v1/traces` URL). Defaults to `https://telemetry.googleapis.com/v1/traces` using Google ADC. Custom endpoints are called without authentication headers. | `null` | no |
| **otlp_protocol** | `string` | OTLP/HTTP serialization protocol (`http/protobuf` or `http/json`). | `"http/protobuf"` | no |
| **otlp_insecure** | `bool` | Disable TLS certificate verification when exporting to a custom HTTPS OTLP endpoint (e.g., an internal VPC collector with a self-signed cert). Ignored for Google Cloud Telemetry API endpoints. | `false` | no |
| **otlp_service_name** | `string` | Optional OpenTelemetry `service.name` resource attribute (`OTEL_SERVICE_NAME`). Defaults to `service_name`. | `null` | no |
| **genai_capture_content** | `string` | Optional OpenTelemetry GenAI content capture mode (`OTEL_INSTRUMENTATION_GENAI_CAPTURE_CONTENT`: `NO_CONTENT`, `SPAN_ONLY`, `EVENT_ONLY`, `SPAN_AND_EVENT`) controlling `gen_ai.input.messages`, `gen_ai.output.messages`, `gen_ai.tool.call.arguments`, and `gen_ai.tool.call.result`. Defaults to `SPAN_ONLY` when `redact_pii = false` and is always suppressed when `redact_pii = true`. | `null` | no |
| **genai_span_names** | `bool` | When `true` (`OTEL_GENAI_SPAN_NAMES=true`), uses strict OpenTelemetry GenAI span names (`invoke_agent <agent>`, `realtime_inference <model>`, `execute_tool <tool>`, `tools/call <tool>`, `user_speech`) instead of human-readable CXAS names. | `false` | no |
| **session_variable_attributes** | `map(string)` | Optional allowlist mapping CXAS session variable names or dot-paths (e.g. `x-headers.x-call-correlation-id`, `route`) to custom attribute names recorded on the Conversation root span. Explicitly allowlisted variables are emitted even when `redact_pii = true`; missing or empty values are omitted. Lookup inside `x-headers` is case-insensitive. | `{}` | no |

## Outputs

| Name | Description |
| :--- | :--- |
| **cloud_run_url** | The HTTP endpoint URL of the deployed CXAS Tracer Cloud Run service. |
| **runtime_service_account_email** | The email of the Cloud Run runtime service account. |
| **trigger_service_account_email** | The email of the Pub/Sub push invoker service account. |
| **pubsub_topic** | The Pub/Sub topic receiving Dialogflow CompleteConversation audit log entries. |
| **pubsub_subscription** | The Pub/Sub push subscription delivering events to the CXAS Tracer service. |
| **log_sink_writer_identity** | The writer identity of the Log Router sink. |

---

## Ingress & VPC Egress (Organization Policies & VPC Service Controls)

* **Internal-Only Ingress (`ingress`):** By default, Cloud Run accepts traffic from all sources (`"INGRESS_TRAFFIC_ALL"`, still protected by IAM `roles/run.invoker`). To comply with `constraints/run.allowedIngress` Organization Policies or block public internet reachability, set `ingress = "INGRESS_TRAFFIC_INTERNAL_ONLY"`. The same-project Pub/Sub push subscription created by this module is permitted under internal-only ingress; note that manual on-demand `curl` invocations from outside the project's VPC will be blocked unless `ingress = "INGRESS_TRAFFIC_ALL"` or invoked from within the VPC.
* **VPC Egress (`vpc_access`):** When an organization does not allow Cloud Run services to egress directly to the internet — for example, when an Organization Policy restricts Cloud Run VPC egress (such as `constraints/run.allowedVPCEgress`) or when the project is protected by a **VPC Service Controls** perimeter requiring outbound Google API calls (`logging.googleapis.com`, `cloudtrace.googleapis.com`, `ces.googleapis.com`, `dialogflow.googleapis.com`) to traverse a VPC with Private Google Access — configure `vpc_access` to attach the `ces-tracer` service to a VPC via **Direct VPC Egress** (using `network`/`subnet`) or a **Serverless VPC Access connector** (using `connector`).

### Direct VPC Egress Example

```hcl
enable_ces_tracer = true

ces_tracer = {
  project_id = "my-ces-project"
  region     = "europe-west1"
  image_url  = "europe-west1-docker.pkg.dev/my-ces-project/my-repo/ces-tracer:latest"

  vpc_access = {
    network = "projects/my-network-project/global/networks/my-vpc"
    subnet  = "projects/my-network-project/regions/europe-west1/subnetworks/my-subnet"
    egress  = "ALL_TRAFFIC"
    # connector = null (default)
    # tags      = null (default)
  }
}
```

### Custom In-VPC OTLP Collector Example (e.g. Forwarding to Dynatrace)

```hcl
enable_ces_tracer = true

ces_tracer = {
  project_id = "my-ces-project"
  region     = "europe-west1"
  image_url  = "europe-west1-docker.pkg.dev/my-ces-project/my-repo/ces-tracer:latest"

  otlp_endpoint = "https://otel-collector.internal:4318" # appends /v1/traces automatically
  otlp_protocol = "http/protobuf"
  otlp_insecure = true # only if collector uses an internal self-signed TLS cert

  vpc_access = {
    network = "projects/my-network-project/global/networks/my-vpc"
    subnet  = "projects/my-network-project/regions/europe-west1/subnetworks/my-subnet"
    egress  = "ALL_TRAFFIC"
  }
}
```

> **Note on custom OTLP endpoints:** When `otlp_endpoint` targets a non-Google host, `ces-tracer` does **not** attach Google ADC Bearer tokens, automatically skips the Cloud Trace v1 `skip_if_trace_exists` check, and sends unauthenticated OTLP/HTTP requests directly to your collector.

### Exposing Allowlisted Session Variables as Root Span Attributes

To make specific CXAS session variables (such as telephony SIP correlation headers or routing flags) queryable on the Conversation root span while keeping `redact_pii = true` for conversation content, configure `session_variable_attributes`:

```hcl
enable_ces_tracer = true

ces_tracer = {
  project_id = "my-ces-project"
  region     = "europe-west1"
  image_url  = "europe-west1-docker.pkg.dev/my-ces-project/my-repo/ces-tracer:latest"

  session_variable_attributes = {
    "x-headers.x-call-correlation-id" = "call.correlation_id"
    "route"                           = "ces.session.route"
  }
}
```

The tracer merges `defaultVariables` and `updatedVariables` across all conversation turns in chronological order, looks up only the allowlisted keys/dot-paths (case-insensitively inside `x-headers`), omits missing or empty values, and attaches the mapped attributes to the Conversation root span.

---

## Project-Level IAM Roles Management (Project Factory Compatibility)

If you set `grant_project_iam_roles = false`, the module will skip provisioning IAM role bindings. You must externally grant:

1. **Cloud Run Runtime Service Account (`${service_name}-run-sa@<PROJECT_ID>.iam.gserviceaccount.com`):**
   * `roles/logging.viewer` on the Dialogflow/CXAS project(s) *(only required when `include_cloud_logs = true`)*
   * `roles/logging.privateLogViewer` on the Dialogflow/CXAS project(s) *(only required when `include_cloud_logs = true` to read Data Access audit logs)*
   * `roles/dialogflow.reader` on the Dialogflow project
   * `roles/ces.viewer` on the CXAS project(s)
   * `roles/cloudtrace.agent` on the target Trace project(s)
   * `roles/cloudtrace.user` on the target Trace project(s) (idempotency guard reads existing traces)
2. **Pub/Sub Push Invoker Service Account (`${service_name}-trigger-sa@<PROJECT_ID>.iam.gserviceaccount.com`):**
   * `roles/run.invoker` on the Cloud Run service
3. **Log Router Sink Writer Identity (output `log_sink_writer_identity`):**
   * `roles/pubsub.publisher` on the module's Pub/Sub topic

---

## Service API Enablement (Project Factory Compatibility)

If you set `enable_apis = false`, ensure the following APIs are enabled beforehand in `project_id`:

* `run.googleapis.com`
* `cloudresourcemanager.googleapis.com`
* `logging.googleapis.com`
* `cloudtrace.googleapis.com`
* `telemetry.googleapis.com` (required when exporting to the default Google Cloud Telemetry API OTLP endpoint)
* `ces.googleapis.com`
* `dialogflow.googleapis.com`
* `pubsub.googleapis.com`
