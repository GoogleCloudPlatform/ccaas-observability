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

variable "project_id" {
  type        = string
  description = "The Google Cloud project ID hosting Dialogflow/CXAS, the Log Router sink, Pub/Sub, and the Cloud Run service."
}

variable "region" {
  type        = string
  description = "The region to deploy the Cloud Run service."
  default     = "us-central1"
}

variable "image_url" {
  type        = string
  description = "The container image path in Artifact Registry (e.g., us-central1-docker.pkg.dev/my-project/my-repo/ces-tracer:latest)."
  nullable    = false
  validation {
    condition     = trimspace(var.image_url) != ""
    error_message = "image_url must be set to the ces-tracer container image (set ces_tracer.image_url when enable_ces_tracer = true)."
  }
}

variable "trace_project_id" {
  type        = string
  description = "Optional target Google Cloud project ID where Cloud Trace spans are written. Defaults to the resolved CXAS project ID or project_id."
  default     = null
}

variable "app_configs" {
  type = list(object({
    conversation_profile = optional(string, "*")
    ces_project_id       = optional(string)
    ces_location         = string
    ces_app_id           = string
    trace_project_id     = optional(string)
  }))
  description = "Optional static mappings from Dialogflow ConversationProfile (full resource name, short ID, or '*' for default fallback) to target CXAS App configurations. When empty, CXAS apps are resolved dynamically from the Dialogflow ConversationProfile API."
  default     = []
}

variable "ack_deadline_seconds" {
  type        = number
  description = "Ack deadline (seconds) of the Pub/Sub push subscription, also used as the Cloud Run request timeout. Must exceed the end-to-end processing time of a conversation trace to avoid redeliveries."
  default     = 300
  validation {
    condition     = var.ack_deadline_seconds >= 10 && var.ack_deadline_seconds <= 600
    error_message = "ack_deadline_seconds must be between 10 and 600."
  }
}

variable "skip_if_trace_exists" {
  type        = bool
  description = "Whether to skip writing spans when a trace for the conversation already exists in Cloud Trace (best-effort idempotency guard against Pub/Sub redeliveries)."
  default     = true
}

variable "redact_pii" {
  type        = bool
  description = "Whether to redact user utterances in turn span display names and sensitive PII fields in span attributes."
  default     = true
}

variable "initial_delay_seconds" {
  type        = number
  description = "Number of seconds to wait before querying Cloud Logging so final conversation log entries are indexed."
  default     = 2
}

variable "include_cloud_logs" {
  type        = bool
  description = "Whether to query Cloud Logging for Dialogflow audit logs, Telephony incoming_call events, and CES response logs (supervisor detections and turn_completed). Set to false on high-volume CXAS deployments to avoid Cloud Logging read quota limits (60 reads/min default) and omit roles/logging.viewer and roles/logging.privateLogViewer IAM bindings; traces are still built from the CompleteConversation event and CES GetConversation API."
  default     = true
}

variable "grant_project_iam_roles" {
  type        = bool
  description = "Whether to let the module automatically create the project-level IAM role bindings for Cloud Run, Cloud Logging, Cloud Trace, and Pub/Sub. Set to false if these are managed externally (e.g., via a project factory)."
  default     = true
}

variable "enable_apis" {
  type        = bool
  description = "Whether to let the module automatically enable necessary Google Cloud service APIs (run, cloudresourcemanager, logging, cloudtrace, ces, dialogflow, pubsub). Set to false if these are managed externally (e.g., via a project factory)."
  default     = true
}

variable "service_name" {
  type        = string
  description = "The name of the Cloud Run service and prefix for related resources."
  default     = "ces-tracer"
  validation {
    condition     = length(var.service_name) <= 20
    error_message = "The service_name must be 20 characters or less to avoid exceeding service account ID limits."
  }
}

variable "ingress" {
  type        = string
  description = "Ingress traffic setting for the Cloud Run service (e.g., INGRESS_TRAFFIC_INTERNAL_ONLY to restrict to same-project Pub/Sub push and VPC traffic; note that direct curl invocations from outside the VPC require INGRESS_TRAFFIC_ALL). Supported values: INGRESS_TRAFFIC_ALL, INGRESS_TRAFFIC_INTERNAL_ONLY, INGRESS_TRAFFIC_INTERNAL_LOAD_BALANCER."
  default     = "INGRESS_TRAFFIC_ALL"
  validation {
    condition = var.ingress == null || contains([
      "INGRESS_TRAFFIC_ALL",
      "INGRESS_TRAFFIC_INTERNAL_ONLY",
      "INGRESS_TRAFFIC_INTERNAL_LOAD_BALANCER",
    ], var.ingress)
    error_message = "ingress must be one of INGRESS_TRAFFIC_ALL, INGRESS_TRAFFIC_INTERNAL_ONLY, or INGRESS_TRAFFIC_INTERNAL_LOAD_BALANCER."
  }
}

variable "vpc_access" {
  type = object({
    connector = optional(string)
    egress    = optional(string, "ALL_TRAFFIC")
    network   = optional(string)
    subnet    = optional(string)
    tags      = optional(list(string))
  })
  description = "Optional Direct VPC Egress or Serverless VPC Access connector configuration for the Cloud Run service (e.g., to route traffic inside a VPC-SC perimeter or to an internal OTLP collector)."
  default     = null
}

variable "otlp_endpoint" {
  type        = string
  description = "Optional custom OTLP/HTTP endpoint URL for trace export (base URL such as 'http://10.0.0.5:4318' or full '/v1/traces' URL). When null, defaults to Google Cloud Telemetry API ('https://telemetry.googleapis.com/v1/traces') using ADC authentication. Custom endpoints are called without authentication headers."
  default     = null
}

variable "otlp_protocol" {
  type        = string
  description = "OTLP/HTTP serialization protocol: 'http/protobuf' (default) or 'http/json'."
  default     = "http/protobuf"
  validation {
    condition     = contains(["http/protobuf", "http/json"], var.otlp_protocol)
    error_message = "otlp_protocol must be either 'http/protobuf' or 'http/json'."
  }
}

variable "otlp_insecure" {
  type        = bool
  description = "When true, disables TLS certificate verification when exporting to a custom HTTPS OTLP endpoint (for example, an internal VPC collector with a self-signed certificate). Ignored for Google Cloud Telemetry API endpoints."
  default     = false
}

variable "otlp_service_name" {
  type        = string
  description = "Optional OpenTelemetry service.name resource attribute (OTEL_SERVICE_NAME). Defaults to var.service_name."
  default     = null
}

variable "genai_capture_content" {
  type        = string
  description = "Optional OpenTelemetry GenAI content capture mode (OTEL_INSTRUMENTATION_GENAI_CAPTURE_CONTENT: NO_CONTENT, SPAN_ONLY, EVENT_ONLY, or SPAN_AND_EVENT). Controls recording of gen_ai.input.messages, gen_ai.output.messages, gen_ai.tool.call.arguments, and gen_ai.tool.call.result. When null, automatically defaults to SPAN_ONLY if redact_pii = false and NO_CONTENT if redact_pii = true. Content capture is always suppressed when redact_pii = true."
  default     = null
  validation {
    condition = var.genai_capture_content == null || contains([
      "NO_CONTENT",
      "SPAN_ONLY",
      "EVENT_ONLY",
      "SPAN_AND_EVENT",
    ], upper(trimspace(var.genai_capture_content)))
    error_message = "genai_capture_content must be null or one of NO_CONTENT, SPAN_ONLY, EVENT_ONLY, or SPAN_AND_EVENT."
  }
}

variable "genai_span_names" {
  type        = bool
  description = "When true (OTEL_GENAI_SPAN_NAMES=true), uses strict OpenTelemetry GenAI span names (e.g. 'invoke_agent <agent>', 'realtime_inference <model>', 'execute_tool <tool>', 'tools/call <tool>', 'user_speech') instead of human-readable CXAS names (e.g. 'OpenApiTool (<tool>)', 'LLM (<agent>)')."
  default     = false
}

variable "session_variable_attributes" {
  type        = map(string)
  description = "Optional allowlist mapping CXAS session variable names or dot-paths (e.g. 'x-headers.x-call-correlation-id' or 'route') to custom attribute names recorded on the Conversation root span (e.g. 'call.correlation_id'). Explicitly allowlisted variables are emitted even when redact_pii = true; missing or empty values are omitted. Lookup inside 'x-headers' is case-insensitive."
  default     = {}
  validation {
    condition = alltrue([
      for k, v in var.session_variable_attributes : trimspace(k) != "" && trimspace(v) != ""
    ])
    error_message = "Every key and value in session_variable_attributes must be a non-empty string."
  }
}
