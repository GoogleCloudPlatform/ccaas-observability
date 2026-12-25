# Gemini for customer experience: Monitoring Dashboards & Observability Toolkit

This repository provides an observability toolkit for **Gemini for CX** (formerly Gemini Enterprise for Customer Experience, or GECX), including Cloud Monitoring dashboards and logs-based metrics for Google CCaaS (calls, chats, errors, platform updates, and metadata milestones) and Dialogflow (Flow, Playbooks & Sentiment), an automated CCaaS Metadata Logging service, interaction tracing utilities, and agent skills for environment discovery and log analysis.

The dashboards, logs-based metrics, and metadata logging infrastructure are managed via
[Terraform](https://registry.terraform.io/providers/hashicorp/google/latest).

**Note:** These modules will create new logs-based metrics in the specified
project.

## Prerequisites

*   [Terraform](https://learn.hashicorp.com/tutorials/terraform/install-cli)
    installed.
*   [Google Cloud SDK](https://cloud.google.com/sdk/docs/install) installed.
*   Authenticated to GCP with an account having necessary permissions. Run
    `gcloud auth application-default login`.

## Modules

*   `analytics_dashboard`: Creates a dashboard with Log Analytics (SQL) queries to trace
    interactions across CCaaS and Dialogflow.
*   `calls_dashboard`: Creates logs-based metrics and a dashboard to monitor
    metrics related to CCaaS voice calls.
*   `chats_dashboard`: Creates logs-based metrics and a dashboard to monitor
    metrics related to CCaaS chat sessions.
*   `df_dashboard`: Creates logs-based metrics and a dashboard to monitor
    Dialogflow-specific metrics, including Flow execution, Playbook usage, and
    Sentiment Analysis.
*   `errors_dashboard`: Creates logs-based metrics and a dashboard to track call, chat,
    participant join, and virtual agent streaming errors and failure ratios across the platform.
*   `platform_dashboard`: Creates a logs-based metric (`ccaas_version_updates`) and a dashboard
    to monitor CCaaS platform version upgrades over time.
*   `metadata_logger`: Sets up the Cloud Run service, Eventarc or Pub/Sub trigger, GCS state tracking bucket, GCS permissions, and project IAM roles to ingest and parse session metadata uploads into structured milestone logs. *(Optional, conditionally enabled via `enable_metadata_logger`)*
*   `metadata_calls_dashboard`: Creates logs-based metrics and a dashboard (`Calls Monitoring (Metadata Logs)`) built on structured milestone logs emitted by `metadata_logger`, covering call volumes, VA/human agent handled scorecards, queue wait durations, virtual agent session completions, and escalation deflections. *(Optional, conditionally enabled via `enable_metadata_dashboards`)*
*   `metadata_chats_dashboard`: Creates logs-based metrics and a dashboard (`Chats Monitoring (Metadata Logs)`) built on structured milestone logs emitted by `metadata_logger`, covering chat volumes, VA/human agent handled scorecards, transfer wait durations, virtual agent session completions, and escalation deflections. *(Optional, conditionally enabled via `enable_metadata_dashboards`)*
*   `ces_tracer`: Deploys the **CXAS Tracer** Cloud Run service fed by a Log Router sink and Pub/Sub push subscription on Dialogflow `CompleteConversation` audit logs that resolves the associated **CX Agent Studio (CXAS)** app, fetches completed conversation turns/spans and correlated Dialogflow/CXAS logs, and exports hierarchical OpenTelemetry GenAI traces over OTLP/HTTP (to Google Cloud Telemetry API by default, or to a custom in-VPC OTLP collector). *(Optional, conditionally enabled via `enable_ces_tracer`)*

## Creating the Dashboards and Metrics

1.  **Initialize Terraform:** `terraform init`

2.  **Prepare Variables:** The modules support the following variables:

    *   `project_id`: (string) The project ID where the logs exist and to host
        the dashboards and metrics.
    *   `established_call_rate_upper_bound`: (number, optional) The upper bound for the
        "Current Established Call Rate" gauge in the Calls dashboard. Defaults to `110`.
    *   `escalated_chat_rate_upper_bound`: (number, optional) The upper bound for the
        "Current Escalated Chat Rate" gauge in the Chats dashboard. Defaults to `110`.
    *   `enable_metadata_logger`: (boolean, optional) Whether to deploy the metadata logger. Defaults to `false`.
    *   `metadata_logger`: (object, optional) The configuration object for deploying the
        metadata milestone logger (used when `enable_metadata_logger = true`):
        *   `storage_project_id`: (string) The GCP project ID hosting the central prober GCS buckets, Eventarc/Pub/Sub trigger resources, and Cloud Run service.
        *   `region`: (string, optional) Location for the Cloud Run deployment (defaults to `"us-central1"`).
        *   `image_url`: (string) The Artifact Registry URI of the compiled container image (e.g. `"europe-docker.pkg.dev/.../metadata-logger:latest"`).
        *   `custom_log_name`: (string, optional) Override log name for extracted milestones in Cloud Logging (defaults to `"contactcenteraiplatform.googleapis.com%2Fmetadata"`).
        *   `redact_pii`: (boolean, optional) Whether to redact PII in extracted milestone logs: phone numbers under any phone-like key or suffix at any depth (`phone_number`, `phone`, `mobile`, `ani`, `dnis`, `clid`, `caller_id`, `from_number`, `to_number`, `outbound_number`, and prefixed variants such as `ccaas_ani`, `X-PSTN-ANI`, `X-DNIS`, `userPhone`, `telephony-caller-id`), standalone email/person-name keys (`*_email`, `userName`, `full_name`, `customer_name`, `caller_name`), whole `sip_headers` and nested `feedback` objects, and `first_name`, `middle_name`, `last_name`, `name`, and `email` in person objects (matched across snake_case and camelCase; other `name` fields such as queue names are kept). Root-level free-text CSAT `feedback` is always omitted regardless of this setting. Defaults to `true`; set to `false` only if everyone with access to the destination log bucket may see this data.
        *   `path_configs`: (map of object) A mapping of source GCS path URIs (e.g., `"gs://bucket/path/"`) to target Contact Center resources (with `ccaas_project_id`, `ccaas_resource_location`, and `ccaas_resource_id`).
        *   `state_bucket`: (object, optional) Configuration for the interaction state tracking GCS bucket used to suppress duplicate milestones on metadata re-exports (`create_bucket`, `name`, `location`, `retention_days`, `public_access_prevention` defaulting to `"enforced"`).
        *   `grant_project_iam_roles`: (boolean, optional) Whether to automatically create project-level IAM role bindings. Defaults to `true`.
        *   `enable_apis`: (boolean, optional) Whether to automatically enable required GCP service APIs. Defaults to `true`.
        *   `trigger_type`: (string, optional) The trigger type to use for GCS events (`"eventarc"` or `"pubsub"`). Defaults to `"eventarc"`. Use `"pubsub"` for dual-region buckets (e.g., Canada) or advanced reliability features.
        *   `service_name`: (string, optional) The name of the Cloud Run service. Defaults to `"metadata-logger"`.
        *   `ingress`: (string, optional) Cloud Run ingress setting (`"INGRESS_TRAFFIC_ALL"`, `"INGRESS_TRAFFIC_INTERNAL_ONLY"`, or `"INGRESS_TRAFFIC_INTERNAL_LOAD_BALANCER"`). Defaults to `"INGRESS_TRAFFIC_ALL"`. Set to `"INGRESS_TRAFFIC_INTERNAL_ONLY"` to restrict access to same-project Eventarc/Pub/Sub and VPC traffic.
        *   `vpc_access`: (object, optional) Direct VPC Egress (`network`, `subnet`, `tags`) or Serverless VPC Access (`connector`) configuration with `egress` (defaults to `"ALL_TRAFFIC"`) for environments with Cloud Run egress org policies or VPC Service Controls perimeters. Defaults to `null`.
    *   `enable_metadata_dashboards`: (boolean, optional) Whether to deploy the metadata log-based calls and chats dashboards and metrics. Defaults to `false`.
    *   `metadata_dashboards`: (object, optional) Configuration settings for the metadata log-based dashboards (used when `enable_metadata_dashboards = true`):
        *   `custom_log_name`: (string, optional) Identifier for custom metadata milestone logs (defaults to `"contactcenteraiplatform.googleapis.com%2Fmetadata"`).
        *   `established_call_rate_upper_bound`: (number, optional) Upper bound for the metadata Calls dashboard rate gauge (defaults to `established_call_rate_upper_bound`).
        *   `escalated_chat_rate_upper_bound`: (number, optional) Upper bound for the metadata Chats dashboard rate gauge (defaults to `escalated_chat_rate_upper_bound`).
        *   `log_bucket`: (object, optional) The log bucket where metadata milestone logs are stored (`location` defaults to `"global"`, `name` defaults to `"_Default"`).
    *   `enable_ces_tracer`: (boolean, optional) Whether to deploy the CXAS Tracer Cloud Run service and its Log Router sink / Pub/Sub delivery pipeline. Defaults to `false`.
    *   `ces_tracer`: (object, optional) Configuration settings for the CXAS Tracer service (used when `enable_ces_tracer = true`):
        *   `project_id`: (string, optional) The GCP project ID hosting Dialogflow/CXAS, the Log Router sink, Pub/Sub, and Cloud Run (defaults to `project_id`).
        *   `region`: (string, optional) Location for the Cloud Run deployment (defaults to `"us-central1"`).
        *   `image_url`: (string, required when `enable_ces_tracer = true`) The Artifact Registry URI of the compiled container image (e.g., `"europe-west1-docker.pkg.dev/.../ces-tracer:latest"`).
        *   `trace_project_id`: (string, optional) Target GCP project ID where Cloud Trace spans are written (defaults to the resolved CXAS project ID or `project_id`).
        *   `app_configs`: (list of object, optional) Static mappings from Dialogflow `ConversationProfile` to target CXAS App configurations (`conversation_profile`, `ces_project_id`, `ces_location`, `ces_app_id`, `trace_project_id`). When empty, CXAS apps are resolved dynamically via the Dialogflow `ConversationProfile` API.
        *   `ack_deadline_seconds`: (number, optional) Ack deadline of the Pub/Sub push subscription (10–600), also used as the Cloud Run request timeout. Must exceed end-to-end trace processing time. Defaults to `300`.
        *   `skip_if_trace_exists`: (boolean, optional) Whether to skip writing spans when the conversation's root span already exists in Cloud Trace (best-effort idempotency guard against Pub/Sub redeliveries). Defaults to `true`.
        *   `redact_pii`: (boolean, optional) Whether to redact user utterances in turn span display names and sensitive PII fields in span attributes (best-effort, key-based). Defaults to `true`; set to `false` only if everyone with Cloud Trace access on the trace project may see conversation content.
        *   `initial_delay_seconds`: (number, optional) Seconds to wait before querying Cloud Logging so final conversation log entries are indexed. Defaults to `2`.
        *   `grant_project_iam_roles`: (boolean, optional) Whether to automatically create project-level IAM role bindings. Defaults to `true`.
        *   `enable_apis`: (boolean, optional) Whether to automatically enable required GCP service APIs. Defaults to `true`.
        *   `service_name`: (string, optional) The name of the Cloud Run service. Defaults to `"ces-tracer"`.
        *   `ingress`: (string, optional) Cloud Run ingress setting (`"INGRESS_TRAFFIC_ALL"`, `"INGRESS_TRAFFIC_INTERNAL_ONLY"`, or `"INGRESS_TRAFFIC_INTERNAL_LOAD_BALANCER"`). Defaults to `"INGRESS_TRAFFIC_ALL"`. Set to `"INGRESS_TRAFFIC_INTERNAL_ONLY"` to restrict access to same-project Pub/Sub push and VPC traffic (note: direct `curl` invocations from outside the VPC require `"INGRESS_TRAFFIC_ALL"`).
        *   `vpc_access`: (object, optional) Direct VPC Egress (`network`, `subnet`, `tags`) or Serverless VPC Access (`connector`) configuration with `egress` (defaults to `"ALL_TRAFFIC"`) for environments with Cloud Run egress org policies or VPC Service Controls perimeters. Defaults to `null`.
        *   `otlp_endpoint`: (string, optional) Custom OTLP/HTTP endpoint URL for trace export (e.g. an in-VPC OpenTelemetry Collector). Defaults to Google Cloud Telemetry API (`https://telemetry.googleapis.com/v1/traces`); custom endpoints are called without authentication headers.
        *   `otlp_protocol`: (string, optional) OTLP/HTTP serialization protocol (`"http/protobuf"` or `"http/json"`). Defaults to `"http/protobuf"`.
        *   `otlp_insecure`: (boolean, optional) Disable TLS certificate verification for custom HTTPS OTLP endpoints (ignored for Google Cloud endpoints). Defaults to `false`.
        *   `otlp_service_name`: (string, optional) OpenTelemetry `service.name` resource attribute (`OTEL_SERVICE_NAME`). Defaults to `service_name`.
        *   `genai_capture_content`: (string, optional) OpenTelemetry GenAI content capture mode (`"NO_CONTENT"`, `"SPAN_ONLY"`, `"EVENT_ONLY"`, `"SPAN_AND_EVENT"`). Defaults to `"SPAN_ONLY"` when `redact_pii = false` and is always suppressed when `redact_pii = true`.
        *   `genai_span_names`: (boolean, optional) When `true`, uses strict OpenTelemetry GenAI span names instead of human-readable CXAS names. Defaults to `false`.
        *   `session_variable_attributes`: (map of string, optional) Allowlist mapping CXAS session variable names or dot-paths (e.g. `"x-headers.x-call-correlation-id" = "call.correlation_id"`) to custom attribute names on the Conversation root span. Explicitly allowlisted variables are emitted even when `redact_pii = true`. Defaults to `{}`.

    The easiest way to pass these variables is via a `project.auto.tfvars` file.
    Create a file named `project.auto.tfvars` in this directory with the
    following content, replacing the placeholder values:

    ```hcl
    project_id                        = "<YOUR_GCP_PROJECT_ID>"
    established_call_rate_upper_bound = 100
    escalated_chat_rate_upper_bound   = 100

    # Set to true to deploy the metadata logger (defaults to false)
    enable_metadata_logger = true

    # Metadata Logger configuration (only required if enable_metadata_logger is true)
    metadata_logger = {
      storage_project_id = "<PROBER_GCP_PROJECT_ID>"
      region             = "europe-west1"
      image_url          = "europe-docker.pkg.dev/<PROBER_GCP_PROJECT_ID>/metadata-logger/metadata-logger:latest"
      state_bucket = {
        create_bucket  = true
        location       = "europe-west1"
        retention_days = 30
      }
      path_configs = {
        "gs://<CCAAS_ARTIFACT_BUCKET>/<CCAAS_INSTANCE_FOLDER>/metadata/" = {
          ccaas_project_id        = "<TARGET_PROJECT_ID>"
          ccaas_resource_location = "europe-west1"
          ccaas_resource_id       = "iva"
        }
      }
    }

    # Set to true to deploy the metadata log-based Calls and Chats dashboards (defaults to false)
    enable_metadata_dashboards = true

    # Set to true to deploy the CXAS Tracer service (defaults to false)
    enable_ces_tracer = true

    ces_tracer = {
      region    = "europe-west1"
      image_url = "europe-west1-docker.pkg.dev/<YOUR_GCP_PROJECT_ID>/ces-tracer/ces-tracer:latest"
    }
    ```

3.  **Plan and Apply:** `terraform plan` Review the plan to ensure it
    creates the expected logs-based metrics and dashboards.

    ```
    terraform apply
    ```

    Confirm the apply operation when prompted.

## Viewing the Dashboards

Once applied, the dashboards can be found in the Google Cloud Console:

1.  Navigate to the
    [Monitoring > Dashboards](https://console.cloud.google.com/monitoring/dashboards)
    section.
2.  Select the project you specified in the `project_id` variable.
3.  The dashboards will be listed under the following names:
    *   `"Calls Monitoring"`
    *   `"Chats Monitoring"`
    *   `"DialogFlow Playbook Monitoring"`
    *   `"DialogFlow CX Monitoring"`
    *   `"CCaaS Errors Dashboard"`
    *   `"CCaaS Log Analytics"`
    *   `"CCaaS - Platform"`
    *   `"Calls Monitoring (Metadata Logs)"` *(if `enable_metadata_dashboards = true`)*
    *   `"Chats Monitoring (Metadata Logs)"` *(if `enable_metadata_dashboards = true`)*

## Destroying the Dashboards and Metrics

To remove the dashboards and the logs-based metrics managed by Terraform:

```
terraform destroy
```

## Modifying Dashboards or Metrics

1.  Edit the `*.tf` files within the `modules/` subdirectories to change
    metrics, widgets, or layouts.
2.  Run `terraform plan` to see the proposed changes.
3.  Run `terraform apply` to apply the changes.

## Gemini for CX Observability Agent Skills

The [`skills/`](skills/README.md) directory contains reusable, vendor-agnostic agent skills and scripts for discovering Gemini for CX topologies, querying Cloud Logging, auditing alert policies, and triaging production incidents (see [skills/README.md](skills/README.md) for the full reference). Skill, directory, and configuration file names keep the legacy `gecx` identifier for backwards compatibility:

*   **Environment Discovery (`skills/discover-gecx-environments`):** Automatically discovers CCaaS contact centers, Dialogflow CX agents, Dialogflow Conversation Profiles, CX Agent Studio (CES) apps, CX Insights settings and summarization generators, and central log destinations across GCP projects via native REST APIs. Generates and updates a local `gecx_environments.yaml` configuration file based on [gecx_environments.yaml.sample](gecx_environments.yaml.sample).
*   **Log Query & Correlation (`skills/query-gecx-logs`):** Provides diagnostic workflows and ready-to-use Cloud Logging and BigQuery Log Analytics SQL query templates for analyzing CCaaS session lifecycles, Dialogflow Telephony (`incoming_call` via Phone Gateway and SIP Telephony Integration), virtual agent sessions, CX Insights ingestion/update logs, and cross-product interaction correlation.
*   **Alert Policy Fidelity Audit (`skills/audit-alert-policy-fidelity`):** Audits Cloud Monitoring alert policies for display name vs. threshold drift, TPS vs. cumulative delta unit mismatches, hidden filter exclusions, and false absence auto-resolves.
*   **DFCX Webhook, Apigee & Handoff Loop Triage (`skills/triage-dfcx-apigee-webhooks`):** Correlates Dialogflow CX webhook 4xx/5xx errors, Apigee proxy faults/TPS spikes, and DFCX ↔ CES handoff loops via `Execution Sequence` and Apigee fault logs.
*   **CCaaS Agent Location & Site Correlation (`skills/correlate-ccaip-agent-location`):** Correlates agent-side CCaaS / Twilio WebRTC errors with physical site, vendor, and WFH metadata in BigQuery to isolate local site/VDI network issues from platform blips.
*   **Data Access & Deployment Audit Triage (`skills/triage-data-access-and-deploy-audits`):** Triages Data Access audit alerts (separating benign read-only Console UI checks from mutations) and correlates Dialogflow CX `Agents.RestoreAgent` CI/CD deployments across host projects.

## Interaction Tracing Scripts

Beyond the Terraform-managed dashboards, this repository also includes a set of Python scripts in the `interaction_tracing/` directory. These scripts are designed to help developers and support engineers fetch, correlate, and visualize logs from Contact Center as a Service (CCaaS) and Dialogflow CX.

**Key features:**

*   Fetch logs from CCaaS and Dialogflow based on interaction IDs (calls or chats).
*   Automatically map CCaaS interaction IDs to Dialogflow Conversation IDs.
*   Generate Mermaid Gantt charts to visualize the timeline of interaction events, making it easier to troubleshoot and understand interaction flows.
*   Analyze logs at scale using standalone BigQuery SQL scripts (see [BQ README](interaction_tracing/bq/README.md)).

For detailed usage and examples, please refer to the [Interaction Tracing README](interaction_tracing/README.md).

**Typical Workflow:**

1.  Use `interaction_tracing/get_all_interaction_logs.py` to gather combined logs for a specific interaction.
2.  Use `interaction_tracing/generate_interaction_timeline.py` to create a visual timeline from the logs.

## Metadata Logging Service

Beyond dashboards, this repository includes the `metadata_logging/` service. It is a Cloud Run-based telemetry ingestion pipeline that extracts structured contact center milestones (such as call creation, queue durations, agent handle events, virtual agent escalation deflections, and transfers) from GCS metadata uploads and logs them as structured entries in Google Cloud Logging.

For detailed usage, local regression testing instructions, build steps, and link directories of all parsed milestones, see the [Metadata Logging Service README](metadata_logging/README.md).

## CXAS Tracing Service

The `ces_tracing/` directory contains a Cloud Run-based distributed trace ingestion service (**CXAS Tracer**) for **CX Agent Studio (CXAS)**. Triggered via a Log Router sink and Pub/Sub push subscription whenever a Dialogflow `CompleteConversation` audit log is written, it resolves the target CXAS App (dynamically via `ConversationProfile` or via static overrides), fetches the CXAS conversation turns/spans (via `ces.googleapis.com`) and correlated Cloud Logging events (`cloudaudit.googleapis.com%2Fdata_access`, `dialogflow.googleapis.com%2Fincoming_call`, and `ces.googleapis.com%2Fresponses`), and exports the hierarchical trace annotated with **OpenTelemetry GenAI semantic conventions** over **OTLP/HTTP** (to **Google Cloud Telemetry API** by default or a custom OTLP collector) with W3C `traceparent` tool span correlation.

For build instructions, unit testing, and architecture details, see the [CXAS Tracing Service README](ces_tracing/README.md) and [CXAS Tracer Terraform Module README](modules/ces_tracer/README.md).

> **Cost & privacy:** The CXAS Tracer requires Dialogflow Data Access audit logs to be enabled project-wide, which can significantly increase Cloud Logging ingestion volume (and cost) and stores conversation content in your log buckets. PII redaction of Cloud Trace spans is enabled by default (`redact_pii = true`); disabling it writes user utterances to span names and attributes. See [Cost & Privacy Considerations](modules/ces_tracer/README.md#cost--privacy-considerations).

## Permissions


The account used to run Terraform needs sufficient permissions in the target
project, typically including:

*   `logging.metrics.create`
*   `logging.metrics.delete`
*   `logging.metrics.update`
*   `monitoring.dashboards.create`
*   `monitoring.dashboards.delete`
*   `monitoring.dashboards.update`
*   Roles like `logging.admin` and `monitoring.admin` usually suffice.

## Disclaimer

This is not an officially supported Google product. This project is not eligible for the [Google Open Source Software Vulnerability Rewards Program](https://bughunters.google.com/open-source-security).

## Terms of Service

Usage of this toolkit is subject to the following terms:

*   [Google Cloud Platform Terms of Service](https://cloud.google.com/terms/)
*   [Service Specific Terms](https://cloud.google.com/terms/service-terms)
*   [Cloud Observability SLA](https://cloud.google.com/operations/sla)

## Contributing

Contributions are welcome! Please submit a pull request with your desired
changes.