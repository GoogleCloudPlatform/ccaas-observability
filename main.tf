/**
 * Copyright 2025 Google LLC
 *
 * Licensed under the Apache License, Version 2.0 (the "License");
 * you may not use this file except in compliance with the License.
 * You may obtain a copy of the License at
 *
 *      http://www.apache.org/licenses/LICENSE-2.0
 *
 * Unless required by applicable law or agreed to in writing, software
 * distributed under the License is distributed on an "AS IS" BASIS,
 * WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
 * See the License for the specific language governing permissions and
 * limitations under the License.
 */

module "ccaas_calls_dashboard" {
  source                            = "./modules/calls_dashboard"
  project_id                        = var.project_id
  established_call_rate_upper_bound = var.established_call_rate_upper_bound
}

module "ccaas_chats_dashboard" {
  source                          = "./modules/chats_dashboard"
  project_id                      = var.project_id
  escalated_chat_rate_upper_bound = var.escalated_chat_rate_upper_bound
}

module "df_dashboard" {
  source     = "./modules/df_dashboard"
  project_id = var.project_id
}

module "ccaas_errors_dashboard" {
  source     = "./modules/errors_dashboard"
  project_id = var.project_id
}

module "ccaas_log_analytics_dashboard" {
  source     = "./modules/analytics_dashboard"
  project_id = var.project_id
}

module "ccaas_platform_dashboard" {
  source     = "./modules/platform_dashboard"
  project_id = var.project_id
}

module "metadata_logger" {
  count                   = var.enable_metadata_logger ? 1 : 0
  source                  = "./modules/metadata_logger"
  storage_project_id      = var.metadata_logger.storage_project_id
  region                  = var.metadata_logger.region
  gcs_path_configs        = var.metadata_logger.path_configs
  image_url               = var.metadata_logger.image_url
  grant_project_iam_roles = var.metadata_logger.grant_project_iam_roles
  enable_apis             = var.metadata_logger.enable_apis
  custom_log_name         = var.metadata_logger.custom_log_name
  redact_pii              = var.metadata_logger.redact_pii
  state_bucket            = var.metadata_logger.state_bucket
  ingress                 = var.metadata_logger.ingress
  vpc_access              = var.metadata_logger.vpc_access
}

module "ccaas_metadata_calls_dashboard" {
  count                             = var.enable_metadata_dashboards ? 1 : 0
  source                            = "./modules/metadata_calls_dashboard"
  project_id                        = var.project_id
  established_call_rate_upper_bound = coalesce(var.metadata_dashboards.established_call_rate_upper_bound, var.established_call_rate_upper_bound)
  custom_log_name                   = var.metadata_dashboards.custom_log_name
  log_bucket                        = var.metadata_dashboards.log_bucket
}

module "ccaas_metadata_chats_dashboard" {
  count                           = var.enable_metadata_dashboards ? 1 : 0
  source                          = "./modules/metadata_chats_dashboard"
  project_id                      = var.project_id
  escalated_chat_rate_upper_bound = coalesce(var.metadata_dashboards.escalated_chat_rate_upper_bound, var.escalated_chat_rate_upper_bound)
  custom_log_name                 = var.metadata_dashboards.custom_log_name
  log_bucket                      = var.metadata_dashboards.log_bucket
}

module "ces_tracer" {
  count                       = var.enable_ces_tracer ? 1 : 0
  source                      = "./modules/ces_tracer"
  project_id                  = coalesce(var.ces_tracer.project_id, var.project_id)
  region                      = var.ces_tracer.region
  image_url                   = var.ces_tracer.image_url
  trace_project_id            = var.ces_tracer.trace_project_id
  app_configs                 = var.ces_tracer.app_configs
  redact_pii                  = var.ces_tracer.redact_pii
  ack_deadline_seconds        = var.ces_tracer.ack_deadline_seconds
  skip_if_trace_exists        = var.ces_tracer.skip_if_trace_exists
  initial_delay_seconds       = var.ces_tracer.initial_delay_seconds
  include_cloud_logs          = var.ces_tracer.include_cloud_logs
  grant_project_iam_roles     = var.ces_tracer.grant_project_iam_roles
  enable_apis                 = var.ces_tracer.enable_apis
  service_name                = var.ces_tracer.service_name
  ingress                     = var.ces_tracer.ingress
  vpc_access                  = var.ces_tracer.vpc_access
  otlp_endpoint               = var.ces_tracer.otlp_endpoint
  otlp_protocol               = var.ces_tracer.otlp_protocol
  otlp_insecure               = var.ces_tracer.otlp_insecure
  otlp_service_name           = var.ces_tracer.otlp_service_name
  genai_capture_content       = var.ces_tracer.genai_capture_content
  genai_span_names            = var.ces_tracer.genai_span_names
  session_variable_attributes = var.ces_tracer.session_variable_attributes
}
