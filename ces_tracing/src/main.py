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

"""Cloud Run service for ingesting CES conversation traces via OTLP/HTTP."""

from datetime import datetime, timedelta, timezone
import json
import logging
import math
import os
import re
import time
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urlparse

from flask import Flask, request
import google.auth
from google.auth.transport.requests import AuthorizedSession
from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import (
    ExportTraceServiceRequest,
    ExportTraceServiceResponse,
)
from opentelemetry.proto.common.v1.common_pb2 import (
    AnyValue,
    ArrayValue,
    InstrumentationScope,
    KeyValue,
    KeyValueList,
)
from opentelemetry.proto.resource.v1.resource_pb2 import Resource
from opentelemetry.proto.trace.v1.trace_pb2 import (
    ResourceSpans,
    ScopeSpans,
    Span,
    Status,
)
import requests

from transform import (
    MAX_ATTRIBUTE_STRING_BYTES,
    MAX_DISPLAY_NAME_BYTES,
    MAX_STATUS_MESSAGE_BYTES,
    OTLP_SPAN_KIND_INTERNAL,
    build_otlp_export_trace_request_json,
    build_otlp_resource_attributes,
    convert_to_trace_spans,
    datetime_to_unix_nano,
    extract_complete_conversation_event,
    extract_trace_id_from_span,
    hash_to_span_id,
    hash_to_trace_id,
    parse_ces_agent_resource,
    parse_time,
    resolve_capture_content,
    truncate_str,
)

# Configure standard stream logging for Cloud Run logs
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("ces_tracer_app")

app = Flask(__name__)

DEFAULT_OTLP_TRACES_ENDPOINT = "https://telemetry.googleapis.com/v1/traces"
_GCP_TELEMETRY_HOST_RE = re.compile(r"^(?:[a-z0-9-]+-)?telemetry\.googleapis\.com$")

# Read environment configurations
PROJECT_ID = os.getenv("PROJECT_ID", "")
TRACE_PROJECT_ID = os.getenv("TRACE_PROJECT_ID", "")
APP_CONFIGS_STR = os.getenv("APP_CONFIGS", "[]")
REDACT_PII = os.getenv("REDACT_PII", "true").strip().lower() in ("true", "1", "yes")
INITIAL_DELAY_SECONDS = float(os.getenv("INITIAL_DELAY_SECONDS", "2.0"))
SKIP_IF_TRACE_EXISTS = os.getenv("SKIP_IF_TRACE_EXISTS", "true").strip().lower() in ("true", "1", "yes")
INCLUDE_CLOUD_LOGS = os.getenv("INCLUDE_CLOUD_LOGS", "true").strip().lower() in ("true", "1", "yes")

# OTLP/HTTP exporter configuration (standard OpenTelemetry environment variable names)
OTEL_EXPORTER_OTLP_TRACES_ENDPOINT = os.getenv("OTEL_EXPORTER_OTLP_TRACES_ENDPOINT", "").strip()
OTEL_EXPORTER_OTLP_ENDPOINT = os.getenv("OTEL_EXPORTER_OTLP_ENDPOINT", "").strip()
OTEL_EXPORTER_OTLP_PROTOCOL = (
    os.getenv("OTEL_EXPORTER_OTLP_PROTOCOL", "http/protobuf").strip().lower() or "http/protobuf"
)
OTEL_EXPORTER_OTLP_INSECURE = (
    os.getenv("OTEL_EXPORTER_OTLP_INSECURE", "false").strip().lower() in ("true", "1", "yes")
)
OTEL_SERVICE_NAME = os.getenv("OTEL_SERVICE_NAME", "ces-tracer").strip() or "ces-tracer"
OTEL_INSTRUMENTATION_GENAI_CAPTURE_CONTENT = os.getenv(
    "OTEL_INSTRUMENTATION_GENAI_CAPTURE_CONTENT", ""
).strip()
OTEL_GENAI_SPAN_NAMES = (
    os.getenv("OTEL_GENAI_SPAN_NAMES", "false").strip().lower() in ("true", "1", "yes")
)
SESSION_VARIABLE_ATTRIBUTES_STR = os.getenv("SESSION_VARIABLE_ATTRIBUTES", "{}")


def parse_session_variable_attributes(raw_value: str) -> Dict[str, str]:
    """Parses SESSION_VARIABLE_ATTRIBUTES JSON mapping (source_path -> target_attribute_name)."""
    text = (raw_value or "").strip()
    if not text:
        return {}
    try:
        parsed = json.loads(text)
    except Exception as e:
        logger.error(f"Failed to parse SESSION_VARIABLE_ATTRIBUTES environment variable as JSON: {e}")
        return {}
    if not isinstance(parsed, dict):
        logger.warning("SESSION_VARIABLE_ATTRIBUTES is not a JSON object; ignoring.")
        return {}
    cleaned: Dict[str, str] = {}
    for k, v in parsed.items():
        if not isinstance(k, str) or not k.strip():
            continue
        target = v.strip() if isinstance(v, str) else ""
        cleaned[k.strip()] = target
    return cleaned


def resolve_otlp_traces_endpoint(
    traces_endpoint: Optional[str] = None,
    base_endpoint: Optional[str] = None,
) -> str:
    """Resolves the target OTLP/HTTP traces URL following OpenTelemetry conventions.

    Precedence:
    1. OTEL_EXPORTER_OTLP_TRACES_ENDPOINT (used verbatim, per OTel spec)
    2. OTEL_EXPORTER_OTLP_ENDPOINT (appends '/v1/traces' unless already ending with '/v1/traces')
    3. Default Google Cloud Telemetry API: https://telemetry.googleapis.com/v1/traces
    """
    te = (OTEL_EXPORTER_OTLP_TRACES_ENDPOINT if traces_endpoint is None else traces_endpoint).strip()
    if te:
        return te
    be = (OTEL_EXPORTER_OTLP_ENDPOINT if base_endpoint is None else base_endpoint).strip()
    if be:
        stripped = be.rstrip("/")
        if stripped.endswith("/v1/traces"):
            return stripped
        return f"{stripped}/v1/traces"
    return DEFAULT_OTLP_TRACES_ENDPOINT


def is_gcp_telemetry_endpoint(endpoint: str) -> bool:
    """Returns True if the endpoint targets Google Cloud's Telemetry API."""
    host = (urlparse(endpoint).hostname or "").lower()
    return bool(_GCP_TELEMETRY_HOST_RE.match(host))


class OtlpExportError(Exception):
    """Base error raised when exporting spans over OTLP/HTTP fails."""


class OtlpPermanentError(OtlpExportError):
    """Non-retryable OTLP export error (e.g., HTTP 400 Bad Request)."""


class OtlpRetryableError(OtlpExportError):
    """Transient OTLP export error (e.g., HTTP 429/5xx or network error) that Pub/Sub should retry."""


class CloudLoggingRetryableError(Exception):
    """Transient Cloud Logging API error (HTTP 429/5xx or network error) deferred to Pub/Sub retry."""

    def __init__(self, message: str, status_code: int = 503):
        super().__init__(message)
        self.status_code = status_code


def _compact_error_text(text: Any, max_bytes: int = 512) -> str:
    """Collapses multi-line error payloads into a compact single-line string for log warnings."""
    collapsed = " ".join(str(text or "").split())
    return truncate_str(collapsed, max_bytes)


try:
    APP_CONFIGS = json.loads(APP_CONFIGS_STR)
    if not isinstance(APP_CONFIGS, list):
        logger.warning("APP_CONFIGS is not a JSON list; resetting to empty list.")
        APP_CONFIGS = []
    else:
        logger.info(f"Loaded CES app configurations: {APP_CONFIGS_STR}")
except Exception as e:
    logger.error(f"Failed to parse APP_CONFIGS environment variable as JSON: {e}")
    APP_CONFIGS = []

SESSION_VARIABLE_ATTRIBUTES = parse_session_variable_attributes(SESSION_VARIABLE_ATTRIBUTES_STR)
if SESSION_VARIABLE_ATTRIBUTES:
    logger.info(
        f"Allowlisted session variable attributes: {sorted(SESSION_VARIABLE_ATTRIBUTES.items())}"
    )

_startup_endpoint = resolve_otlp_traces_endpoint()
_startup_capture_content = resolve_capture_content(
    REDACT_PII, OTEL_INSTRUMENTATION_GENAI_CAPTURE_CONTENT
)
logger.info(f"PII redaction enabled: {REDACT_PII}")
logger.info(
    f"GenAI conventions: capture_content={_startup_capture_content} "
    f"(env={OTEL_INSTRUMENTATION_GENAI_CAPTURE_CONTENT or 'auto'}), "
    f"otel_span_names={OTEL_GENAI_SPAN_NAMES}"
)
if REDACT_PII and OTEL_INSTRUMENTATION_GENAI_CAPTURE_CONTENT.upper() in (
    "SPAN_ONLY",
    "SPAN_AND_EVENT",
):
    logger.warning(
        "OTEL_INSTRUMENTATION_GENAI_CAPTURE_CONTENT=%s is suppressed because REDACT_PII=true.",
        OTEL_INSTRUMENTATION_GENAI_CAPTURE_CONTENT,
    )
logger.info(f"Skip if trace exists: {SKIP_IF_TRACE_EXISTS}")
logger.info(f"Cloud Logging enrichment enabled: {INCLUDE_CLOUD_LOGS}")
logger.info(
    f"OTLP export target: endpoint={_startup_endpoint}, protocol={OTEL_EXPORTER_OTLP_PROTOCOL}, "
    f"service_name={OTEL_SERVICE_NAME}, gcp_auth={is_gcp_telemetry_endpoint(_startup_endpoint)}"
)
if OTEL_EXPORTER_OTLP_INSECURE:
    if is_gcp_telemetry_endpoint(_startup_endpoint):
        logger.warning(
            "OTEL_EXPORTER_OTLP_INSECURE=true is ignored for Google Cloud Telemetry API endpoints."
        )
    else:
        logger.warning(
            f"OTEL_EXPORTER_OTLP_INSECURE=true: TLS certificate verification is DISABLED for {_startup_endpoint}."
        )
        try:
            import urllib3

            urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
        except Exception:
            pass
if SKIP_IF_TRACE_EXISTS and not is_gcp_telemetry_endpoint(_startup_endpoint):
    logger.info(
        "SKIP_IF_TRACE_EXISTS is bypassed for non-GCP OTLP endpoints (Cloud Trace idempotency check not applicable)."
    )

# In-memory caches for credentials/sessions and Dialogflow ConversationProfiles
_authorized_session: Optional[AuthorizedSession] = None
_default_project_id: Optional[str] = None
_otlp_session: Optional[requests.Session] = None
_profile_cache: Dict[str, Dict[str, Any]] = {}
_project_id_cache: Dict[str, str] = {}
_agent_display_names_cache: Dict[Tuple[str, str, str], Tuple[float, Dict[str, str]]] = {}
AGENT_DISPLAY_NAMES_CACHE_TTL_SECONDS = 300.0

PROFILE_RESOURCE_RE = re.compile(
    r"^projects/(?P<project_id>[^/]+)(?:/locations/(?P<location>[^/]+))?/conversationProfiles/(?P<profile_id>[^/]+)$"
)


def get_authorized_session() -> Tuple[Optional[AuthorizedSession], Optional[str]]:
    """Initializes or returns a cached AuthorizedSession using Application Default Credentials."""
    global _authorized_session, _default_project_id
    if _authorized_session is None:
        try:
            creds, default_proj = google.auth.default(
                scopes=["https://www.googleapis.com/auth/cloud-platform"]
            )
            _authorized_session = AuthorizedSession(creds)
            _default_project_id = default_proj
        except Exception as e:
            logger.error(f"Failed to initialize Application Default Credentials: {e}")
            return None, None
    return _authorized_session, _default_project_id


def get_otlp_session() -> requests.Session:
    """Initializes or returns a cached plain HTTP session for unauthenticated custom OTLP collectors."""
    global _otlp_session
    if _otlp_session is None:
        _otlp_session = requests.Session()
    return _otlp_session


def fetch_conversation_profile(
    session: AuthorizedSession, conversation_profile_name: str
) -> Optional[Dict[str, Any]]:
    """Fetches a Dialogflow ConversationProfile via REST API (with in-memory caching)."""
    if not conversation_profile_name:
        return None

    if conversation_profile_name in _profile_cache:
        return _profile_cache[conversation_profile_name]

    match = PROFILE_RESOURCE_RE.match(conversation_profile_name.strip())
    location = match.group("location") if match and match.group("location") else "global"

    if location == "global":
        endpoint = "https://dialogflow.googleapis.com"
    else:
        endpoint = f"https://{location}-dialogflow.googleapis.com"

    url = f"{endpoint}/v2beta1/{conversation_profile_name.strip('/')}"
    try:
        resp = session.get(url, timeout=15)
        if resp.status_code != 200:
            logger.warning(
                f"Dialogflow ConversationProfile GET {url} returned {resp.status_code}: {resp.text}"
            )
            return None
        profile_data = resp.json()
        if isinstance(profile_data, dict):
            _profile_cache[conversation_profile_name] = profile_data
            return profile_data
    except Exception as e:
        logger.warning(f"Error fetching ConversationProfile {conversation_profile_name}: {e}")
    return None


def match_static_app_config(
    conversation_profile: Optional[str], df_project_id: Optional[str]
) -> Optional[Dict[str, Any]]:
    """Matches a conversation profile against static APP_CONFIGS overrides."""
    if not APP_CONFIGS:
        return None

    profile_str = (conversation_profile or "").strip()
    short_profile_id = profile_str.rsplit("/", 1)[-1] if "/" in profile_str else profile_str

    # 1. Exact or short ID match on conversation_profile
    if profile_str:
        for cfg in APP_CONFIGS:
            if not isinstance(cfg, dict):
                continue
            cfg_profile = (cfg.get("conversation_profile") or "").strip()
            if cfg_profile and cfg_profile != "*":
                if cfg_profile == profile_str or cfg_profile == short_profile_id:
                    return cfg

    # 2. Wildcard / default config match (where conversation_profile is omitted or '*')
    for cfg in APP_CONFIGS:
        if not isinstance(cfg, dict):
            continue
        cfg_profile = (cfg.get("conversation_profile") or "").strip()
        if not cfg_profile or cfg_profile == "*":
            cfg_df_proj = cfg.get("df_project_id") or cfg.get("ces_project_id")
            if not cfg_df_proj or not df_project_id or cfg_df_proj == df_project_id:
                return cfg

    return None


def resolve_ces_target(
    session: AuthorizedSession,
    event_info: Dict[str, Any],
    audit_entries: Optional[List[Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """Resolves the target CES project, location, app_id, and trace_project_id for a conversation.

    Resolution order:
    1. Explicit parameters in direct invocation payload (`ces_project_id`, `ces_location`, `ces_app_id`).
    2. Explicit match in `APP_CONFIGS` for the conversation profile.
    3. Dynamic lookup of `conversationProfile` via Dialogflow REST API -> `automatedAgentConfig.agent`.
    4. Fallback wildcard entry in `APP_CONFIGS`.
    """
    df_project_id = event_info.get("df_project_id") or PROJECT_ID
    conversation_profile = event_info.get("conversation_profile")

    # If conversation_profile wasn't on the CompleteConversation event, check fetched audit logs
    if not conversation_profile and audit_entries:
        for entry in audit_entries:
            proto = entry.get("protoPayload") if isinstance(entry, dict) else None
            if not isinstance(proto, dict):
                continue
            resp_obj = proto.get("response") if isinstance(proto.get("response"), dict) else {}
            req_obj = proto.get("request") if isinstance(proto.get("request"), dict) else {}
            profile_candidate = resp_obj.get("conversationProfile") or (
                req_obj.get("conversation", {}).get("conversationProfile")
                if isinstance(req_obj.get("conversation"), dict)
                else None
            )
            if profile_candidate:
                conversation_profile = profile_candidate
                break

    # 1. Explicit parameters in event_info
    if event_info.get("ces_location") and event_info.get("ces_app_id"):
        ces_proj = event_info.get("ces_project_id") or df_project_id
        return {
            "is_ces": True,
            "ces_project_id": ces_proj,
            "ces_location": event_info["ces_location"],
            "ces_app_id": event_info["ces_app_id"],
            "trace_project_id": event_info.get("trace_project_id") or TRACE_PROJECT_ID or ces_proj,
            "conversation_profile": conversation_profile,
        }

    # 2. Check explicit profile match in APP_CONFIGS
    if conversation_profile:
        for cfg in APP_CONFIGS:
            if not isinstance(cfg, dict):
                continue
            cfg_profile = (cfg.get("conversation_profile") or "").strip()
            short_id = conversation_profile.rsplit("/", 1)[-1]
            if cfg_profile and cfg_profile != "*" and cfg_profile in (conversation_profile, short_id):
                ces_proj = cfg.get("ces_project_id") or df_project_id
                return {
                    "is_ces": True,
                    "ces_project_id": ces_proj,
                    "ces_location": cfg.get("ces_location", "global"),
                    "ces_app_id": cfg.get("ces_app_id", ""),
                    "trace_project_id": cfg.get("trace_project_id") or TRACE_PROJECT_ID or ces_proj,
                    "conversation_profile": conversation_profile,
                }

    # 3. Dynamic lookup via Dialogflow ConversationProfile API
    if conversation_profile and session is not None:
        profile_data = fetch_conversation_profile(session, conversation_profile)
        if profile_data is not None:
            auto_cfg = profile_data.get("automatedAgentConfig")
            if not isinstance(auto_cfg, dict) or not auto_cfg.get("agent"):
                return {
                    "is_ces": False,
                    "reason": f"ConversationProfile '{conversation_profile}' has no automatedAgentConfig.agent",
                }
            agent_uri = auto_cfg["agent"]
            ces_info = parse_ces_agent_resource(agent_uri)
            if ces_info is None:
                return {
                    "is_ces": False,
                    "reason": f"ConversationProfile agent '{agent_uri}' is not a CES app",
                }
            ces_proj = ces_info["project_id"]
            return {
                "is_ces": True,
                "ces_project_id": ces_proj,
                "ces_location": ces_info["location"],
                "ces_app_id": ces_info["app_id"],
                "trace_project_id": TRACE_PROJECT_ID or ces_proj,
                "conversation_profile": conversation_profile,
            }

    # 4. Fallback to wildcard/default entry in APP_CONFIGS
    fallback_cfg = match_static_app_config(conversation_profile, df_project_id)
    if fallback_cfg and fallback_cfg.get("ces_app_id"):
        ces_proj = fallback_cfg.get("ces_project_id") or df_project_id
        return {
            "is_ces": True,
            "ces_project_id": ces_proj,
            "ces_location": fallback_cfg.get("ces_location", "global"),
            "ces_app_id": fallback_cfg["ces_app_id"],
            "trace_project_id": fallback_cfg.get("trace_project_id") or TRACE_PROJECT_ID or ces_proj,
            "conversation_profile": conversation_profile,
        }

    return {
        "is_ces": False,
        "reason": (
            f"Could not resolve CES app for session '{event_info.get('session_id')}' "
            f"(conversation_profile={conversation_profile})"
        ),
    }


def fetch_ces_agent_display_names(
    session: AuthorizedSession,
    project_id: str,
    location: str,
    app_id: str,
    max_pages: int = 10,
) -> Dict[str, str]:
    """Fetches a cached map of CES agent URIs/IDs to human-readable displayName values.

    Uses the existing roles/ces.viewer permission (ListAgents) with a 5-minute in-memory TTL.
    Fails open (returns {}) on any API error so trace export is never blocked.
    """
    cache_key = (project_id, location, app_id)
    now = time.monotonic()
    cached = _agent_display_names_cache.get(cache_key)
    if cached is not None and (now - cached[0]) < AGENT_DISPLAY_NAMES_CACHE_TTL_SECONDS:
        return dict(cached[1])

    base_url = (
        f"https://ces.googleapis.com/v1/projects/{project_id}"
        f"/locations/{location}/apps/{app_id}/agents"
    )
    mapping: Dict[str, str] = {}
    page_token = ""

    for _ in range(max_pages):
        params: Dict[str, Any] = {"pageSize": 100}
        if page_token:
            params["pageToken"] = page_token
        try:
            resp = session.get(base_url, params=params, timeout=15)
            if resp.status_code != 200:
                logger.warning(
                    f"CES ListAgents GET {base_url} returned status {resp.status_code}: {resp.text}"
                )
                return {}
            data = resp.json()
            if not isinstance(data, dict):
                return {}
            for agent in data.get("agents") or []:
                if not isinstance(agent, dict):
                    continue
                name_uri = agent.get("name")
                display_name = agent.get("displayName")
                if not isinstance(name_uri, str) or not isinstance(display_name, str):
                    continue
                uri_clean = name_uri.strip()
                dn_clean = display_name.strip()
                if not uri_clean or not dn_clean:
                    continue
                mapping[uri_clean] = dn_clean
                agent_id = uri_clean.rstrip("/").rsplit("/", 1)[-1]
                if agent_id:
                    mapping[agent_id] = dn_clean
            page_token = data.get("nextPageToken") or ""
            if not page_token:
                break
        except Exception as e:
            logger.warning(f"Error calling CES ListAgents {base_url}: {e}")
            return {}

    _agent_display_names_cache[cache_key] = (now, mapping)
    return dict(mapping)


def fetch_ces_conversation(
    session: AuthorizedSession,
    project_id: str,
    location: str,
    app_id: str,
    session_id: str,
    max_attempts: int = 3,
) -> Optional[Dict[str, Any]]:
    """Fetches a CES Conversation resource via the CES v1 REST API with retry."""
    url = (
        f"https://ces.googleapis.com/v1/projects/{project_id}"
        f"/locations/{location}/apps/{app_id}/conversations/{session_id}"
    )

    for attempt in range(1, max_attempts + 1):
        try:
            resp = session.get(url, timeout=20)
            if resp.status_code == 200:
                return resp.json()
            if resp.status_code == 404 and attempt < max_attempts:
                logger.info(
                    f"CES conversation {session_id} not yet available (404), retrying ({attempt}/{max_attempts})..."
                )
                time.sleep(1.5 * attempt)
                continue
            logger.error(
                f"CES API GET {url} returned status {resp.status_code}: {resp.text}"
            )
            return None
        except Exception as e:
            logger.error(f"Error calling CES API {url} (attempt {attempt}/{max_attempts}): {e}")
            if attempt < max_attempts:
                time.sleep(1.5 * attempt)
    return None


def _query_logging_entries(
    session: AuthorizedSession,
    project_id: str,
    log_filter: str,
    max_pages: int = 5,
) -> List[Dict[str, Any]]:
    """Queries Cloud Logging v2 entries:list REST API and returns matching log entry dicts.

    Raises CloudLoggingRetryableError on transient HTTP 429/5xx or network errors so Pub/Sub's
    native retry/backoff can redeliver later. Permanent 4xx responses (e.g. 400/403/404) fail open.
    """
    url = "https://logging.googleapis.com/v2/entries:list"
    entries: List[Dict[str, Any]] = []
    page_token = ""

    for _ in range(max_pages):
        req_body: Dict[str, Any] = {
            "resourceNames": [f"projects/{project_id}"],
            "filter": log_filter,
            "orderBy": "timestamp asc",
            "pageSize": 1000,
        }
        if page_token:
            req_body["pageToken"] = page_token

        try:
            resp = session.post(url, json=req_body, timeout=25)
        except Exception as e:
            msg = f"Error querying Cloud Logging in project {project_id}: {_compact_error_text(e)}"
            logger.warning(msg)
            raise CloudLoggingRetryableError(msg, status_code=503) from e

        status_code = getattr(resp, "status_code", 0)
        if status_code == 429 or status_code >= 500:
            compact_body = _compact_error_text(getattr(resp, "text", ""))
            msg = f"Cloud Logging API returned status {status_code} in project {project_id}: {compact_body}"
            logger.warning(msg)
            raise CloudLoggingRetryableError(
                msg, status_code=429 if status_code == 429 else 503
            )
        if status_code != 200:
            compact_body = _compact_error_text(getattr(resp, "text", ""))
            logger.warning(
                f"Cloud Logging API returned status {status_code} in project {project_id}: {compact_body}"
            )
            break

        try:
            data = resp.json()
        except Exception as e:
            logger.warning(
                f"Failed to parse Cloud Logging response in project {project_id}: {_compact_error_text(e)}"
            )
            break
        page_entries = data.get("entries")
        if isinstance(page_entries, list) and page_entries:
            entries.extend(page_entries)
        page_token = data.get("nextPageToken", "")
        if not page_token:
            break

    return entries


LOG_SUFFIX_DIALOGFLOW_AUDIT = "/logs/cloudaudit.googleapis.com%2Fdata_access"
LOG_SUFFIX_INCOMING_CALL = "/logs/dialogflow.googleapis.com%2Fincoming_call"
LOG_SUFFIX_CES_RESPONSES = "/logs/ces.googleapis.com%2Fresponses"


def _format_rfc3339_utc(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _compute_log_time_window(
    event_info: Optional[Dict[str, Any]],
    conv: Optional[Dict[str, Any]] = None,
    padding_minutes: int = 15,
) -> Tuple[Optional[str], Optional[str]]:
    """Computes a padded RFC3339 UTC (start, end) window around a conversation for Cloud Logging queries."""
    start_times: List[datetime] = []
    end_times: List[datetime] = []

    trigger_entry = event_info.get("audit_log_entry") if isinstance(event_info, dict) else None
    if isinstance(trigger_entry, dict):
        proto = trigger_entry.get("protoPayload")
        resp_obj = proto.get("response") if isinstance(proto, dict) and isinstance(proto.get("response"), dict) else {}
        for ts in (resp_obj.get("startTime"),):
            parsed = parse_time(ts)
            if parsed is not None:
                start_times.append(parsed)
        for ts in (resp_obj.get("endTime"), trigger_entry.get("timestamp")):
            parsed = parse_time(ts)
            if parsed is not None:
                end_times.append(parsed)

    if isinstance(conv, dict):
        parsed_conv_start = parse_time(conv.get("startTime"))
        if parsed_conv_start is not None:
            start_times.append(parsed_conv_start)
        parsed_conv_end = parse_time(conv.get("endTime"))
        if parsed_conv_end is not None:
            end_times.append(parsed_conv_end)
        for turn in conv.get("turns") or []:
            if not isinstance(turn, dict):
                continue
            root_span = turn.get("rootSpan")
            if not isinstance(root_span, dict):
                continue
            st = parse_time(root_span.get("startTime"))
            et = parse_time(root_span.get("endTime"))
            if st is not None:
                start_times.append(st)
            if et is not None:
                end_times.append(et)

    all_times = start_times + end_times
    if not all_times:
        return None, None

    # Use a wider lookback (60m) if we only have end/event timestamps and no conversation start time.
    lookback_minutes = padding_minutes if start_times else max(padding_minutes, 60)
    window_start = min(all_times) - timedelta(minutes=lookback_minutes)
    window_end = max(all_times) + timedelta(minutes=padding_minutes)
    return _format_rfc3339_utc(window_start), _format_rfc3339_utc(window_end)


def _dialogflow_audit_log_filter(project_id: str, session_id: str) -> str:
    return (
        f'logName="projects/{project_id}{LOG_SUFFIX_DIALOGFLOW_AUDIT}" '
        f'AND protoPayload.serviceName="dialogflow.googleapis.com" '
        f'AND (protoPayload.resourceName:"conversations/{session_id}" '
        f'OR protoPayload.response.name:"conversations/{session_id}")'
    )


def _incoming_call_log_filter(project_id: str, session_id: str) -> str:
    return (
        f'logName="projects/{project_id}{LOG_SUFFIX_INCOMING_CALL}" '
        f'AND jsonPayload.conversation:"conversations/{session_id}"'
    )


def _ces_response_log_filter(project_id: str, session_id: str) -> str:
    return (
        f'logName="projects/{project_id}{LOG_SUFFIX_CES_RESPONSES}" '
        f'AND labels.session_id="{session_id}"'
    )


def _combine_log_filters(
    clauses: List[str],
    start_time: Optional[str] = None,
    end_time: Optional[str] = None,
) -> str:
    if len(clauses) == 1:
        body = clauses[0]
    else:
        body = "(" + " OR ".join(f"({clause})" for clause in clauses) + ")"

    parts: List[str] = []
    if start_time:
        parts.append(f'timestamp>="{start_time}"')
    if end_time:
        parts.append(f'timestamp<="{end_time}"')
    if parts:
        parts.append(f"({body})" if len(clauses) == 1 else body)
        return " AND ".join(parts)
    return body


def _partition_log_entries(
    entries: List[Dict[str, Any]],
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]], List[Dict[str, Any]]]:
    """Splits entries returned by a combined Cloud Logging query into audit, incoming_call, and CES response lists."""
    audit_entries: List[Dict[str, Any]] = []
    incoming_call_entries: List[Dict[str, Any]] = []
    ces_response_entries: List[Dict[str, Any]] = []
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        log_name = str(entry.get("logName") or "")
        if log_name.endswith(LOG_SUFFIX_DIALOGFLOW_AUDIT):
            audit_entries.append(entry)
        elif log_name.endswith(LOG_SUFFIX_INCOMING_CALL):
            incoming_call_entries.append(entry)
        elif log_name.endswith(LOG_SUFFIX_CES_RESPONSES):
            ces_response_entries.append(entry)
    return audit_entries, incoming_call_entries, ces_response_entries


def fetch_dialogflow_logs(
    session: AuthorizedSession,
    project_id: str,
    session_id: str,
    start_time: Optional[str] = None,
    end_time: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """Fetches Dialogflow Cloud Audit Logs (data_access) for a conversation session."""
    log_filter = _combine_log_filters(
        [_dialogflow_audit_log_filter(project_id, session_id)],
        start_time=start_time,
        end_time=end_time,
    )
    return _query_logging_entries(session, project_id, log_filter, max_pages=10)


def fetch_incoming_call_logs(
    session: AuthorizedSession,
    project_id: str,
    session_id: str,
    start_time: Optional[str] = None,
    end_time: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """Fetches Dialogflow Telephony incoming_call logs for a conversation session."""
    log_filter = _combine_log_filters(
        [_incoming_call_log_filter(project_id, session_id)],
        start_time=start_time,
        end_time=end_time,
    )
    return _query_logging_entries(session, project_id, log_filter, max_pages=5)


def fetch_ces_response_logs(
    session: AuthorizedSession,
    project_id: str,
    session_id: str,
    start_time: Optional[str] = None,
    end_time: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """Fetches CES response logs (for supervisor detections and turnCompleted) for a session."""
    log_filter = _combine_log_filters(
        [_ces_response_log_filter(project_id, session_id)],
        start_time=start_time,
        end_time=end_time,
    )
    return _query_logging_entries(session, project_id, log_filter, max_pages=5)


def fetch_conversation_logs(
    session: AuthorizedSession,
    df_project_id: str,
    ces_project_id: str,
    session_id: str,
    *,
    include_audit: bool = True,
    include_incoming_call: bool = True,
    include_ces_responses: bool = True,
    start_time: Optional[str] = None,
    end_time: Optional[str] = None,
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]], List[Dict[str, Any]]]:
    """Fetches conversation Cloud Logging streams with minimal entries:list API calls.

    Combines all requested streams into 1 entries:list request when df_project_id == ces_project_id,
    or at most 2 requests when Dialogflow and CES live in different projects.
    """
    if not (include_audit or include_incoming_call or include_ces_responses):
        return [], [], []

    audit_entries: List[Dict[str, Any]] = []
    incoming_call_entries: List[Dict[str, Any]] = []
    ces_response_entries: List[Dict[str, Any]] = []

    if df_project_id == ces_project_id:
        clauses: List[str] = []
        if include_audit:
            clauses.append(_dialogflow_audit_log_filter(df_project_id, session_id))
        if include_incoming_call:
            clauses.append(_incoming_call_log_filter(df_project_id, session_id))
        if include_ces_responses:
            clauses.append(_ces_response_log_filter(ces_project_id, session_id))
        combined_filter = _combine_log_filters(clauses, start_time=start_time, end_time=end_time)
        entries = _query_logging_entries(session, df_project_id, combined_filter, max_pages=10)
        return _partition_log_entries(entries)

    df_clauses: List[str] = []
    if include_audit:
        df_clauses.append(_dialogflow_audit_log_filter(df_project_id, session_id))
    if include_incoming_call:
        df_clauses.append(_incoming_call_log_filter(df_project_id, session_id))
    if df_clauses:
        df_filter = _combine_log_filters(df_clauses, start_time=start_time, end_time=end_time)
        df_entries = _query_logging_entries(session, df_project_id, df_filter, max_pages=10)
        audit_entries, incoming_call_entries, _ = _partition_log_entries(df_entries)

    if include_ces_responses:
        ces_filter = _combine_log_filters(
            [_ces_response_log_filter(ces_project_id, session_id)],
            start_time=start_time,
            end_time=end_time,
        )
        ces_entries = _query_logging_entries(session, ces_project_id, ces_filter, max_pages=5)
        _, _, ces_response_entries = _partition_log_entries(ces_entries)

    return audit_entries, incoming_call_entries, ces_response_entries


def _to_otlp_any_value(val: Any) -> AnyValue:
    """Converts a primitive or nested structured value into an OTLP AnyValue protobuf message."""
    if val is None:
        return AnyValue()
    if isinstance(val, bool):
        return AnyValue(bool_value=val)
    if isinstance(val, int):
        return AnyValue(int_value=val)
    if isinstance(val, float) and math.isfinite(val):
        return AnyValue(double_value=val)
    if isinstance(val, (list, tuple)):
        return AnyValue(array_value=ArrayValue(values=[_to_otlp_any_value(v) for v in val]))
    if isinstance(val, dict):
        return AnyValue(
            kvlist_value=KeyValueList(
                values=[KeyValue(key=str(k), value=_to_otlp_any_value(v)) for k, v in val.items()]
            )
        )
    return AnyValue(string_value=truncate_str(str(val), MAX_ATTRIBUTE_STRING_BYTES))


def _to_otlp_key_value(key: str, val: Any) -> KeyValue:
    """Converts an attribute key/value pair into an OTLP KeyValue protobuf message."""
    return KeyValue(key=str(key), value=_to_otlp_any_value(val))


def _to_otlp_protobuf_span(span_dict: Dict[str, Any]) -> Span:
    """Converts a normalized span dictionary into an opentelemetry.proto.trace.v1.Span protobuf."""
    attrs = [
        _to_otlp_key_value(k, v)
        for k, v in (span_dict.get("attributes") or {}).items()
        if v is not None
    ]

    span_kwargs: Dict[str, Any] = {
        "trace_id": bytes.fromhex(extract_trace_id_from_span(span_dict)),
        "span_id": bytes.fromhex(span_dict["span_id"]),
        "name": truncate_str(span_dict["display_name"], MAX_DISPLAY_NAME_BYTES),
        "kind": int(span_dict.get("kind") or OTLP_SPAN_KIND_INTERNAL),
        "start_time_unix_nano": datetime_to_unix_nano(span_dict["start_time"]),
        "end_time_unix_nano": datetime_to_unix_nano(span_dict["end_time"]),
        "attributes": attrs,
    }
    parent_span_id = span_dict.get("parent_span_id")
    if parent_span_id:
        span_kwargs["parent_span_id"] = bytes.fromhex(parent_span_id)

    status_obj = span_dict.get("status")
    if isinstance(status_obj, dict) and status_obj.get("code"):
        span_kwargs["status"] = Status(
            code=Status.STATUS_CODE_ERROR,
            message=truncate_str(str(status_obj.get("message", "")), MAX_STATUS_MESSAGE_BYTES),
        )
    return Span(**span_kwargs)


def _build_otlp_protobuf_request(
    spans: List[Dict[str, Any]],
    resource_attributes: Dict[str, Any],
    scope_name: str = "ces-tracer",
) -> ExportTraceServiceRequest:
    """Builds an OTLP ExportTraceServiceRequest protobuf from normalized span dicts."""
    res_attrs = [
        _to_otlp_key_value(k, v)
        for k, v in resource_attributes.items()
        if v is not None and v != ""
    ]
    pb_spans = [_to_otlp_protobuf_span(s) for s in spans]
    return ExportTraceServiceRequest(
        resource_spans=[
            ResourceSpans(
                resource=Resource(attributes=res_attrs),
                scope_spans=[
                    ScopeSpans(
                        scope=InstrumentationScope(name=scope_name),
                        spans=pb_spans,
                    )
                ],
            )
        ]
    )


class TransientLookupError(Exception):
    """Raised when a project number lookup fails for a reason that may succeed on retry."""


def normalize_project_id(session: AuthorizedSession, project: str) -> Optional[str]:
    """Returns the project ID for a project ID or project number.

    CES app references in a ConversationProfile's automatedAgentConfig.agent may use either
    form (projects/<id>/... or projects/<number>/...). The CES API accepts both, but Cloud
    Logging logName filters and Cloud Trace require the project ID, so numbers are resolved
    via the Cloud Resource Manager API (resourcemanager.projects.get) and cached.

    Returns None when the number can't be resolved permanently (403/404), and raises
    TransientLookupError on errors that may succeed on retry.
    """
    if not project or not project.isdigit():
        return project
    if project in _project_id_cache:
        return _project_id_cache[project]

    url = f"https://cloudresourcemanager.googleapis.com/v3/projects/{project}"
    try:
        resp = session.get(url, timeout=10)
    except Exception as e:
        raise TransientLookupError(f"Error resolving project number {project}: {e}") from e
    if resp.status_code == 200:
        project_id = (resp.json() or {}).get("projectId")
        if project_id:
            _project_id_cache[project] = project_id
            logger.info(f"Resolved project number {project} to project ID {project_id}.")
            return project_id
        logger.error(f"Cloud Resource Manager response for project {project} has no projectId.")
        return None
    if resp.status_code in (403, 404):
        logger.error(
            f"Cannot resolve project number {project} to a project ID "
            f"(Cloud Resource Manager returned {resp.status_code}): {resp.text}"
        )
        return None
    raise TransientLookupError(
        f"Cloud Resource Manager returned status {resp.status_code} resolving project number {project}: {resp.text}"
    )


def trace_exists(
    session: AuthorizedSession, project_id: str, trace_id: str, session_id: str
) -> bool:
    """Returns True if Cloud Trace already holds the root span for this conversation.

    Best-effort idempotency guard against Pub/Sub redeliveries. Cloud Trace writes take a
    few seconds to become readable, so near-simultaneous duplicates can still slip through.
    Fails open (returns False) on lookup errors so that traces are never silently dropped.
    """
    url = f"https://cloudtrace.googleapis.com/v1/projects/{project_id}/traces/{trace_id}"
    try:
        resp = session.get(url, timeout=10)
    except Exception as e:
        logger.warning(f"Error checking for existing trace {trace_id} in project {project_id}: {e}")
        return False
    if resp.status_code == 404:
        return False
    if resp.status_code != 200:
        logger.warning(
            f"Cloud Trace API returned status {resp.status_code} checking trace {trace_id}: {resp.text}"
        )
        return False
    try:
        spans = resp.json().get("spans") or []
    except Exception:
        return False
    root_name = f"Conversation: {session_id}"
    root_span_id_hex = hash_to_span_id(session_id)
    root_span_id_dec = str(int(root_span_id_hex, 16))
    return any(
        isinstance(span, dict)
        and (
            str(span.get("name", "")).startswith(root_name)
            or str(span.get("spanId", "")) in (root_span_id_hex, root_span_id_dec)
        )
        for span in spans
    )


def _log_otlp_partial_success(resp: Any, protocol: str, endpoint: str) -> None:
    """Logs a warning if an HTTP 2xx OTLP response reports rejected spans."""
    content = getattr(resp, "content", b"")
    if not content:
        return
    try:
        if protocol == "http/json":
            body = resp.json()
            partial = body.get("partialSuccess") if isinstance(body, dict) else None
            if isinstance(partial, dict) and (partial.get("rejectedSpans") or partial.get("errorMessage")):
                logger.warning(
                    f"OTLP endpoint {endpoint} reported partialSuccess: {partial}"
                )
        else:
            pb_resp = ExportTraceServiceResponse()
            pb_resp.ParseFromString(content)
            if pb_resp.HasField("partial_success"):
                rejected = pb_resp.partial_success.rejected_spans
                err_msg = pb_resp.partial_success.error_message
                if rejected or err_msg:
                    logger.warning(
                        f"OTLP endpoint {endpoint} reported partial_success: "
                        f"rejected_spans={rejected}, error_message={err_msg!r}"
                    )
    except Exception:
        # Ignore unparseable/empty 2xx response bodies (common across OTLP collectors).
        pass


def write_trace_spans(
    project_id: str,
    spans: List[Dict[str, Any]],
    extra_resource_attributes: Optional[Dict[str, Any]] = None,
) -> bool:
    """Exports a batch of spans over OTLP/HTTP (protobuf or JSON).

    Defaults to Google Cloud Telemetry API (https://telemetry.googleapis.com/v1/traces)
    authenticated with Google ADC. When OTEL_EXPORTER_OTLP_TRACES_ENDPOINT or
    OTEL_EXPORTER_OTLP_ENDPOINT targets a custom collector (e.g., an unauthenticated
    OTel Collector inside a customer VPC), sends spans over a plain HTTP session without
    attaching Google credentials, honoring OTEL_EXPORTER_OTLP_INSECURE for self-signed TLS.
    """
    endpoint = resolve_otlp_traces_endpoint()
    protocol = OTEL_EXPORTER_OTLP_PROTOCOL
    if protocol not in ("http/protobuf", "http/json"):
        raise OtlpPermanentError(
            f"Unsupported OTEL_EXPORTER_OTLP_PROTOCOL '{protocol}'; expected 'http/protobuf' or 'http/json'."
        )

    is_gcp = is_gcp_telemetry_endpoint(endpoint)
    resource_attributes: Dict[str, Any] = {"service.name": OTEL_SERVICE_NAME}
    if project_id:
        resource_attributes["gcp.project_id"] = project_id
    if isinstance(extra_resource_attributes, dict):
        for k, v in extra_resource_attributes.items():
            if v is not None and v != "":
                resource_attributes[k] = v

    if protocol == "http/json":
        payload_dict = build_otlp_export_trace_request_json(
            spans, resource_attributes=resource_attributes
        )
        body_bytes = json.dumps(payload_dict, separators=(",", ":")).encode("utf-8")
        headers = {"Content-Type": "application/json"}
    else:
        request_pb = _build_otlp_protobuf_request(
            spans, resource_attributes=resource_attributes
        )
        body_bytes = request_pb.SerializeToString()
        headers = {"Content-Type": "application/x-protobuf"}

    if is_gcp:
        http_session, _ = get_authorized_session()
        if http_session is None:
            logger.error("Google Cloud credentials unavailable for Telemetry API OTLP export.")
            return False
        verify = True
    else:
        http_session = get_otlp_session()
        verify = not OTEL_EXPORTER_OTLP_INSECURE

    try:
        resp = http_session.post(
            endpoint,
            data=body_bytes,
            headers=headers,
            timeout=30,
            verify=verify,
        )
    except Exception as e:
        raise OtlpRetryableError(f"Network error sending OTLP traces to {endpoint}: {e}") from e

    status_code = getattr(resp, "status_code", 0)
    if 200 <= status_code < 300:
        _log_otlp_partial_success(resp, protocol, endpoint)
        return True

    resp_text = truncate_str(str(getattr(resp, "text", "") or ""), 512)
    msg = f"OTLP endpoint {endpoint} returned HTTP {status_code}: {resp_text}"
    if status_code in (400, 413, 422):
        raise OtlpPermanentError(msg)
    raise OtlpRetryableError(msg)


def _ensure_trigger_entry(
    audit_entries: List[Dict[str, Any]], trigger_entry: Any
) -> List[Dict[str, Any]]:
    """Appends the triggering CompleteConversation audit log entry if not already present."""
    if isinstance(trigger_entry, dict):
        trigger_insert_id = trigger_entry.get("insertId")
        existing_ids = {e.get("insertId") for e in audit_entries if isinstance(e, dict)}
        if not trigger_insert_id or trigger_insert_id not in existing_ids:
            audit_entries.append(trigger_entry)
    return audit_entries


@app.route("/", methods=["POST"])
def handle_event():
    """Handles Eventarc Audit Log CloudEvents, Pub/Sub push messages, or direct JSON trace requests."""
    payload = request.get_json(silent=True) or {}

    event_info = extract_complete_conversation_event(payload)
    if not event_info:
        logger.warning(f"Received malformed or unrecognized event payload: {payload}")
        return "Malformed or unrecognized event payload", 400

    method_name = event_info.get("method_name", "")
    if method_name != "direct_invocation" and not method_name.endswith("CompleteConversation"):
        logger.info(f"Skipping non-CompleteConversation audit event: {method_name}")
        return f"Ignored audit event for method {method_name}", 200

    session_id = event_info["session_id"]
    force = method_name == "direct_invocation" and bool(payload.get("force"))
    session, default_proj = get_authorized_session()
    if session is None:
        logger.error("Google Cloud credentials unavailable; cannot query CES or Cloud Logging.")
        return "Internal authentication error", 500

    df_project_id = event_info.get("df_project_id") or PROJECT_ID or default_proj
    if not df_project_id:
        logger.error(f"Project ID could not be determined for session {session_id}")
        return "Missing project_id", 400
    event_info["df_project_id"] = df_project_id

    request_started_at = time.monotonic()

    # Fast-path: resolve target CES app directly when conversation_profile or explicit CES app is known.
    # Only query Dialogflow audit logs up front as a fallback when both are missing from the event.
    needs_profile_lookup = not event_info.get("conversation_profile") and not (
        event_info.get("ces_location") and event_info.get("ces_app_id")
    )
    audit_entries: List[Dict[str, Any]] = []
    audit_fetched_early = False
    slept_for_logging_delay = False

    if needs_profile_lookup and INCLUDE_CLOUD_LOGS:
        if INITIAL_DELAY_SECONDS > 0:
            time.sleep(INITIAL_DELAY_SECONDS)
            slept_for_logging_delay = True
        early_start, early_end = _compute_log_time_window(event_info)
        logger.info(
            f"ConversationProfile missing from event for session {session_id}; "
            f"fetching Dialogflow audit logs in project {df_project_id}..."
        )
        try:
            audit_entries = fetch_dialogflow_logs(
                session,
                df_project_id,
                session_id,
                start_time=early_start,
                end_time=early_end,
            )
        except CloudLoggingRetryableError as e:
            retry_status = 429 if e.status_code == 429 else 503
            logger.warning(
                f"Deferring session {session_id} for Pub/Sub retry (HTTP {retry_status}): {e}"
            )
            return f"Transient error querying Cloud Logging: {e}", retry_status
        _ensure_trigger_entry(audit_entries, event_info.get("audit_log_entry"))
        audit_fetched_early = True

    # Resolve target CES App (dynamic ConversationProfile lookup or static APP_CONFIGS)
    target = resolve_ces_target(
        session,
        event_info,
        audit_entries=audit_entries if audit_fetched_early else None,
    )
    if not target.get("is_ces"):
        reason = target.get("reason", "Not a CES conversation")
        logger.info(f"Skipping session {session_id}: {reason}")
        return f"Skipped non-CES conversation: {reason}", 200

    ces_location = target["ces_location"]
    ces_app_id = target["ces_app_id"]

    # CES app references may use project numbers; Logging and Trace need project IDs.
    try:
        ces_project_id = normalize_project_id(session, target["ces_project_id"])
        trace_project_id = normalize_project_id(session, target["trace_project_id"])
    except TransientLookupError as e:
        logger.error(f"Transient error resolving project IDs for session {session_id}: {e}")
        return f"Transient error resolving project IDs: {e}", 500
    if not ces_project_id or not trace_project_id:
        logger.error(
            f"Could not resolve project IDs for session {session_id} "
            f"(ces_project={target['ces_project_id']}, trace_project={target['trace_project_id']}). "
            f"Acknowledging message to prevent infinite retry loop."
        )
        return f"Unresolvable project number for conversation {session_id}", 200

    logger.info(
        f"Resolved CES App for session {session_id}: "
        f"project={ces_project_id}, location={ces_location}, app={ces_app_id}, trace_project={trace_project_id}"
    )

    trace_id = hash_to_trace_id(session_id)
    otlp_endpoint = resolve_otlp_traces_endpoint()
    if (
        SKIP_IF_TRACE_EXISTS
        and not force
        and is_gcp_telemetry_endpoint(otlp_endpoint)
        and trace_exists(session, trace_project_id, trace_id, session_id)
    ):
        logger.info(
            f"Skipping session {session_id}: trace {trace_id} already exists in project {trace_project_id}."
        )
        return f"Trace {trace_id} already exists for conversation {session_id}", 200

    # Fetch Conversation from CES API
    conv = fetch_ces_conversation(
        session,
        project_id=ces_project_id,
        location=ces_location,
        app_id=ces_app_id,
        session_id=session_id,
    )
    if not conv:
        logger.warning(
            f"Could not fetch CES conversation {session_id} from app {ces_app_id}; skipping."
        )
        return f"CES conversation {session_id} not found", 200

    turns = conv.get("turns")
    if not isinstance(turns, list) or len(turns) == 0:
        logger.info(f"No turns found in CES conversation {session_id}. Nothing to trace.")
        return f"No turns in CES conversation {session_id}", 200

    # Fetch cached agent ID/URI -> displayName map (fail-open, uses existing roles/ces.viewer)
    agent_display_names = fetch_ces_agent_display_names(
        session, ces_project_id, ces_location, ces_app_id
    )

    if INCLUDE_CLOUD_LOGS:
        # Wait any remaining INITIAL_DELAY_SECONDS before querying Cloud Logging so final entries are indexed
        if not slept_for_logging_delay and INITIAL_DELAY_SECONDS > 0:
            remaining_delay = INITIAL_DELAY_SECONDS - (time.monotonic() - request_started_at)
            if remaining_delay > 0:
                time.sleep(remaining_delay)
            slept_for_logging_delay = True

        log_start_time, log_end_time = _compute_log_time_window(event_info, conv=conv)
        logger.info(
            f"Fetching Cloud Logging entries for session {session_id} "
            f"(df_project={df_project_id}, ces_project={ces_project_id})..."
        )
        try:
            fetched_audit_entries, incoming_call_entries, ces_response_entries = fetch_conversation_logs(
                session,
                df_project_id=df_project_id,
                ces_project_id=ces_project_id,
                session_id=session_id,
                include_audit=not audit_fetched_early,
                include_incoming_call=True,
                include_ces_responses=True,
                start_time=log_start_time,
                end_time=log_end_time,
            )
        except CloudLoggingRetryableError as e:
            retry_status = 429 if e.status_code == 429 else 503
            logger.warning(
                f"Deferring session {session_id} for Pub/Sub retry (HTTP {retry_status}): {e}"
            )
            return f"Transient error querying Cloud Logging: {e}", retry_status
        if not audit_fetched_early:
            audit_entries = _ensure_trigger_entry(
                fetched_audit_entries, event_info.get("audit_log_entry")
            )
    else:
        audit_entries = _ensure_trigger_entry([], event_info.get("audit_log_entry"))
        incoming_call_entries = []
        ces_response_entries = []

    logger.info(
        f"Session {session_id}: fetched {len(turns)} turn(s), "
        f"{len(audit_entries)} audit log(s), "
        f"{len(incoming_call_entries)} incoming_call log(s), "
        f"{len(ces_response_entries)} CES response log(s)."
    )

    extra_root_attrs: Dict[str, Any] = {
        "ces.project_id": ces_project_id,
        "ces.location": ces_location,
        "ces.app_id": ces_app_id,
    }
    if target.get("conversation_profile"):
        extra_root_attrs["dialogflow.conversation_profile"] = target["conversation_profile"]

    capture_content = resolve_capture_content(
        REDACT_PII, OTEL_INSTRUMENTATION_GENAI_CAPTURE_CONTENT
    )
    spans = convert_to_trace_spans(
        conv=conv,
        log_entries=audit_entries,
        incoming_call_entries=incoming_call_entries,
        ces_response_entries=ces_response_entries,
        project_id=trace_project_id,
        session_id=session_id,
        redact_pii=REDACT_PII,
        extra_root_attributes=extra_root_attrs,
        capture_content=capture_content,
        use_otel_span_names=OTEL_GENAI_SPAN_NAMES,
        session_variable_attributes=SESSION_VARIABLE_ATTRIBUTES,
        agent_display_names=agent_display_names,
    )
    resource_attrs = build_otlp_resource_attributes(
        conv=conv,
        service_name=OTEL_SERVICE_NAME,
        project_id=trace_project_id,
        ces_project_id=ces_project_id,
        ces_location=ces_location,
        ces_app_id=ces_app_id,
        agent_display_names=agent_display_names,
    )

    logger.info(
        f"Exporting {len(spans)} OTLP spans for session {session_id} (trace_id={trace_id}) "
        f"to {otlp_endpoint} (project={trace_project_id})..."
    )

    try:
        ok = write_trace_spans(
            trace_project_id, spans, extra_resource_attributes=resource_attrs
        )
        if not ok:
            return "Failed to initialize OTLP exporter", 500
    except OtlpPermanentError as e:
        # A 400/413/422 from the OTLP endpoint is permanent for this payload; returning 5xx
        # would make Pub/Sub redeliver the same event until message retention expires.
        logger.error(
            f"Non-retryable OTLP export error for session {session_id} (endpoint={otlp_endpoint}): "
            f"{e}. Acknowledging message to prevent infinite retry loop."
        )
        return f"Non-retryable error exporting traces via OTLP: {e}", 200
    except Exception as e:
        logger.error(
            f"Failed exporting OTLP spans for session {session_id} to {otlp_endpoint}: {e}"
        )
        return f"Failed exporting traces via OTLP: {e}", 500

    logger.info(
        f"Successfully ingested trace {trace_id} ({len(spans)} spans) for conversation {session_id}."
    )
    return (
        json.dumps(
            {
                "status": "ok",
                "session_id": session_id,
                "trace_id": trace_id,
                "trace_project_id": trace_project_id,
                "span_count": len(spans),
            }
        ),
        200,
    )


if __name__ == "__main__":
    port = int(os.getenv("PORT", 8080))
    app.run(host="0.0.0.0", port=port)
