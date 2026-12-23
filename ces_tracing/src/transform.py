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

"""Transformation logic for converting CES conversations and logs into OTLP trace spans."""

import base64
from datetime import datetime, timedelta, timezone
import hashlib
import json
import logging
import math
import re
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urlparse

logger = logging.getLogger("ces_tracer_transform")

# OTLP string truncation limits (well within Google Telemetry API 64 KiB attribute / 1 KiB name caps)
MAX_DISPLAY_NAME_BYTES = 1024
MAX_ATTRIBUTE_STRING_BYTES = 16384
MAX_STATUS_MESSAGE_BYTES = 4096
MAX_ANY_VALUE_DEPTH = 10
MAX_ANY_VALUE_ITEMS = 200

# OTLP SpanKind and StatusCode enum values (opentelemetry.proto.trace.v1)
OTLP_SPAN_KIND_INTERNAL = 1
OTLP_SPAN_KIND_CLIENT = 3
OTLP_STATUS_CODE_ERROR = 2

_UNIX_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)
_SPAN_NAME_TRACE_ID_RE = re.compile(r"/traces/(?P<trace_id>[0-9a-f]{32})/spans/")

# Canonical google.rpc.Code enum values (kept inline so transform.py has no external dependencies).
GRPC_STATUS_CODES = {
    "OK": 0,
    "CANCELLED": 1,
    "UNKNOWN": 2,
    "INVALID_ARGUMENT": 3,
    "DEADLINE_EXCEEDED": 4,
    "NOT_FOUND": 5,
    "ALREADY_EXISTS": 6,
    "PERMISSION_DENIED": 7,
    "RESOURCE_EXHAUSTED": 8,
    "FAILED_PRECONDITION": 9,
    "ABORTED": 10,
    "OUT_OF_RANGE": 11,
    "UNIMPLEMENTED": 12,
    "INTERNAL": 13,
    "UNAVAILABLE": 14,
    "DATA_LOSS": 15,
    "UNAUTHENTICATED": 16,
}
GRPC_STATUS_NAMES = {code: name for name, code in GRPC_STATUS_CODES.items()}

# Mapping from CES tool 'type' values to OTel GenAI gen_ai.tool.type values.
CES_TOOL_TYPE_TO_GEN_AI = {
    "PythonFunctionTool": "function",
    "EndSessionTool": "function",
    "TransferToAgentTool": "function",
    "ClientFunctionTool": "function",
    "FunctionTool": "function",
    "OpenApiTool": "extension",
    "McpTool": "extension",
    "ConnectorTool": "extension",
    "GoogleSearchTool": "extension",
    "SystemTool": "extension",
    "DataStoreTool": "datastore",
    "DatastoreTool": "datastore",
    "VertexSearchTool": "datastore",
}

# Raw CES span attribute keys replaced by standard OTel GenAI / HTTP semantic convention attributes.
# CES-specific keys with no 1:1 OTel equivalent (such as 'type', 'stdout', 'stage', 'description',
# 'barge-in', 'audio duration (ms)', 'time to first audio (ms)', 'error', 'errorCode') are kept.
CES_REPLACED_ATTRIBUTE_KEYS = {
    "LLM": {
        "model",
        "agent",
        "input token count",
        "output token count",
        "cached token count",
        "thought token count",
        "time to first chunk (ms)",
    },
    "Tool": {
        "name",
        "agent",
        "tool call id",
        "request uri",
        "args",
        "response",
    },
    "Async Tool": {
        "name",
        "agent",
        "tool call id",
        "request uri",
        "args",
        "response",
    },
    "Callback": {
        "agent",
    },
    "TTS": {
        "model",
        "agent",
        "input token count",
        "output token count",
        "tts input token count",
        "tts output token count",
        "time to first chunk (ms)",
        "time to first audio (ms)",
    },
}

GEN_AI_PROVIDER_NAME = "gcp.gen_ai"

# Sensitive attribute keys redacted when redact_pii=True
PII_ATTRIBUTE_KEYS = {
    "user_input",
    "input",
    "output",
    "text",
    "transcript",
    "utterance",
    "phone_number",
    "first_name",
    "last_name",
    "name",
    "email",
    "request_body",
    "response_body",
}

# Top-level CES span attributes that identify the span and are never redacted, even though the
# key is in PII_ATTRIBUTE_KEYS. A span's own 'name' attribute is the tool name; a top-level
# 'name' key inside a tool's args or response (e.g. the user's name) is still redacted.
SPAN_IDENTITY_ATTRIBUTE_KEYS = {"name"}

# CES span name -> non-PII attribute appended in parentheses to Cloud Trace display names
# (e.g. "Callback (BeforeModel)", "OpenApiTool (fetch_customer_profile)", "LLM (root_agent)").
CES_DISPLAY_NAME_DETAIL_KEYS = {
    "Callback": "stage",
    "Tool": "name",
    "Async Tool": "name",
    "LLM": "agent",
}

CONVERSATION_RESOURCE_RE = re.compile(
    r"^projects/(?P<project_id>[^/]+)(?:/locations/(?P<location>[^/]+))?/conversations/(?P<session_id>[^/]+)$"
)

CES_APP_RESOURCE_RE = re.compile(
    r"^projects/(?P<project_id>[^/]+)/locations/(?P<location>[^/]+)/apps/(?P<app_id>[^/]+)(?:/.*)?$"
)


def hash_to_trace_id(session_id: str) -> str:
    """Computes a 32-character hex Cloud Trace ID from the session ID using MD5.

    Must use MD5 to maintain W3C traceparent compatibility with downstream CES tools.
    """
    return hashlib.md5(session_id.encode("utf-8")).hexdigest()


def hash_to_span_id(value: str) -> str:
    """Computes a 16-character hex Cloud Trace Span ID (64-bit) using SHA-256."""
    return hashlib.sha256(value.encode("utf-8")).hexdigest()[:16]


def get_span_id(ces_span: Dict[str, Any], parent_span_id: str, call_number: int = 1) -> str:
    """Determines the deterministic 16-hex-char Span ID for a CES span.

    Priority:
    1. If attributes['tool call id'] is a non-empty string, hash it directly with SHA-256[:16].
       This matches the W3C traceparent parent-id emitted by CES Python tools when invoking
       downstream HTTP services.
    2. If span name is 'Tool' and attributes['name'] is a non-empty string, hash
       '{parent_span_id}/{tool_name}/{call_number}', where call_number is 1 for the first call of
       that tool under the same parent, 2 for the second, and so on (in start-time order).
    3. Fallback to hashing '{parent_span_id}/{span.name}/{span.startTime}'.
    """
    attrs = ces_span.get("attributes")
    if isinstance(attrs, dict):
        tool_call_id = attrs.get("tool call id")
        if isinstance(tool_call_id, str) and tool_call_id:
            return hash_to_span_id(tool_call_id)

        tool_name = _child_tool_name(ces_span)
        if tool_name:
            return hash_to_span_id(f"{parent_span_id}/{tool_name}/{call_number}")

    span_name = ces_span.get("name", "")
    start_time = ces_span.get("startTime", "")
    return hash_to_span_id(f"{parent_span_id}/{span_name}/{start_time}")


def _child_tool_name(ces_span: Dict[str, Any]) -> Optional[str]:
    """Returns the tool name if the span's ID is derived from '{parent}/{tool_name}/{n}' (priority 2)."""
    attrs = ces_span.get("attributes")
    if not isinstance(attrs, dict) or ces_span.get("name") != "Tool":
        return None
    tool_call_id = attrs.get("tool call id")
    if isinstance(tool_call_id, str) and tool_call_id:
        return None
    tool_name = attrs.get("name")
    return tool_name if isinstance(tool_name, str) and tool_name else None


def tool_call_numbers(ces_spans: List[Dict[str, Any]]) -> Dict[int, int]:
    """Numbers sibling calls of the same tool 1, 2, 3, ... in start-time order.

    Returns id(ces_span) -> call number for spans whose ID uses get_span_id priority 2.
    """
    tool_spans = [s for s in ces_spans if isinstance(s, dict) and _child_tool_name(s)]
    numbers: Dict[int, int] = {}
    counts: Dict[str, int] = {}
    for span in sorted(tool_spans, key=lambda s: str(s.get("startTime", ""))):
        name = _child_tool_name(span)
        counts[name] = counts.get(name, 0) + 1
        numbers[id(span)] = counts[name]
    return numbers


TRACEPARENT_RE = re.compile(
    r"\b00-(?P<trace_id>[0-9a-f]{32})-(?P<span_id>[0-9a-f]{16})-[0-9a-f]{2}\b"
)
# Hint line a CXAS Python tool or callback prints for each child tool call it makes, e.g.
# "traceparent tool=mcp_get_weather_ew1_get_weather 00-<trace_id>-<span_id>-01".
TRACEPARENT_HINT_RE = re.compile(
    r"traceparent tool=(?P<tool>\S+) 00-(?P<trace_id>[0-9a-f]{32})-(?P<span_id>[0-9a-f]{16})-[0-9a-f]{2}\b"
)


def parse_traceparent_hints(ces_span: Optional[Dict[str, Any]], trace_id: str) -> Dict[str, List[str]]:
    """Returns tool name -> span IDs (in call order) from 'traceparent tool=...' lines in a span's stdout.

    Only traceparents for the given trace are returned.
    """
    hints: Dict[str, List[str]] = {}
    attrs = ces_span.get("attributes") if isinstance(ces_span, dict) else None
    stdout = attrs.get("stdout") if isinstance(attrs, dict) else None
    if isinstance(stdout, str):
        for m in TRACEPARENT_HINT_RE.finditer(stdout):
            if m.group("trace_id") == trace_id:
                hints.setdefault(m.group("tool"), []).append(m.group("span_id"))
    return hints


def propagated_span_id(
    ces_span: Dict[str, Any], trace_id: str, hints: Dict[str, List[str]], call_number: int
) -> Optional[str]:
    """Returns the span ID CXAS actually propagated downstream for a child tool span, if known.

    1. OpenAPI tools: a 'traceparent' argument (declared 'in: header') is recorded by CES in
       attributes['args'].
    2. Any tool (needed for MCP, whose custom headers are not recorded): the call_number-th
       'traceparent tool=<name> ...' hint printed by the calling Python tool or callback.
    The traceparent's trace ID must match this conversation's trace ID.
    """
    attrs = ces_span.get("attributes")
    if not isinstance(attrs, dict) or ces_span.get("name") != "Tool":
        return None
    args = attrs.get("args")
    if isinstance(args, dict) and isinstance(args.get("traceparent"), str):
        m = TRACEPARENT_RE.search(args["traceparent"])
        if m and m.group("trace_id") == trace_id:
            return m.group("span_id")
    tool_name = attrs.get("name")
    sent = hints.get(tool_name) if isinstance(tool_name, str) else None
    if sent and 0 < call_number <= len(sent):
        return sent[call_number - 1]
    return None


ASYNC_TOOL_SPAN_NAME = "Async Tool"
# Max clock skew between the end of an async tool's "scheduled" span and the start of its
# "completed" span (observed deltas are within +/- 1ms; allow some slack).
ASYNC_PAIRING_TOLERANCE = timedelta(milliseconds=50)


def _is_pending_async_span(ces_span: Dict[str, Any]) -> bool:
    """Returns True for the 'scheduled' span CES records when an async tool is started."""
    attrs = ces_span.get("attributes")
    if not isinstance(attrs, dict):
        return False
    response = attrs.get("response")
    return isinstance(response, dict) and response.get("result") == "pending"


def _iter_spans(span: Any):
    """Yields a CES span and all of its descendants."""
    if not isinstance(span, dict):
        return
    yield span
    for child in span.get("childSpans") or []:
        yield from _iter_spans(child)


def pair_async_tool_spans(
    turns: List[Dict[str, Any]]
) -> List[Tuple[Dict[str, Any], Dict[str, Any]]]:
    """Pairs each completed 'Async Tool' span with the 'scheduled' span that started it.

    CES records an async tool twice: a ~0ms 'scheduled' span (response {"result": "pending"})
    in the turn that started it, and a 'completed' span (the background run, starting where the
    scheduled span ends) in a later turn. Pairing uses:
    1. the shared 'tool call id' (LLM-started async tools), else
    2. the same tool name, choosing the latest unpaired scheduled span that started no later
       than the completed span (callback-started async tools, where CES only sets a tool call
       id on the completed span).

    Returns a list of (completed_span, scheduled_span) pairs.
    """
    scheduled: List[Tuple[Dict[str, Any], int]] = []
    completed: List[Tuple[Dict[str, Any], int]] = []
    for turn_idx, turn in enumerate(turns):
        if not isinstance(turn, dict):
            continue
        for span in _iter_spans(turn.get("rootSpan")):
            if span.get("name") != ASYNC_TOOL_SPAN_NAME:
                continue
            (scheduled if _is_pending_async_span(span) else completed).append((span, turn_idx))

    def attrs_of(span: Dict[str, Any]) -> Dict[str, Any]:
        return span.get("attributes") if isinstance(span.get("attributes"), dict) else {}

    pairs: List[Tuple[Dict[str, Any], Dict[str, Any]]] = []
    used: set = set()
    for done, done_turn in completed:
        done_attrs = attrs_of(done)
        done_tcid = done_attrs.get("tool call id")
        done_start = parse_time(done.get("startTime"))
        match = None
        if isinstance(done_tcid, str) and done_tcid:
            for sched, _ in scheduled:
                if id(sched) not in used and attrs_of(sched).get("tool call id") == done_tcid:
                    match = sched
                    break
        if match is None and done_start is not None:
            best_start = None
            for sched, sched_turn in scheduled:
                if id(sched) in used or sched_turn > done_turn:
                    continue
                sched_attrs = attrs_of(sched)
                if sched_attrs.get("name") != done_attrs.get("name"):
                    continue
                sched_tcid = sched_attrs.get("tool call id")
                if isinstance(sched_tcid, str) and sched_tcid and sched_tcid != done_tcid:
                    continue
                sched_start = parse_time(sched.get("startTime"))
                if sched_start is None or sched_start > done_start + ASYNC_PAIRING_TOLERANCE:
                    continue
                if best_start is None or sched_start > best_start:
                    match, best_start = sched, sched_start
        if match is not None:
            used.add(id(match))
            pairs.append((done, match))
    return pairs


def async_span_id_overrides(
    pairs: List[Tuple[Dict[str, Any], Dict[str, Any]]]
) -> Dict[int, str]:
    """Gives a scheduled span that shares its 'tool call id' with its completed span a distinct ID.

    The completed span (the actual run) keeps SHA256(tool_call_id) so downstream calls made by the
    async tool with a traceparent derived from context.function_call_id attach to it; the
    scheduled span gets SHA256('{tool_call_id}/scheduled'). Keyed by id(scheduled_span).
    """
    overrides: Dict[int, str] = {}
    for done, sched in pairs:
        done_attrs = done.get("attributes") if isinstance(done.get("attributes"), dict) else {}
        sched_attrs = sched.get("attributes") if isinstance(sched.get("attributes"), dict) else {}
        tcid = sched_attrs.get("tool call id")
        if isinstance(tcid, str) and tcid and tcid == done_attrs.get("tool call id"):
            overrides[id(sched)] = hash_to_span_id(f"{tcid}/scheduled")
    return overrides


def parse_conversation_resource(resource_name: str) -> Optional[Dict[str, str]]:
    """Parses a Dialogflow Conversation resource name into project_id, location, and session_id."""
    if not resource_name or not isinstance(resource_name, str):
        return None
    match = CONVERSATION_RESOURCE_RE.match(resource_name.strip())
    if not match:
        return None
    return {
        "project_id": match.group("project_id"),
        "location": match.group("location") or "global",
        "session_id": match.group("session_id"),
    }


def parse_ces_agent_resource(agent_resource: str) -> Optional[Dict[str, str]]:
    """Parses a CES App resource URI from a Dialogflow ConversationProfile automatedAgentConfig.agent.

    Returns a dict with project_id, location, and app_id if the resource points to a CES app
    (projects/*/locations/*/apps/*), or None if it points to a non-CES agent (e.g. Dialogflow CX).
    """
    if not agent_resource or not isinstance(agent_resource, str):
        return None
    match = CES_APP_RESOURCE_RE.match(agent_resource.strip())
    if not match:
        return None
    return {
        "project_id": match.group("project_id"),
        "location": match.group("location"),
        "app_id": match.group("app_id"),
    }


def extract_complete_conversation_event(payload: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """Extracts conversation and audit metadata from an Eventarc CloudEvent, Pub/Sub push message, or direct JSON request."""
    if not isinstance(payload, dict) or not payload:
        return None

    event_data = payload

    # 1. Unwrap Pub/Sub push message envelope if present
    if "message" in payload and isinstance(payload["message"], dict) and "data" in payload["message"]:
        raw_data = payload["message"]["data"]
        if isinstance(raw_data, str):
            try:
                decoded = base64.b64decode(raw_data).decode("utf-8")
                event_data = json.loads(decoded)
            except Exception as e:
                logger.error(f"Failed to decode Pub/Sub message data: {e}")
                return None

    # 2. Unwrap CloudEvent structured data wrapper if present
    if "protoPayload" not in event_data and isinstance(event_data.get("data"), dict):
        event_data = event_data["data"]

    # 3. Direct manual invocation format (e.g., {"session_id": "...", "ces_app_id": "..."})
    if "session_id" in event_data and "protoPayload" not in event_data:
        session_id = str(event_data["session_id"]).strip()
        if not session_id:
            return None
        return {
            "session_id": session_id,
            "df_project_id": event_data.get("df_project_id") or event_data.get("project_id"),
            "df_location": event_data.get("df_location") or event_data.get("location") or "global",
            "conversation_profile": event_data.get("conversation_profile"),
            "ces_project_id": event_data.get("ces_project_id") or event_data.get("project_id"),
            "ces_location": event_data.get("ces_location") or event_data.get("location"),
            "ces_app_id": event_data.get("ces_app_id") or event_data.get("app_id"),
            "trace_project_id": event_data.get("trace_project_id"),
            "method_name": "direct_invocation",
            "audit_log_entry": None,
        }

    # 4. Cloud Audit Log entry format
    proto = event_data.get("protoPayload")
    if not isinstance(proto, dict):
        return None

    method_name = proto.get("methodName", "")
    response_obj = proto.get("response") if isinstance(proto.get("response"), dict) else {}
    request_obj = proto.get("request") if isinstance(proto.get("request"), dict) else {}

    resource_name = (
        proto.get("resourceName")
        or response_obj.get("name")
        or request_obj.get("name")
        or ""
    )

    parsed_conv = parse_conversation_resource(resource_name)
    if not parsed_conv:
        # Try response.name if resourceName was not a full conversation path
        parsed_conv = parse_conversation_resource(response_obj.get("name", ""))
    if not parsed_conv:
        return None

    resource_labels = (
        event_data.get("resource", {}).get("labels", {})
        if isinstance(event_data.get("resource"), dict)
        else {}
    )
    df_project_id = parsed_conv["project_id"] or resource_labels.get("project_id")
    df_location = parsed_conv["location"]
    session_id = parsed_conv["session_id"]

    conversation_profile = response_obj.get("conversationProfile")
    if not conversation_profile and isinstance(request_obj.get("conversation"), dict):
        conversation_profile = request_obj["conversation"].get("conversationProfile")

    return {
        "session_id": session_id,
        "df_project_id": df_project_id,
        "df_location": df_location,
        "conversation_profile": conversation_profile,
        "ces_project_id": None,
        "ces_location": None,
        "ces_app_id": None,
        "trace_project_id": None,
        "method_name": method_name,
        "audit_log_entry": event_data,
    }


def parse_time(ts_str: Optional[str]) -> Optional[datetime]:
    """Parses an ISO-8601 / RFC3339 timestamp string into a timezone-aware UTC datetime."""
    if not ts_str or not isinstance(ts_str, str):
        return None
    try:
        normalized = ts_str.strip()
        if normalized.endswith("Z"):
            normalized = normalized[:-1] + "+00:00"
        # Handle nanosecond precision (more than 6 fractional digits) in Python < 3.11 or edge formats
        if "." in normalized:
            plus_idx = normalized.find("+", normalized.find("."))
            minus_idx = normalized.find("-", normalized.find("."))
            tz_idx = plus_idx if plus_idx != -1 else minus_idx
            if tz_idx != -1:
                frac = normalized[normalized.find(".") + 1 : tz_idx]
                if len(frac) > 6:
                    normalized = (
                        normalized[: normalized.find(".") + 1]
                        + frac[:6]
                        + normalized[tz_idx:]
                    )
        dt = datetime.fromisoformat(normalized)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except Exception as e:
        logger.warning(f"Failed to parse timestamp '{ts_str}': {e}")
        return None


def truncate_str(value: str, max_len: int) -> str:
    """Truncates a string to max_len characters, appending '...' if truncated."""
    if len(value) > max_len:
        return value[: max_len - 3] + "..."
    return value


def truncate_display_name(value: str) -> str:
    """Truncates a span display name to MAX_DISPLAY_NAME_BYTES characters."""
    return truncate_str(value, MAX_DISPLAY_NAME_BYTES)


def resolve_capture_content(
    redact_pii: bool, capture_content_env: Optional[str] = None
) -> bool:
    """Resolves whether GenAI content attributes should be recorded on spans.

    Follows OTEL_INSTRUMENTATION_GENAI_CAPTURE_CONTENT ('NO_CONTENT', 'SPAN_ONLY',
    'EVENT_ONLY', 'SPAN_AND_EVENT') with a PII safety guardrail:
    - When redact_pii=True, content capture is always disabled.
    - When redact_pii=False and capture_content_env is unset/empty, defaults to True (SPAN_ONLY).
    - Unrecognized non-empty values default to False (NO_CONTENT) per OTel spec.
    """
    if redact_pii:
        return False
    normalized = (capture_content_env or "").strip().upper()
    if not normalized:
        return True
    if normalized in ("SPAN_ONLY", "SPAN_AND_EVENT"):
        return True
    return False


NESTED_TOOL_EXECUTION_AGENT_NAME = "ToolExecutionAgent"


def _extract_last_resource_segment(resource_uri: Optional[str]) -> str:
    """Extracts the trailing resource ID/name segment from a GCP resource URI."""
    if not isinstance(resource_uri, str):
        return ""
    stripped = resource_uri.strip().strip("/")
    if not stripped:
        return ""
    return stripped.rsplit("/", 1)[-1]


def _resolve_agent_display_name(
    raw_agent: Any,
    agent_display_names: Optional[Dict[str, str]] = None,
) -> str:
    """Resolves a CES agent display name, agent ID, or resource URI to a human-readable name.

    Ignores CES's internal nested tool execution wrapper agent ('ToolExecutionAgent').
    Matches both full resource URIs and trailing agent IDs in agent_display_names so
    project-number vs project-ID URI differences still resolve to the authoritative displayName.
    """
    if not isinstance(raw_agent, str):
        return ""
    cleaned = raw_agent.strip()
    if not cleaned or cleaned == NESTED_TOOL_EXECUTION_AGENT_NAME:
        return ""

    if isinstance(agent_display_names, dict) and agent_display_names:
        mapped = agent_display_names.get(cleaned)
        if isinstance(mapped, str) and mapped.strip():
            return mapped.strip()
        if "/" in cleaned:
            tail = _extract_last_resource_segment(cleaned)
            if tail:
                mapped_tail = agent_display_names.get(tail)
                if isinstance(mapped_tail, str) and mapped_tail.strip():
                    return mapped_tail.strip()

    if "/" in cleaned:
        return _extract_last_resource_segment(cleaned)
    return cleaned


def _resolve_entry_agent_name(
    conv: Optional[Dict[str, Any]],
    agent_display_names: Optional[Dict[str, str]] = None,
    fallback_app_id: Optional[str] = None,
) -> str:
    """Resolves the human-readable display name for a conversation's entry (main) agent.

    Precedence:
    1. Explicit mapping for conv['entryAgent'] (full URI or trailing agent ID) in agent_display_names.
    2. Earliest turn's first span attributes['agent'] or non-user message role (normalized via
       agent_display_names), because Turn 1 begins on the entry agent and CES records displayName
       there even when entryAgent ends in an opaque UUID.
    3. Trailing segment of conv['entryAgent'], or fallback_app_id if entryAgent is absent.
    """
    entry_agent_uri = ""
    if isinstance(conv, dict):
        raw_entry = conv.get("entryAgent")
        if isinstance(raw_entry, str) and raw_entry.strip():
            entry_agent_uri = raw_entry.strip()

    # 1. Authoritative CES API displayName mapping (when available)
    if entry_agent_uri and isinstance(agent_display_names, dict) and agent_display_names:
        mapped = agent_display_names.get(entry_agent_uri)
        if isinstance(mapped, str) and mapped.strip():
            return mapped.strip()
        tail = _extract_last_resource_segment(entry_agent_uri)
        if tail:
            mapped_tail = agent_display_names.get(tail)
            if isinstance(mapped_tail, str) and mapped_tail.strip():
                return mapped_tail.strip()

    # 2. Earliest turn's active agent display name from CES spans / messages
    if isinstance(conv, dict):
        for turn in conv.get("turns") or []:
            if not isinstance(turn, dict):
                continue
            root_span = turn.get("rootSpan")
            if isinstance(root_span, dict):
                for span in _iter_spans(root_span):
                    attrs = span.get("attributes")
                    if not isinstance(attrs, dict):
                        continue
                    resolved = _resolve_agent_display_name(
                        attrs.get("agent"), agent_display_names
                    )
                    if resolved:
                        return resolved
            for msg in turn.get("messages") or []:
                if not isinstance(msg, dict):
                    continue
                role = str(msg.get("role") or "").strip()
                if role and role.lower() not in ("user", "system", "assistant", "model", "tool"):
                    resolved = _resolve_agent_display_name(role, agent_display_names)
                    if resolved:
                        return resolved

    # 3. Fallback to resource segment of entryAgent or app ID
    if entry_agent_uri:
        return _extract_last_resource_segment(entry_agent_uri)
    if isinstance(fallback_app_id, str) and fallback_app_id.strip():
        return fallback_app_id.strip()
    return ""


def build_otlp_resource_attributes(
    conv: Optional[Dict[str, Any]] = None,
    service_name: str = "ces-tracer",
    project_id: Optional[str] = None,
    ces_project_id: Optional[str] = None,
    ces_location: Optional[str] = None,
    ces_app_id: Optional[str] = None,
    agent_display_names: Optional[Dict[str, str]] = None,
) -> Dict[str, Any]:
    """Builds OTLP Resource attributes including the OTel gen_ai.main_agent entity when available."""
    attrs: Dict[str, Any] = {"service.name": service_name or "ces-tracer"}
    if project_id:
        attrs["gcp.project_id"] = project_id

    main_agent_id = ""
    if isinstance(conv, dict):
        entry_agent = conv.get("entryAgent")
        if isinstance(entry_agent, str) and entry_agent.strip():
            main_agent_id = entry_agent.strip()
        if not main_agent_id:
            parsed_app = parse_ces_agent_resource(str(conv.get("name") or ""))
            if parsed_app:
                main_agent_id = (
                    f"projects/{parsed_app['project_id']}/locations/{parsed_app['location']}"
                    f"/apps/{parsed_app['app_id']}"
                )
    if not main_agent_id and ces_project_id and ces_location and ces_app_id:
        main_agent_id = (
            f"projects/{ces_project_id}/locations/{ces_location}/apps/{ces_app_id}"
        )

    if main_agent_id:
        attrs["gen_ai.main_agent.id"] = main_agent_id
        main_agent_name = _resolve_entry_agent_name(
            conv,
            agent_display_names=agent_display_names,
            fallback_app_id=_extract_last_resource_segment(main_agent_id),
        )
        if main_agent_name:
            attrs["gen_ai.main_agent.name"] = main_agent_name
    return attrs


def _as_int(val: Any) -> Optional[int]:
    """Converts a numeric value (excluding bool) to int, or returns None."""
    if isinstance(val, bool) or val is None:
        return None
    if isinstance(val, int):
        return val
    if isinstance(val, float) and math.isfinite(val):
        return int(val)
    if isinstance(val, str):
        try:
            return int(val.strip())
        except ValueError:
            return None
    return None


def _as_float(val: Any) -> Optional[float]:
    """Converts a numeric value (excluding bool) to a finite float, or returns None."""
    if isinstance(val, bool) or val is None:
        return None
    if isinstance(val, (int, float)):
        fval = float(val)
        return fval if math.isfinite(fval) else None
    if isinstance(val, str):
        try:
            fval = float(val.strip())
            return fval if math.isfinite(fval) else None
        except ValueError:
            return None
    return None


def _is_live_model(model: Any) -> bool:
    """Returns True when the model name indicates a realtime/live Gemini model."""
    return isinstance(model, str) and "live" in model.lower()


def _llm_operation_name(raw_attrs: Optional[Dict[str, Any]]) -> str:
    """Returns 'realtime_inference' for live models and 'generate_content' otherwise."""
    model = raw_attrs.get("model") if isinstance(raw_attrs, dict) else None
    return "realtime_inference" if _is_live_model(model) else "generate_content"


def _map_ces_tool_type(raw_type: Any) -> Optional[str]:
    """Maps a CES tool type string to an OTel gen_ai.tool.type enum value."""
    if not isinstance(raw_type, str) or not raw_type.strip():
        return None
    cleaned = raw_type.strip()
    mapped = CES_TOOL_TYPE_TO_GEN_AI.get(cleaned)
    if mapped:
        return mapped
    if "datastore" in cleaned.lower():
        return "datastore"
    return None


def _infer_output_type(
    conv: Optional[Dict[str, Any]], llm_attrs: Optional[Dict[str, Any]] = None
) -> Optional[str]:
    """Infers OTel gen_ai.output.type ('speech' or 'text') from CES metadata."""
    if isinstance(llm_attrs, dict):
        if "audio duration (ms)" in llm_attrs or "time to first audio (ms)" in llm_attrs:
            return "speech"
    if isinstance(conv, dict):
        channel = str(conv.get("channelType", "")).strip().upper()
        if channel in ("AUDIO", "VOICE"):
            return "speech"
        if channel in ("TEXT", "CHAT"):
            return "text"
    return None


def _parse_request_uri_attributes(uri: Any, redact_pii: bool) -> Dict[str, Any]:
    """Extracts OTel server.address, server.port, and url.full from an OpenAPI request URI."""
    if not isinstance(uri, str) or not uri.strip():
        return {}
    cleaned = uri.strip()
    parsed = urlparse(cleaned)
    scheme = (parsed.scheme or "").lower()
    if scheme not in ("http", "https") or not parsed.hostname:
        return {}

    port = parsed.port if parsed.port is not None else (443 if scheme == "https" else 80)
    if redact_pii:
        # Strip query string and fragment to avoid leaking PII passed in query parameters.
        url_value = f"{scheme}://{parsed.netloc}{parsed.path}"
    else:
        url_value = cleaned

    return {
        "server.address": truncate_str(parsed.hostname, MAX_ATTRIBUTE_STRING_BYTES),
        "server.port": int(port),
        "url.full": truncate_str(url_value, MAX_ATTRIBUTE_STRING_BYTES),
    }


def _maybe_deserialize_json(val: Any) -> Any:
    """Best-effort JSON deserialization for serialized tool arguments/results per OTel spec."""
    if isinstance(val, str):
        stripped = val.strip()
        if stripped and stripped[0] in ("{", "["):
            try:
                parsed = json.loads(stripped)
                if isinstance(parsed, (dict, list)):
                    return parsed
            except Exception:
                pass
    return val


def _sanitize_any_value(val: Any, depth: int = 0) -> Any:
    """Normalizes a Python value for OTLP AnyValue serialization with depth/size guardrails."""
    if val is None or isinstance(val, bool) or isinstance(val, int):
        return val
    if isinstance(val, float):
        return val if math.isfinite(val) else truncate_str(str(val), MAX_ATTRIBUTE_STRING_BYTES)
    if isinstance(val, str):
        return truncate_str(val, MAX_ATTRIBUTE_STRING_BYTES)
    if depth >= MAX_ANY_VALUE_DEPTH:
        try:
            return truncate_str(json.dumps(val, separators=(",", ":")), MAX_ATTRIBUTE_STRING_BYTES)
        except Exception:
            return truncate_str(str(val), MAX_ATTRIBUTE_STRING_BYTES)
    if isinstance(val, (list, tuple)):
        return [_sanitize_any_value(item, depth + 1) for item in val[:MAX_ANY_VALUE_ITEMS]]
    if isinstance(val, dict):
        sanitized: Dict[str, Any] = {}
        for idx, (k, v) in enumerate(val.items()):
            if idx >= MAX_ANY_VALUE_ITEMS:
                break
            sanitized[str(k)] = _sanitize_any_value(v, depth + 1)
        return sanitized
    return truncate_str(str(val), MAX_ATTRIBUTE_STRING_BYTES)


def _resolve_ces_span_kind(ces_span: Dict[str, Any]) -> int:
    """Returns the OTLP SpanKind enum value for a CES span."""
    base_name = ces_span.get("name") or ""
    if base_name in ("LLM", "TTS"):
        return OTLP_SPAN_KIND_CLIENT
    if base_name in ("Tool", ASYNC_TOOL_SPAN_NAME):
        attrs = ces_span.get("attributes")
        if isinstance(attrs, dict) and attrs.get("type") == "McpTool":
            return OTLP_SPAN_KIND_CLIENT
    return OTLP_SPAN_KIND_INTERNAL


def format_ces_display_name(
    ces_span: Dict[str, Any],
    use_otel_span_names: bool = False,
    agent_display_names: Optional[Dict[str, str]] = None,
) -> str:
    """Formats a CES span's display name (readable by default, or strict OTel GenAI names).

    In default readable mode (use_otel_span_names=False):
    - Tool / Async Tool: replaces generic 'Tool' prefix with attributes['type'] when present
      (e.g. 'OpenApiTool (fetch_customer_profile)', 'PythonFunctionTool (greet_user)',
      'Async PythonFunctionTool (get_active_region_monitoring)').
    - Callback / LLM: appends attributes['stage'] or attributes['agent'] in parentheses.

    In strict OTel GenAI mode (use_otel_span_names=True):
    - LLM: '{realtime_inference|generate_content} {model}'
    - Tool / Async Tool: 'tools/call {name}' for McpTool, else 'execute_tool {name}'
    - VAD: 'user_speech'

    Span ID calculation still uses the raw ces_span['name'], leaving span IDs and W3C
    traceparent correlation unchanged.
    """
    base_name = ces_span.get("name") or "CES Span"
    attrs = ces_span.get("attributes")
    if use_otel_span_names:
        if base_name == "LLM":
            op_name = _llm_operation_name(attrs)
            model = attrs.get("model") if isinstance(attrs, dict) else None
            if isinstance(model, str) and model.strip():
                return truncate_display_name(f"{op_name} {model.strip()}")
            return truncate_display_name(op_name)
        if base_name in ("Tool", ASYNC_TOOL_SPAN_NAME):
            tool_type = attrs.get("type") if isinstance(attrs, dict) else None
            tool_name = attrs.get("name") if isinstance(attrs, dict) else None
            op_prefix = "tools/call" if tool_type == "McpTool" else "execute_tool"
            if isinstance(tool_name, str) and tool_name.strip():
                return truncate_display_name(f"{op_prefix} {tool_name.strip()}")
            return truncate_display_name(op_prefix)
        if base_name == "VAD":
            return "user_speech"
        if base_name == "TTS":
            model = attrs.get("model") if isinstance(attrs, dict) else None
            if isinstance(model, str) and model.strip():
                return truncate_display_name(f"generate_content {model.strip()}")
            return "TTS"

    if not isinstance(attrs, dict):
        return truncate_display_name(base_name)

    label = base_name
    if base_name in ("Tool", ASYNC_TOOL_SPAN_NAME):
        tool_type = attrs.get("type")
        if isinstance(tool_type, str) and tool_type.strip():
            prefix = "Async " if base_name == ASYNC_TOOL_SPAN_NAME else ""
            label = f"{prefix}{tool_type.strip()}"

    detail_key = CES_DISPLAY_NAME_DETAIL_KEYS.get(base_name)
    if detail_key:
        detail = attrs.get(detail_key)
        if detail_key == "agent":
            resolved_agent = _resolve_agent_display_name(detail, agent_display_names)
            if resolved_agent:
                return truncate_display_name(f"{label} ({resolved_agent})")
        elif isinstance(detail, str) and detail.strip():
            return truncate_display_name(f"{label} ({detail.strip()})")
    return truncate_display_name(label)


def _resolve_grpc_status_code(raw_code: Any) -> Optional[int]:
    """Maps a canonical google.rpc.Code name or positive integer to a non-zero gRPC status code."""
    if isinstance(raw_code, bool) or raw_code is None:
        return None
    if isinstance(raw_code, int):
        return raw_code if raw_code > 0 else None
    if isinstance(raw_code, str):
        normalized = raw_code.strip().upper()
        if normalized in GRPC_STATUS_CODES:
            code = GRPC_STATUS_CODES[normalized]
            return code if code > 0 else None
        if normalized.isdigit():
            code = int(normalized)
            return code if code > 0 else None
    return None


def extract_ces_span_status(ces_span: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """Extracts a non-OK google.rpc.Status dict from a failing CES span, or None if OK.

    Recognizes CES tool/callback error spans that populate attributes['error'] (e.g. VPC-SC
    PERMISSION_DENIED, HTTP 5xx INTERNAL) and/or attributes['response'] with status='error' or a
    non-empty string 'error' field. Maps attributes['errorCode'] / response['errorCode'] to the
    canonical gRPC status code, defaulting to UNKNOWN (2).
    """
    attrs = ces_span.get("attributes")
    if not isinstance(attrs, dict):
        return None

    error_attr = attrs.get("error")
    error_str = error_attr.strip() if isinstance(error_attr, str) else ""

    response = attrs.get("response")
    resp_is_error = False
    resp_error_str = ""
    resp_code_raw: Any = None
    if isinstance(response, dict):
        resp_status = response.get("status")
        resp_is_error = isinstance(resp_status, str) and resp_status.strip().lower() == "error"
        resp_err = response.get("error")
        if isinstance(resp_err, str):
            resp_error_str = resp_err.strip()
        resp_code_raw = response.get("errorCode")
        if resp_code_raw is None:
            resp_code_raw = response.get("error_code")

    if not error_str and not resp_error_str and not resp_is_error:
        return None

    attr_code_raw = attrs.get("errorCode")
    if attr_code_raw is None:
        attr_code_raw = attrs.get("error_code")

    code = (
        _resolve_grpc_status_code(attr_code_raw)
        or _resolve_grpc_status_code(resp_code_raw)
        or GRPC_STATUS_CODES["UNKNOWN"]
    )
    message = error_str or resp_error_str or str(attr_code_raw or resp_code_raw or "ERROR")
    return {
        "code": code,
        "message": truncate_str(message, MAX_STATUS_MESSAGE_BYTES),
    }


def _extract_audit_status(status_obj: Any) -> Optional[Dict[str, Any]]:
    """Extracts a non-OK google.rpc.Status dict from a Cloud Audit Log protoPayload.status."""
    if not isinstance(status_obj, dict):
        return None
    code = _resolve_grpc_status_code(status_obj.get("code"))
    if code is None:
        return None
    msg = status_obj.get("message")
    msg_str = msg.strip() if isinstance(msg, str) else ""
    return {
        "code": code,
        "message": truncate_str(msg_str, MAX_STATUS_MESSAGE_BYTES),
    }


def _extract_ces_error_type(ces_span: Dict[str, Any]) -> str:
    """Extracts OTel error.type for a failing CES span, falling back to '_OTHER' per OTel spec."""
    attrs = ces_span.get("attributes")
    if not isinstance(attrs, dict):
        return "_OTHER"

    candidates: List[Any] = [attrs.get("errorCode"), attrs.get("error_code")]
    response = attrs.get("response")
    if isinstance(response, dict):
        candidates.extend([response.get("errorCode"), response.get("error_code")])

    for raw in candidates:
        if raw is None or isinstance(raw, bool):
            continue
        code = _resolve_grpc_status_code(raw)
        if code is not None and code in GRPC_STATUS_NAMES:
            return GRPC_STATUS_NAMES[code]
        if isinstance(raw, str):
            cleaned = raw.strip()
            if cleaned and len(cleaned) <= 64 and not any(ch.isspace() for ch in cleaned):
                return cleaned
        elif isinstance(raw, int) and raw > 0:
            return str(raw)
    return "_OTHER"


def _extract_audit_error_type(status_dict: Dict[str, Any]) -> str:
    """Extracts OTel error.type for a failing Cloud Audit Log span."""
    code = status_dict.get("code")
    if isinstance(code, int) and code in GRPC_STATUS_NAMES and code > 0:
        return GRPC_STATUS_NAMES[code]
    return "_OTHER"


def convert_attribute_value(
    val: Any, key: str = "", redact_pii: bool = False
) -> Optional[Any]:
    """Converts an arbitrary attribute value into an OTLP-compatible primitive (str, int, float, bool)."""
    if val is None:
        return None

    if redact_pii and key and key.lower() in PII_ATTRIBUTE_KEYS:
        return "<REDACTED>"

    # Note: in Python, bool is a subclass of int, so check bool first!
    if isinstance(val, bool):
        return val
    if isinstance(val, int):
        return val
    if isinstance(val, float):
        return val if math.isfinite(val) else truncate_str(str(val), MAX_ATTRIBUTE_STRING_BYTES)
    if isinstance(val, str):
        return truncate_str(val, MAX_ATTRIBUTE_STRING_BYTES)

    try:
        if redact_pii and isinstance(val, dict):
            redacted_dict = {
                k: ("<REDACTED>" if k.lower() in PII_ATTRIBUTE_KEYS else v)
                for k, v in val.items()
            }
            json_str = json.dumps(redacted_dict, separators=(",", ":"))
        else:
            json_str = json.dumps(val, separators=(",", ":"))
        return truncate_str(json_str, MAX_ATTRIBUTE_STRING_BYTES)
    except Exception:
        return None


def is_state_update(text: str) -> bool:
    """Returns True if a user message chunk is an internal XML-like state update (<...>)."""
    return len(text) > 0 and text.startswith("<") and text.endswith(">")


def get_user_utterance(turn: Dict[str, Any]) -> str:
    """Extracts the first non-state-update user text utterance from a CES turn."""
    messages = turn.get("messages")
    if not isinstance(messages, list):
        return ""
    for msg in messages:
        if not isinstance(msg, dict):
            continue
        if msg.get("role") == "user":
            chunks = msg.get("chunks")
            if not isinstance(chunks, list):
                continue
            for chunk in chunks:
                if not isinstance(chunk, dict):
                    continue
                text = chunk.get("text", "")
                if isinstance(text, str) and text and not is_state_update(text):
                    return text
    return ""


def extract_turn_genai_messages(
    turn: Dict[str, Any]
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """Maps CES turn['messages'] into OTel gen_ai.input.messages and gen_ai.output.messages.

    Conforms to open-telemetry/semantic-conventions-genai JSON schemas
    (gen-ai-input-messages.json and gen-ai-output-messages.json).
    Skips internal session variable updates (defaultVariables / updatedVariables) and XML-like
    state update placeholders.
    """
    input_messages: List[Dict[str, Any]] = []
    output_messages: List[Dict[str, Any]] = []

    messages = turn.get("messages")
    if not isinstance(messages, list):
        return input_messages, output_messages

    for msg in messages:
        if not isinstance(msg, dict):
            continue
        role = str(msg.get("role") or "").strip()
        chunks = msg.get("chunks")
        if not isinstance(chunks, list) or not chunks:
            continue

        if role == "user":
            user_parts: List[Dict[str, Any]] = []
            for chunk in chunks:
                if not isinstance(chunk, dict):
                    continue
                text = chunk.get("text")
                if isinstance(text, str) and text and not is_state_update(text):
                    user_parts.append(
                        {"type": "text", "content": truncate_str(text, MAX_ATTRIBUTE_STRING_BYTES)}
                    )
                transcript = chunk.get("transcript")
                if isinstance(transcript, str) and transcript:
                    user_parts.append(
                        {
                            "type": "transcription",
                            "content": truncate_str(transcript, MAX_ATTRIBUTE_STRING_BYTES),
                        }
                    )
            if user_parts:
                input_messages.append({"role": "user", "parts": user_parts})
            continue

        assistant_parts: List[Dict[str, Any]] = []
        tool_messages: List[Dict[str, Any]] = []
        for chunk in chunks:
            if not isinstance(chunk, dict):
                continue
            text = chunk.get("text")
            if isinstance(text, str) and text:
                assistant_parts.append(
                    {"type": "text", "content": truncate_str(text, MAX_ATTRIBUTE_STRING_BYTES)}
                )
            transcript = chunk.get("transcript")
            if isinstance(transcript, str) and transcript:
                assistant_parts.append(
                    {
                        "type": "transcription",
                        "content": truncate_str(transcript, MAX_ATTRIBUTE_STRING_BYTES),
                    }
                )
            tool_call = chunk.get("toolCall")
            if isinstance(tool_call, dict):
                part: Dict[str, Any] = {"type": "tool_call"}
                tc_id = tool_call.get("id")
                if isinstance(tc_id, str) and tc_id.strip():
                    part["id"] = tc_id.strip()
                tc_name = tool_call.get("displayName") or _extract_last_resource_segment(
                    tool_call.get("tool")
                )
                if isinstance(tc_name, str) and tc_name.strip():
                    part["name"] = tc_name.strip()
                if "args" in tool_call and tool_call["args"] is not None:
                    part["arguments"] = _sanitize_any_value(
                        _maybe_deserialize_json(tool_call["args"])
                    )
                assistant_parts.append(part)
            tool_resp = chunk.get("toolResponse")
            if isinstance(tool_resp, dict):
                tr_part: Dict[str, Any] = {"type": "tool_call_response"}
                tr_id = tool_resp.get("id")
                if isinstance(tr_id, str) and tr_id.strip():
                    tr_part["id"] = tr_id.strip()
                if "response" in tool_resp and tool_resp["response"] is not None:
                    tr_part["response"] = _sanitize_any_value(
                        _maybe_deserialize_json(tool_resp["response"])
                    )
                tr_msg: Dict[str, Any] = {"role": "tool", "parts": [tr_part]}
                tr_name = tool_resp.get("displayName") or _extract_last_resource_segment(
                    tool_resp.get("tool")
                )
                if isinstance(tr_name, str) and tr_name.strip():
                    tr_msg["name"] = tr_name.strip()
                tool_messages.append(tr_msg)
            transfer = chunk.get("agentTransfer")
            if isinstance(transfer, dict):
                xfer_part: Dict[str, Any] = {
                    "type": "_OTHER",
                    "type_original": "ces.agent_transfer",
                }
                if isinstance(transfer.get("displayName"), str) and transfer["displayName"].strip():
                    xfer_part["display_name"] = transfer["displayName"].strip()
                if isinstance(transfer.get("targetAgent"), str) and transfer["targetAgent"].strip():
                    xfer_part["target_agent"] = transfer["targetAgent"].strip()
                assistant_parts.append(xfer_part)

        if assistant_parts:
            asst_msg: Dict[str, Any] = {"role": "assistant", "parts": assistant_parts}
            if role and role.lower() not in ("assistant", "model", "system", "tool"):
                asst_msg["name"] = role
            output_messages.append(asst_msg)
        output_messages.extend(tool_messages)

    return input_messages, output_messages


def _infer_turn_agent_name(
    turn: Dict[str, Any],
    fallback_agent: str = "",
    agent_display_names: Optional[Dict[str, str]] = None,
) -> str:
    """Infers the primary agent name active in a CES turn."""
    root_span = turn.get("rootSpan")
    first_any_agent = ""
    if isinstance(root_span, dict):
        for span in _iter_spans(root_span):
            attrs = span.get("attributes")
            if not isinstance(attrs, dict):
                continue
            resolved = _resolve_agent_display_name(attrs.get("agent"), agent_display_names)
            if resolved:
                if span.get("name") == "LLM":
                    return resolved
                if not first_any_agent:
                    first_any_agent = resolved
    if first_any_agent:
        return first_any_agent

    for msg in turn.get("messages") or []:
        if not isinstance(msg, dict):
            continue
        role = str(msg.get("role") or "").strip()
        if role and role.lower() not in ("user", "system", "assistant", "model", "tool"):
            resolved = _resolve_agent_display_name(role, agent_display_names)
            if resolved:
                return resolved
    return fallback_agent


def _populate_ces_genai_attributes(
    ces_span: Dict[str, Any],
    attr_map: Dict[str, Any],
    session_id: str,
    conv: Optional[Dict[str, Any]],
    redact_pii: bool,
    capture_content: bool,
    parent_agent_name: str = "",
    agent_display_names: Optional[Dict[str, str]] = None,
) -> None:
    """Populates OTel GenAI / MCP / HTTP semantic convention attributes for a CES child span."""
    base_name = ces_span.get("name") or ""
    raw_attrs = ces_span.get("attributes")
    attrs = raw_attrs if isinstance(raw_attrs, dict) else {}
    resolved_agent = _resolve_agent_display_name(attrs.get("agent"), agent_display_names)
    effective_agent = resolved_agent or parent_agent_name

    if base_name == "LLM":
        op_name = _llm_operation_name(attrs)
        attr_map["gen_ai.operation.name"] = op_name
        attr_map["gen_ai.provider.name"] = GEN_AI_PROVIDER_NAME
        if session_id:
            attr_map["gen_ai.conversation.id"] = session_id

        if effective_agent:
            attr_map["gen_ai.agent.name"] = effective_agent

        model = attrs.get("model")
        if isinstance(model, str) and model.strip():
            model_str = model.strip()
            attr_map["gen_ai.request.model"] = model_str
            attr_map["gen_ai.response.model"] = model_str

        output_type = _infer_output_type(conv, llm_attrs=attrs)
        if output_type:
            attr_map["gen_ai.output.type"] = output_type

        ttfc_ms = _as_float(attrs.get("time to first chunk (ms)"))
        if ttfc_ms is not None and ttfc_ms >= 0:
            if op_name == "generate_content":
                attr_map["gen_ai.request.stream"] = True
            attr_map["gen_ai.response.time_to_first_chunk"] = round(ttfc_ms / 1000.0, 6)

        input_tokens = _as_int(attrs.get("input token count"))
        if input_tokens is not None:
            attr_map["gen_ai.usage.input_tokens"] = input_tokens
        output_tokens = _as_int(attrs.get("output token count"))
        if output_tokens is not None:
            attr_map["gen_ai.usage.output_tokens"] = output_tokens
        cached_tokens = _as_int(attrs.get("cached token count"))
        if cached_tokens is not None and cached_tokens > 0:
            attr_map["gen_ai.usage.cache_read.input_tokens"] = cached_tokens
        thought_tokens = _as_int(attrs.get("thought token count"))
        if thought_tokens is not None and thought_tokens > 0:
            attr_map["gen_ai.usage.reasoning.output_tokens"] = thought_tokens
        return

    if base_name in ("Tool", ASYNC_TOOL_SPAN_NAME):
        attr_map["gen_ai.operation.name"] = "execute_tool"
        if session_id:
            attr_map["gen_ai.conversation.id"] = session_id

        tool_name = attrs.get("name")
        if isinstance(tool_name, str) and tool_name.strip():
            attr_map["gen_ai.tool.name"] = tool_name.strip()

        if effective_agent:
            attr_map["gen_ai.agent.name"] = effective_agent

        tool_call_id = attrs.get("tool call id")
        if isinstance(tool_call_id, str) and tool_call_id.strip():
            attr_map["gen_ai.tool.call.id"] = tool_call_id.strip()

        raw_type = attrs.get("type")
        gen_ai_tool_type = _map_ces_tool_type(raw_type)
        if gen_ai_tool_type:
            attr_map["gen_ai.tool.type"] = gen_ai_tool_type

        if raw_type == "McpTool":
            attr_map["mcp.method.name"] = "tools/call"

        if raw_type == "TransferToAgentTool":
            attr_map["gen_ai.transfer.mode"] = "pass_control"
            raw_args = _maybe_deserialize_json(attrs.get("args"))
            if isinstance(raw_args, dict):
                for key in ("agent_name", "target_agent", "agent"):
                    target_name = _resolve_agent_display_name(
                        raw_args.get(key), agent_display_names
                    )
                    if target_name:
                        attr_map["gen_ai.transfer.target.name"] = target_name
                        break

        if "request uri" in attrs:
            attr_map.update(_parse_request_uri_attributes(attrs.get("request uri"), redact_pii))

        if capture_content:
            if "args" in attrs and attrs["args"] is not None:
                attr_map["gen_ai.tool.call.arguments"] = _sanitize_any_value(
                    _maybe_deserialize_json(attrs["args"])
                )
            if "response" in attrs and attrs["response"] is not None:
                attr_map["gen_ai.tool.call.result"] = _sanitize_any_value(
                    _maybe_deserialize_json(attrs["response"])
                )
        return

    if base_name == "VAD":
        attr_map["gen_ai.operation.name"] = "user_speech"
        attr_map["gen_ai.provider.name"] = GEN_AI_PROVIDER_NAME
        return

    if base_name == "Callback":
        if session_id:
            attr_map["gen_ai.conversation.id"] = session_id
        if effective_agent:
            attr_map["gen_ai.agent.name"] = effective_agent
        return

    if base_name == "TTS":
        if session_id:
            attr_map["gen_ai.conversation.id"] = session_id
        if effective_agent:
            attr_map["gen_ai.agent.name"] = effective_agent

        model = attrs.get("model")
        model_str = model.strip() if isinstance(model, str) and model.strip() else ""
        in_tok = _as_int(attrs.get("input token count"))
        if in_tok is None:
            in_tok = _as_int(attrs.get("tts input token count"))
        out_tok = _as_int(attrs.get("output token count"))
        if out_tok is None:
            out_tok = _as_int(attrs.get("tts output token count"))
        ttfc_ms = _as_float(attrs.get("time to first chunk (ms)"))
        if ttfc_ms is None:
            ttfc_ms = _as_float(attrs.get("time to first audio (ms)"))

        # Model-backed TTS (e.g. Gemini TTS) maps to gen_ai.client.inference with speech output.
        if model_str or in_tok is not None or out_tok is not None:
            attr_map["gen_ai.operation.name"] = "generate_content"
            attr_map["gen_ai.provider.name"] = GEN_AI_PROVIDER_NAME
            attr_map["gen_ai.output.type"] = "speech"
            if model_str:
                attr_map["gen_ai.request.model"] = model_str
                attr_map["gen_ai.response.model"] = model_str
            if ttfc_ms is not None and ttfc_ms >= 0:
                attr_map["gen_ai.request.stream"] = True
                attr_map["gen_ai.response.time_to_first_chunk"] = round(ttfc_ms / 1000.0, 6)
            if in_tok is not None:
                attr_map["gen_ai.usage.input_tokens"] = in_tok
                if in_tok > 0:
                    attr_map["gen_ai.usage.text.input_tokens"] = in_tok
            if out_tok is not None:
                attr_map["gen_ai.usage.output_tokens"] = out_tok
                if out_tok > 0:
                    attr_map["gen_ai.usage.audio.output_tokens"] = out_tok
        else:
            attr_map["gen_ai.output.type"] = "speech"
            if ttfc_ms is not None and ttfc_ms >= 0:
                attr_map["gen_ai.response.time_to_first_chunk"] = round(ttfc_ms / 1000.0, 6)


def _convert_ces_span(
    ces_span: Dict[str, Any],
    project_id: str,
    trace_id: str,
    span_id: str,
    parent_span_id: str,
    fallback_start: datetime,
    redact_pii: bool = False,
    session_id: str = "",
    conv: Optional[Dict[str, Any]] = None,
    capture_content: bool = False,
    use_otel_span_names: bool = False,
    is_turn_root: bool = False,
    parent_agent_name: str = "",
    agent_display_names: Optional[Dict[str, str]] = None,
) -> Dict[str, Any]:
    """Converts a single CES span dictionary into a normalized OTLP trace span dictionary."""
    span_name = f"projects/{project_id}/traces/{trace_id}/spans/{span_id}"
    start_time = parse_time(ces_span.get("startTime")) or fallback_start
    end_time = parse_time(ces_span.get("endTime"))
    if end_time is None or end_time < start_time:
        end_time = start_time + timedelta(milliseconds=1)

    base_name = ces_span.get("name") or ""
    replaced_keys = set() if is_turn_root else CES_REPLACED_ATTRIBUTE_KEYS.get(base_name, set())

    attr_map: Dict[str, Any] = {}
    raw_attrs = ces_span.get("attributes")
    if isinstance(raw_attrs, dict):
        for k, v in raw_attrs.items():
            if k in replaced_keys:
                continue
            # Keep the span's own identity name readable if not replaced.
            is_identity = isinstance(v, str) and k.lower() in SPAN_IDENTITY_ATTRIBUTE_KEYS
            converted = convert_attribute_value(v, key=k, redact_pii=redact_pii and not is_identity)
            if converted is not None:
                attr_map[k] = converted

    if not is_turn_root:
        _populate_ces_genai_attributes(
            ces_span=ces_span,
            attr_map=attr_map,
            session_id=session_id,
            conv=conv,
            redact_pii=redact_pii,
            capture_content=capture_content,
            parent_agent_name=parent_agent_name,
            agent_display_names=agent_display_names,
        )

    span_dict: Dict[str, Any] = {
        "name": span_name,
        "trace_id": trace_id,
        "span_id": span_id,
        "parent_span_id": parent_span_id,
        "kind": OTLP_SPAN_KIND_INTERNAL if is_turn_root else _resolve_ces_span_kind(ces_span),
        "display_name": format_ces_display_name(
            ces_span,
            use_otel_span_names=use_otel_span_names,
            agent_display_names=agent_display_names,
        ),
        "start_time": start_time,
        "end_time": end_time,
        "attributes": attr_map,
    }
    status = extract_ces_span_status(ces_span)
    if status is not None:
        span_dict["status"] = status
        attr_map["error.type"] = _extract_ces_error_type(ces_span)
    return span_dict


def _convert_children(
    ces_spans: List[Dict[str, Any]],
    project_id: str,
    trace_id: str,
    parent_span_id: str,
    fallback_start: datetime,
    redact_pii: bool = False,
    span_id_overrides: Optional[Dict[int, str]] = None,
    converted: Optional[Dict[int, Dict[str, Any]]] = None,
    parent_ces_span: Optional[Dict[str, Any]] = None,
    used_span_ids: Optional[set] = None,
    session_id: str = "",
    conv: Optional[Dict[str, Any]] = None,
    capture_content: bool = False,
    use_otel_span_names: bool = False,
    parent_agent_name: str = "",
    agent_display_names: Optional[Dict[str, str]] = None,
) -> List[Dict[str, Any]]:
    """Recursively converts child CES spans into normalized OTLP trace span dictionaries.

    span_id_overrides maps id(ces_span) to a precomputed span ID; converted (if given) is filled
    with id(ces_span) -> converted span so callers can re-parent spans afterwards. parent_ces_span
    is the CES span whose childSpans are being converted (its stdout may carry traceparent hints).
    used_span_ids collects assigned IDs so a propagated ID is never adopted twice.
    parent_agent_name propagates the enclosing agent display name to nested tool/callback spans
    that omit attributes['agent'] (such as McpTool/OpenApiTool invoked inside Callbacks).
    """
    spans: List[Dict[str, Any]] = []
    if not isinstance(ces_spans, list):
        return spans
    if used_span_ids is None:
        used_span_ids = set()

    call_numbers = tool_call_numbers(ces_spans)
    hints = parse_traceparent_hints(parent_ces_span, trace_id)
    current_agent = parent_agent_name
    for ces_span in ces_spans:
        if not isinstance(ces_span, dict):
            continue
        call_number = call_numbers.get(id(ces_span), 1)
        span_id = (span_id_overrides or {}).get(id(ces_span))
        if not span_id:
            adopted = propagated_span_id(ces_span, trace_id, hints, call_number)
            span_id = adopted if adopted and adopted not in used_span_ids else None
        if not span_id:
            span_id = get_span_id(ces_span, parent_span_id, call_number)
        used_span_ids.add(span_id)
        pb_span = _convert_ces_span(
            ces_span,
            project_id=project_id,
            trace_id=trace_id,
            span_id=span_id,
            parent_span_id=parent_span_id,
            fallback_start=fallback_start,
            redact_pii=redact_pii,
            session_id=session_id,
            conv=conv,
            capture_content=capture_content,
            use_otel_span_names=use_otel_span_names,
            parent_agent_name=current_agent,
            agent_display_names=agent_display_names,
        )
        span_agent = pb_span["attributes"].get("gen_ai.agent.name")
        if isinstance(span_agent, str) and span_agent:
            current_agent = span_agent
        spans.append(pb_span)
        if converted is not None:
            converted[id(ces_span)] = pb_span
        child_spans = ces_span.get("childSpans")
        if isinstance(child_spans, list) and child_spans:
            spans.extend(
                _convert_children(
                    child_spans,
                    project_id=project_id,
                    trace_id=trace_id,
                    parent_span_id=span_id,
                    fallback_start=pb_span["start_time"],
                    redact_pii=redact_pii,
                    span_id_overrides=span_id_overrides,
                    converted=converted,
                    parent_ces_span=ces_span,
                    used_span_ids=used_span_ids,
                    session_id=session_id,
                    conv=conv,
                    capture_content=capture_content,
                    use_otel_span_names=use_otel_span_names,
                    parent_agent_name=span_agent or current_agent,
                    agent_display_names=agent_display_names,
                )
            )
    return spans


def _merge_session_var_dict(target: Dict[str, Any], updates: Dict[str, Any]) -> None:
    """Recursively merges nested dict session variables without mutating input dicts."""
    for k, v in updates.items():
        if isinstance(v, dict) and isinstance(target.get(k), dict):
            merged_child = dict(target[k])
            _merge_session_var_dict(merged_child, v)
            target[k] = merged_child
        elif isinstance(v, dict):
            merged_child = {}
            _merge_session_var_dict(merged_child, v)
            target[k] = merged_child
        else:
            target[k] = v


def extract_session_variables(conv: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """Reconstructs the final CES session variable state by merging turn variable chunks in order."""
    variables: Dict[str, Any] = {}
    if not isinstance(conv, dict):
        return variables
    for turn in conv.get("turns") or []:
        if not isinstance(turn, dict):
            continue
        for msg in turn.get("messages") or []:
            if not isinstance(msg, dict):
                continue
            for chunk in msg.get("chunks") or []:
                if not isinstance(chunk, dict):
                    continue
                for chunk_key in ("defaultVariables", "updatedVariables"):
                    var_map = chunk.get(chunk_key)
                    if isinstance(var_map, dict):
                        _merge_session_var_dict(variables, var_map)
    return variables


def _dict_lookup(
    mapping: Dict[str, Any], key: str, case_insensitive: bool = False
) -> Tuple[bool, Any]:
    """Looks up key in mapping, optionally falling back to a case-insensitive match."""
    if key in mapping:
        return True, mapping[key]
    if case_insensitive:
        key_lower = key.lower()
        for existing_key, val in mapping.items():
            if isinstance(existing_key, str) and existing_key.lower() == key_lower:
                return True, val
    return False, None


def _resolve_session_variable_path(
    variables: Dict[str, Any], source_path: str
) -> Tuple[bool, Any]:
    """Resolves a top-level session variable key or dot-separated path (e.g. 'x-headers.x-call-correlation-id').

    Keys inside 'x-headers' support case-insensitive fallback because SIP/HTTP header casing varies.
    """
    if source_path in variables:
        return True, variables[source_path]

    segments = source_path.split(".")
    current: Any = variables
    in_x_headers = False
    for idx, seg in enumerate(segments):
        if not isinstance(current, dict):
            return False, None
        # Check remaining suffix directly first (supports header names that themselves contain dots).
        if idx < len(segments) - 1:
            remaining = ".".join(segments[idx:])
            found_rem, val_rem = _dict_lookup(
                current, remaining, case_insensitive=in_x_headers
            )
            if found_rem:
                return True, val_rem
        found, next_val = _dict_lookup(
            current,
            seg,
            case_insensitive=in_x_headers or (idx == 0 and seg.lower() == "x-headers"),
        )
        if not found:
            return False, None
        if idx == 0 and seg.lower() == "x-headers":
            in_x_headers = True
        current = next_val
    return True, current


def extract_allowlisted_session_attributes(
    conv: Optional[Dict[str, Any]],
    session_variable_attributes: Optional[Dict[str, str]],
) -> Dict[str, Any]:
    """Extracts explicitly allowlisted CES session variables mapped to custom span attribute names.

    Explicitly allowlisted variables bypass redact_pii because they are opt-in operational fields
    (such as telephony correlation IDs). Missing, None, or empty string values are omitted.
    """
    if not isinstance(session_variable_attributes, dict) or not session_variable_attributes:
        return {}

    variables = extract_session_variables(conv)
    if not variables:
        return {}

    extracted: Dict[str, Any] = {}
    for raw_source, raw_target in session_variable_attributes.items():
        if not isinstance(raw_source, str):
            continue
        source = raw_source.strip()
        if not source:
            continue
        target = (
            raw_target.strip()
            if isinstance(raw_target, str) and raw_target.strip()
            else f"ces.session.variable.{source}"
        )
        found, value = _resolve_session_variable_path(variables, source)
        if not found or value is None:
            continue
        if isinstance(value, str) and not value.strip():
            continue
        converted_val = convert_attribute_value(value, key=target, redact_pii=False)
        if converted_val is not None:
            extracted[target] = converted_val
    return extracted


def convert_to_trace_spans(
    conv: Dict[str, Any],
    log_entries: Optional[List[Dict[str, Any]]],
    incoming_call_entries: Optional[List[Dict[str, Any]]],
    ces_response_entries: Optional[List[Dict[str, Any]]],
    project_id: str,
    session_id: str,
    redact_pii: bool = False,
    extra_root_attributes: Optional[Dict[str, Any]] = None,
    capture_content: Optional[bool] = None,
    use_otel_span_names: bool = False,
    session_variable_attributes: Optional[Dict[str, str]] = None,
    agent_display_names: Optional[Dict[str, str]] = None,
) -> List[Dict[str, Any]]:
    """Converts a CES Conversation and correlated Cloud Logging entries into OTLP trace spans.

    Mirrors the span hierarchy and W3C traceparent correlation logic of the reference ces-tracer:
    1. Synthetic Conversation Root Span (`hash_to_span_id(session_id)`)
    2. Dialogflow Audit Log Operation Spans & Single Event Spans
    3. Dialogflow Incoming Call Log Spans (`dialogflow.googleapis.com/incoming_call`)
    4. Turn Root Spans (parented under `BidiStreamingAnalyzeContent` operation span if present)
       enriched with `ces.googleapis.com/responses` supervisor detections and turn completion
    5. Recursive CES Child Spans (Tools, Guardrails, LLM calls, etc.) with W3C tool call ID hashing
       and OpenTelemetry GenAI semantic conventions.
    """
    log_entries = log_entries or []
    incoming_call_entries = incoming_call_entries or []
    ces_response_entries = ces_response_entries or []
    turns = conv.get("turns") if isinstance(conv.get("turns"), list) else []
    effective_capture_content = (
        False if redact_pii else (True if capture_content is None else bool(capture_content))
    )

    trace_id = hash_to_trace_id(session_id)
    spans: List[Dict[str, Any]] = []

    conv_start: Optional[datetime] = None
    conv_end: Optional[datetime] = None

    # 1. Try to find exact conversation times from incoming call logs
    for entry in incoming_call_entries:
        json_payload = entry.get("jsonPayload")
        if not isinstance(json_payload, dict):
            continue
        t = parse_time(entry.get("timestamp"))
        if t is None:
            continue
        action = json_payload.get("action")
        if action == "connectCall":
            if conv_start is None or t < conv_start:
                conv_start = t
        elif action == "disconnectCall":
            if conv_end is None or t > conv_end:
                conv_end = t

    # 2. Try to find exact conversation times from Dialogflow audit logs
    for entry in log_entries:
        proto = entry.get("protoPayload")
        if not isinstance(proto, dict):
            continue
        method_name = proto.get("methodName", "")
        response_obj = proto.get("response") if isinstance(proto.get("response"), dict) else {}

        if method_name.endswith("Conversations.CreateConversation"):
            start_str = response_obj.get("startTime") or entry.get("timestamp")
            parsed = parse_time(start_str)
            if parsed is not None:
                conv_start = parsed
        elif method_name.endswith("Conversations.CompleteConversation"):
            end_str = response_obj.get("endTime") or entry.get("timestamp")
            parsed = parse_time(end_str)
            if parsed is not None:
                conv_end = parsed
            if conv_start is None and response_obj.get("startTime"):
                parsed_start = parse_time(response_obj.get("startTime"))
                if parsed_start is not None:
                    conv_start = parsed_start

    # 3. Fallback to turn spans if logs didn't contain conversation start/end
    if conv_start is None or conv_end is None:
        for turn in turns:
            if not isinstance(turn, dict):
                continue
            root_span = turn.get("rootSpan")
            if isinstance(root_span, dict):
                st = parse_time(root_span.get("startTime"))
                et = parse_time(root_span.get("endTime"))
                if st is not None and (conv_start is None or st < conv_start):
                    conv_start = st
                if et is not None and (conv_end is None or et > conv_end):
                    conv_end = et

    # 4. Ultimate fallback
    if conv_start is None:
        conv_start = datetime.now(timezone.utc)
        conv_end = conv_start + timedelta(seconds=1)
    elif conv_end is None or conv_end < conv_start:
        conv_end = conv_start + timedelta(minutes=1)

    # Create Synthetic Root Span for the entire Conversation
    root_span_id = hash_to_span_id(session_id)
    root_span_name = f"projects/{project_id}/traces/{trace_id}/spans/{root_span_id}"
    turn_count = conv.get("turnCount") if conv.get("turnCount") is not None else len(turns)

    entry_agent_uri = conv.get("entryAgent") if isinstance(conv.get("entryAgent"), str) else ""
    entry_agent_uri = entry_agent_uri.strip()
    entry_agent_name = _resolve_entry_agent_name(
        conv, agent_display_names=agent_display_names
    )
    conv_output_type = _infer_output_type(conv)

    root_attrs: Dict[str, Any] = {
        "turn_count": int(turn_count),
        "gen_ai.operation.name": "invoke_agent",
        "gen_ai.agent.invocation.root": True,
        "gen_ai.conversation.id": session_id,
    }
    if entry_agent_uri:
        root_attrs["gen_ai.agent.id"] = entry_agent_uri
    if entry_agent_name:
        root_attrs["gen_ai.agent.name"] = entry_agent_name
    if conv_output_type:
        root_attrs["gen_ai.output.type"] = conv_output_type
    if isinstance(extra_root_attributes, dict):
        for k, v in extra_root_attributes.items():
            converted_val = convert_attribute_value(v, key=k, redact_pii=redact_pii)
            if converted_val is not None:
                root_attrs[k] = converted_val
    if session_variable_attributes:
        root_attrs.update(
            extract_allowlisted_session_attributes(conv, session_variable_attributes)
        )

    if use_otel_span_names:
        root_display_name = (
            f"invoke_agent {entry_agent_name}" if entry_agent_name else "invoke_agent"
        )
    else:
        root_display_name = f"Conversation: {session_id}"

    root_span = {
        "name": root_span_name,
        "trace_id": trace_id,
        "span_id": root_span_id,
        "parent_span_id": "",
        "kind": OTLP_SPAN_KIND_INTERNAL,
        "display_name": truncate_display_name(root_display_name),
        "start_time": conv_start,
        "end_time": conv_end,
        "attributes": root_attrs,
    }
    spans.append(root_span)

    # Separate Audit Log entries into operations vs single events
    ops: Dict[str, Dict[str, Any]] = {}
    single_entries: List[Dict[str, Any]] = []

    for entry in log_entries:
        proto = entry.get("protoPayload")
        if not isinstance(proto, dict):
            continue

        op_info = entry.get("operation")
        if isinstance(op_info, dict) and op_info.get("id"):
            op_id = str(op_info["id"])
            if op_id not in ops:
                status_obj = proto.get("status") if isinstance(proto.get("status"), dict) else None
                ops[op_id] = {
                    "start_time": None,
                    "end_time": None,
                    "method": proto.get("methodName", ""),
                    "severity": entry.get("severity", ""),
                    "resource": proto.get("resourceName", ""),
                    "status": status_obj,
                }
            op = ops[op_id]
            if isinstance(proto.get("status"), dict):
                op["status"] = proto["status"]
            if entry.get("severity"):
                op["severity"] = entry["severity"]
            t = parse_time(entry.get("timestamp"))
            if op_info.get("first") and t is not None:
                op["start_time"] = t
            if op_info.get("last"):
                end_t = parse_time(entry.get("receiveTimestamp")) or t
                if end_t is not None:
                    op["end_time"] = end_t
        else:
            single_entries.append(entry)

    # Ingest Operation Spans
    for op_id, op in ops.items():
        st: Optional[datetime] = op["start_time"]
        et: Optional[datetime] = op["end_time"]
        if st is None and et is None:
            continue
        if st is None and et is not None:
            st = et - timedelta(milliseconds=10)
        if et is None or (st is not None and et < st):
            et = st + timedelta(milliseconds=10)

        span_id = hash_to_span_id(op_id)
        span_name = f"projects/{project_id}/traces/{trace_id}/spans/{span_id}"
        method = op["method"] or "Operation"
        short_name = method.rsplit(".", 1)[-1] if "." in method else method

        attr_map: Dict[str, Any] = {
            "method": truncate_str(method, MAX_ATTRIBUTE_STRING_BYTES),
            "severity": truncate_str(str(op["severity"] or ""), MAX_ATTRIBUTE_STRING_BYTES),
            "resourceName": truncate_str(str(op["resource"] or ""), MAX_ATTRIBUTE_STRING_BYTES),
            "operation_id": truncate_str(op_id, MAX_ATTRIBUTE_STRING_BYTES),
        }
        if isinstance(op.get("status"), dict):
            attr_map["status_code"] = int(op["status"].get("code", 0))
            attr_map["status_message"] = truncate_str(
                str(op["status"].get("message", "")), MAX_ATTRIBUTE_STRING_BYTES
            )

        op_span: Dict[str, Any] = {
            "name": span_name,
            "trace_id": trace_id,
            "span_id": span_id,
            "parent_span_id": root_span_id,
            "kind": OTLP_SPAN_KIND_INTERNAL,
            "display_name": truncate_display_name(short_name),
            "start_time": st,
            "end_time": et,
            "attributes": attr_map,
        }
        op_status = _extract_audit_status(op.get("status"))
        if op_status is not None:
            op_span["status"] = op_status
            attr_map["error.type"] = _extract_audit_error_type(op_status)
        spans.append(op_span)

    # Ingest Single (non-operation) audit log events as 10ms spans
    for idx, entry in enumerate(single_entries):
        proto = entry.get("protoPayload", {})
        event_time = parse_time(entry.get("timestamp"))
        if event_time is None:
            continue
        insert_id = entry.get("insertId") or f"{session_id}/audit/{idx}/{entry.get('timestamp')}"
        span_id = hash_to_span_id(str(insert_id))
        span_name = f"projects/{project_id}/traces/{trace_id}/spans/{span_id}"

        method = proto.get("methodName", "") or "AuditEvent"
        short_name = method.rsplit(".", 1)[-1] if "." in method else method

        attr_map = {
            "method": truncate_str(method, MAX_ATTRIBUTE_STRING_BYTES),
            "severity": truncate_str(str(entry.get("severity", "")), MAX_ATTRIBUTE_STRING_BYTES),
            "resourceName": truncate_str(
                str(proto.get("resourceName", "")), MAX_ATTRIBUTE_STRING_BYTES
            ),
        }
        status_obj = proto.get("status")
        if isinstance(status_obj, dict):
            attr_map["status_code"] = int(status_obj.get("code", 0))
            attr_map["status_message"] = truncate_str(
                str(status_obj.get("message", "")), MAX_ATTRIBUTE_STRING_BYTES
            )

        event_span: Dict[str, Any] = {
            "name": span_name,
            "trace_id": trace_id,
            "span_id": span_id,
            "parent_span_id": root_span_id,
            "kind": OTLP_SPAN_KIND_INTERNAL,
            "display_name": truncate_display_name(short_name),
            "start_time": event_time,
            "end_time": event_time + timedelta(milliseconds=10),
            "attributes": attr_map,
        }
        event_status = _extract_audit_status(status_obj)
        if event_status is not None:
            event_span["status"] = event_status
            attr_map["error.type"] = _extract_audit_error_type(event_status)
        spans.append(event_span)

    # Ingest Incoming Call log events (action as span name, other fields as attributes)
    for idx, entry in enumerate(incoming_call_entries):
        json_payload = entry.get("jsonPayload")
        if not isinstance(json_payload, dict):
            continue
        event_time = parse_time(entry.get("timestamp"))
        if event_time is None:
            continue
        insert_id = entry.get("insertId") or f"{session_id}/incoming_call/{idx}/{entry.get('timestamp')}"
        span_id = hash_to_span_id(str(insert_id))
        span_name = f"projects/{project_id}/traces/{trace_id}/spans/{span_id}"

        action = json_payload.get("action")
        if not isinstance(action, str) or not action:
            action = "incoming_call_event"

        attr_map = {
            "log_name": "dialogflow.googleapis.com/incoming_call",
        }
        if entry.get("severity"):
            attr_map["severity"] = truncate_str(
                str(entry["severity"]), MAX_ATTRIBUTE_STRING_BYTES
            )
        for k, v in json_payload.items():
            if k == "action":
                continue
            converted = convert_attribute_value(v, key=k, redact_pii=redact_pii)
            if converted is not None:
                attr_map[k] = converted

        spans.append(
            {
                "name": span_name,
                "trace_id": trace_id,
                "span_id": span_id,
                "parent_span_id": root_span_id,
                "kind": OTLP_SPAN_KIND_INTERNAL,
                "display_name": truncate_display_name(action),
                "start_time": event_time,
                "end_time": event_time + timedelta(milliseconds=10),
                "attributes": attr_map,
            }
        )

    # Convert Turn root spans and children
    # Check if BidiStreamingAnalyzeContent is present in ops map and use it as parent for Turns
    bidi_span_id = root_span_id
    for op_id, op in ops.items():
        if str(op.get("method", "")).endswith("BidiStreamingAnalyzeContent"):
            bidi_span_id = hash_to_span_id(op_id)
            break

    # Index CES response logs by turnIndex (1-based)
    ces_turn_logs: Dict[int, Dict[str, Any]] = {}
    for entry in ces_response_entries:
        json_payload = entry.get("jsonPayload")
        if not isinstance(json_payload, dict):
            continue
        t_idx = json_payload.get("turnIndex")
        if isinstance(t_idx, (int, float)) and not isinstance(t_idx, bool):
            ces_turn_logs[int(t_idx)] = entry

    # Async tools are recorded twice by CES (scheduled + completed); pair them up front.
    async_pairs = pair_async_tool_spans(turns)
    async_overrides = async_span_id_overrides(async_pairs)
    converted: Dict[int, Dict[str, Any]] = {}
    used_span_ids = {s["span_id"] for s in spans}

    conv_input_tokens = 0
    conv_output_tokens = 0
    conv_has_input_tokens = False
    conv_has_output_tokens = False

    for i, turn in enumerate(turns):
        if not isinstance(turn, dict):
            continue
        turn_root_span = turn.get("rootSpan")
        if not isinstance(turn_root_span, dict):
            continue

        turn_span_id = hash_to_span_id(f"{session_id}/turn/{i}")
        pb_span = _convert_ces_span(
            turn_root_span,
            project_id=project_id,
            trace_id=trace_id,
            span_id=turn_span_id,
            parent_span_id=bidi_span_id,
            fallback_start=conv_start,
            redact_pii=redact_pii,
            session_id=session_id,
            conv=conv,
            capture_content=effective_capture_content,
            use_otel_span_names=use_otel_span_names,
            is_turn_root=True,
        )

        turn_agent_name = _infer_turn_agent_name(
            turn, fallback_agent=entry_agent_name, agent_display_names=agent_display_names
        )
        pb_span["attributes"]["gen_ai.operation.name"] = "invoke_agent"
        pb_span["attributes"]["gen_ai.conversation.id"] = session_id
        if turn_agent_name:
            pb_span["attributes"]["gen_ai.agent.name"] = turn_agent_name
        if conv_output_type:
            pb_span["attributes"]["gen_ai.output.type"] = conv_output_type

        if effective_capture_content:
            in_msgs, out_msgs = extract_turn_genai_messages(turn)
            if in_msgs:
                pb_span["attributes"]["gen_ai.input.messages"] = in_msgs
            if out_msgs:
                pb_span["attributes"]["gen_ai.output.messages"] = out_msgs

        # Customize Display Name for the turn root (readable by default, or strict OTel)
        if use_otel_span_names:
            pb_span["display_name"] = truncate_display_name(
                f"invoke_agent {turn_agent_name}" if turn_agent_name else "invoke_agent"
            )
        else:
            user_utterance = get_user_utterance(turn)
            if user_utterance and not redact_pii:
                pb_span["display_name"] = truncate_display_name(f"Turn {i + 1}: {user_utterance}")
            else:
                pb_span["display_name"] = truncate_display_name(f"Turn {i + 1}")

        # Enrich with CES Response Log metadata (supervisor detections, turnCompleted)
        ces_entry = ces_turn_logs.get(i + 1)
        if ces_entry is not None:
            ces_payload = ces_entry.get("jsonPayload", {})
            turn_completed = ces_payload.get("turnCompleted")
            if isinstance(turn_completed, bool):
                pb_span["attributes"]["turn_completed"] = turn_completed

            supervisor = ces_payload.get("supervisor")
            if isinstance(supervisor, dict):
                detections = supervisor.get("detections")
                if isinstance(detections, list) and len(detections) > 0:
                    pb_span["attributes"]["supervisor.has_issue"] = True
                    pb_span["attributes"]["supervisor.detection_count"] = len(detections)
                    for d_idx, det in enumerate(detections):
                        if isinstance(det, dict):
                            issue_type = det.get("issue_type")
                            if isinstance(issue_type, str):
                                pb_span["attributes"][
                                    f"supervisor.detection[{d_idx}].issue_type"
                                ] = truncate_str(issue_type, MAX_ATTRIBUTE_STRING_BYTES)
                            details = det.get("details")
                            if isinstance(details, str):
                                pb_span["attributes"][
                                    f"supervisor.detection[{d_idx}].details"
                                ] = (
                                    "<REDACTED>"
                                    if redact_pii
                                    else truncate_str(details, MAX_ATTRIBUTE_STRING_BYTES)
                                )

        spans.append(pb_span)

        # Map child spans recursively
        child_spans = turn_root_span.get("childSpans")
        turn_children: List[Dict[str, Any]] = []
        if isinstance(child_spans, list) and child_spans:
            turn_children = _convert_children(
                child_spans,
                project_id=project_id,
                trace_id=trace_id,
                parent_span_id=turn_span_id,
                fallback_start=pb_span["start_time"],
                redact_pii=redact_pii,
                span_id_overrides=async_overrides,
                converted=converted,
                parent_ces_span=turn_root_span,
                used_span_ids=used_span_ids,
                session_id=session_id,
                conv=conv,
                capture_content=effective_capture_content,
                use_otel_span_names=use_otel_span_names,
                parent_agent_name=turn_agent_name,
                agent_display_names=agent_display_names,
            )
            spans.extend(turn_children)

        # Aggregate LLM token usage onto the Turn and Conversation invoke_agent spans
        turn_in_tok = 0
        turn_out_tok = 0
        turn_has_in = False
        turn_has_out = False
        for child_span in turn_children:
            c_attrs = child_span.get("attributes") or {}
            if c_attrs.get("gen_ai.operation.name") not in ("realtime_inference", "generate_content"):
                continue
            if "gen_ai.usage.input_tokens" in c_attrs:
                turn_in_tok += int(c_attrs["gen_ai.usage.input_tokens"])
                turn_has_in = True
            if "gen_ai.usage.output_tokens" in c_attrs:
                turn_out_tok += int(c_attrs["gen_ai.usage.output_tokens"])
                turn_has_out = True
            if not conv_output_type and c_attrs.get("gen_ai.output.type") == "speech":
                pb_span["attributes"].setdefault("gen_ai.output.type", "speech")
                root_attrs.setdefault("gen_ai.output.type", "speech")

        if turn_has_in:
            pb_span["attributes"]["gen_ai.usage.input_tokens"] = turn_in_tok
            conv_input_tokens += turn_in_tok
            conv_has_input_tokens = True
        if turn_has_out:
            pb_span["attributes"]["gen_ai.usage.output_tokens"] = turn_out_tok
            conv_output_tokens += turn_out_tok
            conv_has_output_tokens = True

    if conv_has_input_tokens:
        root_attrs["gen_ai.usage.input_tokens"] = conv_input_tokens
    if conv_has_output_tokens:
        root_attrs["gen_ai.usage.output_tokens"] = conv_output_tokens

    # Re-parent each completed async tool span (the background run) under the scheduled span that
    # started it, so the trace shows Turn N -> Async Tool (scheduled) -> Async Tool (run).
    for done, sched in async_pairs:
        done_span = converted.get(id(done))
        sched_span = converted.get(id(sched))
        if done_span is not None and sched_span is not None:
            done_span["parent_span_id"] = sched_span["span_id"]
            if (
                "gen_ai.agent.name" not in done_span["attributes"]
                and "gen_ai.agent.name" in sched_span["attributes"]
            ):
                done_span["attributes"]["gen_ai.agent.name"] = sched_span["attributes"][
                    "gen_ai.agent.name"
                ]

    return spans


def datetime_to_unix_nano(dt: datetime) -> int:
    """Converts a datetime to exact Unix epoch nanoseconds without float precision loss."""
    utc_dt = dt.astimezone(timezone.utc) if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)
    delta = utc_dt - _UNIX_EPOCH
    return (delta.days * 86400 + delta.seconds) * 1_000_000_000 + delta.microseconds * 1_000


def extract_trace_id_from_span(span: Dict[str, Any]) -> str:
    """Returns the 32-hex-char trace ID from a normalized span dict."""
    trace_id = span.get("trace_id")
    if isinstance(trace_id, str) and trace_id:
        return trace_id
    match = _SPAN_NAME_TRACE_ID_RE.search(str(span.get("name", "")))
    if match:
        return match.group("trace_id")
    raise ValueError(f"Span is missing a valid trace_id: {span.get('name')!r}")


def _to_otlp_any_value_json(value: Any) -> Dict[str, Any]:
    """Formats a primitive or nested structured value into an OTLP/JSON AnyValue object."""
    if value is None:
        return {}
    if isinstance(value, bool):
        return {"boolValue": value}
    if isinstance(value, int):
        return {"intValue": str(value)}
    if isinstance(value, float) and math.isfinite(value):
        return {"doubleValue": value}
    if isinstance(value, (list, tuple)):
        return {"arrayValue": {"values": [_to_otlp_any_value_json(v) for v in value]}}
    if isinstance(value, dict):
        return {
            "kvlistValue": {
                "values": [
                    {"key": str(k), "value": _to_otlp_any_value_json(v)}
                    for k, v in value.items()
                ]
            }
        }
    return {"stringValue": truncate_str(str(value), MAX_ATTRIBUTE_STRING_BYTES)}


def format_span_for_otlp_json(span: Dict[str, Any]) -> Dict[str, Any]:
    """Formats a normalized span dictionary into an OTLP/JSON Span object."""
    attrs_json: List[Dict[str, Any]] = []
    for k, v in (span.get("attributes") or {}).items():
        if v is None:
            continue
        attrs_json.append({"key": str(k), "value": _to_otlp_any_value_json(v)})

    result: Dict[str, Any] = {
        "traceId": extract_trace_id_from_span(span),
        "spanId": span["span_id"],
        "name": truncate_display_name(span["display_name"]),
        "kind": int(span.get("kind") or OTLP_SPAN_KIND_INTERNAL),
        "startTimeUnixNano": str(datetime_to_unix_nano(span["start_time"])),
        "endTimeUnixNano": str(datetime_to_unix_nano(span["end_time"])),
    }
    if span.get("parent_span_id"):
        result["parentSpanId"] = span["parent_span_id"]
    if attrs_json:
        result["attributes"] = attrs_json

    status_obj = span.get("status")
    if isinstance(status_obj, dict) and status_obj.get("code"):
        status_json: Dict[str, Any] = {"code": OTLP_STATUS_CODE_ERROR}
        msg = status_obj.get("message")
        if isinstance(msg, str) and msg:
            status_json["message"] = truncate_str(msg, MAX_STATUS_MESSAGE_BYTES)
        result["status"] = status_json
    return result


def build_otlp_export_trace_request_json(
    spans: List[Dict[str, Any]],
    resource_attributes: Optional[Dict[str, Any]] = None,
    scope_name: str = "ces-tracer",
) -> Dict[str, Any]:
    """Builds an OTLP/JSON ExportTraceServiceRequest payload from normalized spans."""
    res_attrs_json: List[Dict[str, Any]] = []
    for k, v in (resource_attributes or {}).items():
        if v is None or v == "":
            continue
        res_attrs_json.append({"key": str(k), "value": _to_otlp_any_value_json(v)})

    resource_obj: Dict[str, Any] = {}
    if res_attrs_json:
        resource_obj["attributes"] = res_attrs_json

    return {
        "resourceSpans": [
            {
                "resource": resource_obj,
                "scopeSpans": [
                    {
                        "scope": {"name": scope_name},
                        "spans": [format_span_for_otlp_json(s) for s in spans],
                    }
                ],
            }
        ]
    }
