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

import base64
import json
import os
import sys
import types
import unittest
from unittest.mock import MagicMock, patch

# Add src/ to python path
src_dir = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "src"))
if src_dir not in sys.path:
    sys.path.insert(0, src_dir)

# Set environment variables before importing main
os.environ["PROJECT_ID"] = "default-df-proj"
os.environ["INITIAL_DELAY_SECONDS"] = "0"
os.environ["APP_CONFIGS"] = json.dumps(
    [
        {
            "conversation_profile": "projects/default-df-proj/locations/eu/conversationProfiles/static-prof-1",
            "ces_project_id": "static-ces-proj",
            "ces_location": "eu",
            "ces_app_id": "static-app-eu",
            "trace_project_id": "static-trace-proj",
        }
    ]
)


def _install_fallback_stubs_if_needed():
    """Installs lightweight module stubs if Flask or Google Cloud libraries are not installed locally."""
    try:
        import flask  # noqa: F401
    except ImportError:
        flask_mod = types.ModuleType("flask")
        flask_mod.request = MagicMock()

        class DummyFlask:
            def __init__(self, name):
                self.name = name

            def route(self, *args, **kwargs):
                def decorator(fn):
                    return fn

                return decorator

            def test_client(self):
                return None

        flask_mod.Flask = DummyFlask
        sys.modules["flask"] = flask_mod

    try:
        import google.auth  # noqa: F401
        import google.auth.transport.requests  # noqa: F401
    except ImportError:
        google_mod = sys.modules.setdefault("google", types.ModuleType("google"))
        auth_mod = types.ModuleType("google.auth")
        auth_mod.default = MagicMock(return_value=(MagicMock(), "default-df-proj"))
        transport_mod = types.ModuleType("google.auth.transport")
        requests_mod = types.ModuleType("google.auth.transport.requests")
        requests_mod.AuthorizedSession = MagicMock()
        google_mod.auth = auth_mod
        sys.modules["google.auth"] = auth_mod
        sys.modules["google.auth.transport"] = transport_mod
        sys.modules["google.auth.transport.requests"] = requests_mod

    try:
        import requests  # noqa: F401
    except ImportError:
        req_mod = types.ModuleType("requests")
        req_mod.Session = MagicMock
        sys.modules["requests"] = req_mod

    try:
        from opentelemetry.proto.collector.trace.v1 import trace_service_pb2  # noqa: F401
    except ImportError:
        class _DummyProto:
            STATUS_CODE_UNSET = 0
            STATUS_CODE_OK = 1
            STATUS_CODE_ERROR = 2
            SPAN_KIND_INTERNAL = 1
            SPAN_KIND_CLIENT = 3

            def __init__(self, **kwargs):
                self._fields = dict(kwargs)
                for k, v in kwargs.items():
                    setattr(self, k, v)

            def SerializeToString(self):
                return b"mock-otlp-protobuf"

            def ParseFromString(self, data):
                return len(data)

            def HasField(self, name):
                return name in self._fields

        for mod_name in (
            "opentelemetry",
            "opentelemetry.proto",
            "opentelemetry.proto.collector",
            "opentelemetry.proto.collector.trace",
            "opentelemetry.proto.collector.trace.v1",
            "opentelemetry.proto.collector.trace.v1.trace_service_pb2",
            "opentelemetry.proto.common",
            "opentelemetry.proto.common.v1",
            "opentelemetry.proto.common.v1.common_pb2",
            "opentelemetry.proto.resource",
            "opentelemetry.proto.resource.v1",
            "opentelemetry.proto.resource.v1.resource_pb2",
            "opentelemetry.proto.trace",
            "opentelemetry.proto.trace.v1",
            "opentelemetry.proto.trace.v1.trace_pb2",
        ):
            sys.modules.setdefault(mod_name, types.ModuleType(mod_name))

        ts_mod = sys.modules["opentelemetry.proto.collector.trace.v1.trace_service_pb2"]
        ts_mod.ExportTraceServiceRequest = _DummyProto
        ts_mod.ExportTraceServiceResponse = _DummyProto

        common_mod = sys.modules["opentelemetry.proto.common.v1.common_pb2"]
        common_mod.AnyValue = _DummyProto
        common_mod.ArrayValue = _DummyProto
        common_mod.InstrumentationScope = _DummyProto
        common_mod.KeyValue = _DummyProto
        common_mod.KeyValueList = _DummyProto

        res_mod = sys.modules["opentelemetry.proto.resource.v1.resource_pb2"]
        res_mod.Resource = _DummyProto

        trace_mod = sys.modules["opentelemetry.proto.trace.v1.trace_pb2"]
        trace_mod.ResourceSpans = _DummyProto
        trace_mod.ScopeSpans = _DummyProto
        trace_mod.Span = _DummyProto
        trace_mod.Status = _DummyProto


_install_fallback_stubs_if_needed()
import main  # noqa: E402


class TestCESTracerMain(unittest.TestCase):
    def setUp(self):
        main._profile_cache.clear()

    def _invoke_endpoint(self, payload):
        client = main.app.test_client()
        if client is not None:
            resp = client.post("/", json=payload)
            return resp.data.decode("utf-8"), resp.status_code
        with patch.object(main.request, "get_json", return_value=payload):
            result = main.handle_event()
            if isinstance(result, tuple):
                return str(result[0]), result[1]
            return str(result), 200

    @patch("main.write_trace_spans")
    @patch("main.fetch_conversation_logs")
    @patch("main.fetch_ces_conversation")
    @patch("main.fetch_conversation_profile")
    @patch("main.get_authorized_session")
    def test_handle_event_dynamic_conversation_profile_resolution(
        self,
        mock_auth_session,
        mock_fetch_profile,
        mock_fetch_conv,
        mock_conv_logs,
        mock_write_spans,
    ):
        mock_auth_session.return_value = (MagicMock(), "default-df-proj")
        mock_conv_logs.return_value = ([], [], [])
        mock_write_spans.return_value = True

        # ConversationProfile dynamically points to a CES App
        mock_fetch_profile.return_value = {
            "name": "projects/my-df-proj/locations/eu/conversationProfiles/dynamic-prof-1",
            "automatedAgentConfig": {
                "agent": "projects/my-ces-proj/locations/eu/apps/weather-eu"
            },
        }

        mock_fetch_conv.return_value = {
            "name": "projects/my-ces-proj/locations/eu/apps/weather-eu/conversations/sess-101",
            "turnCount": 1,
            "turns": [
                {
                    "messages": [{"role": "user", "chunks": [{"text": "Hello"}]}],
                    "rootSpan": {
                        "name": "TurnRoot",
                        "startTime": "2026-10-02T12:00:01Z",
                        "endTime": "2026-10-02T12:00:03Z",
                        "childSpans": [],
                    },
                }
            ],
        }

        payload = {
            "insertId": "evt-1",
            "timestamp": "2026-10-02T12:00:05Z",
            "severity": "INFO",
            "protoPayload": {
                "serviceName": "dialogflow.googleapis.com",
                "methodName": "google.cloud.dialogflow.v2beta1.Conversations.CompleteConversation",
                "resourceName": "projects/my-df-proj/locations/eu/conversations/sess-101",
                "response": {
                    "name": "projects/my-df-proj/locations/eu/conversations/sess-101",
                    "conversationProfile": "projects/my-df-proj/locations/eu/conversationProfiles/dynamic-prof-1",
                    "endTime": "2026-10-02T12:00:05Z",
                },
            },
        }

        body, status = self._invoke_endpoint(payload)
        self.assertEqual(status, 200)
        resp_json = json.loads(body)
        self.assertEqual(resp_json["status"], "ok")
        self.assertEqual(resp_json["session_id"], "sess-101")
        self.assertEqual(resp_json["trace_project_id"], "my-ces-proj")

        mock_fetch_conv.assert_called_once()
        mock_write_spans.assert_called_once()

    @patch("main.fetch_conversation_profile")
    @patch("main.fetch_conversation_logs")
    @patch("main.fetch_dialogflow_logs")
    @patch("main.get_authorized_session")
    def test_handle_event_skips_non_ces_dialogflow_cx_agent(
        self,
        mock_auth_session,
        mock_df_logs,
        mock_conv_logs,
        mock_fetch_profile,
    ):
        mock_auth_session.return_value = (MagicMock(), "default-df-proj")
        mock_df_logs.return_value = []
        mock_conv_logs.return_value = ([], [], [])

        # ConversationProfile points to a standard Dialogflow CX agent (/agents/), not a CES app (/apps/)
        mock_fetch_profile.return_value = {
            "name": "projects/my-df-proj/locations/eu/conversationProfiles/dfcx-prof-1",
            "automatedAgentConfig": {
                "agent": "projects/my-df-proj/locations/eu/agents/dfcx-agent-uuid"
            },
        }

        payload = {
            "insertId": "evt-dfcx",
            "timestamp": "2026-10-02T12:00:05Z",
            "protoPayload": {
                "serviceName": "dialogflow.googleapis.com",
                "methodName": "google.cloud.dialogflow.v2beta1.Conversations.CompleteConversation",
                "resourceName": "projects/my-df-proj/locations/eu/conversations/sess-dfcx-1",
                "response": {
                    "conversationProfile": "projects/my-df-proj/locations/eu/conversationProfiles/dfcx-prof-1"
                },
            },
        }

        body, status = self._invoke_endpoint(payload)
        self.assertEqual(status, 200)
        self.assertIn("Skipped non-CES conversation", body)
        mock_df_logs.assert_not_called()
        mock_conv_logs.assert_not_called()

    @patch("main.write_trace_spans")
    @patch("main.fetch_conversation_logs")
    @patch("main.fetch_ces_conversation")
    @patch("main.get_authorized_session")
    def test_handle_event_static_app_config_override(
        self,
        mock_auth_session,
        mock_fetch_conv,
        mock_conv_logs,
        mock_write_spans,
    ):
        mock_auth_session.return_value = (MagicMock(), "default-df-proj")
        mock_conv_logs.return_value = ([], [], [])
        mock_write_spans.return_value = True

        mock_fetch_conv.return_value = {
            "turnCount": 1,
            "turns": [
                {
                    "messages": [],
                    "rootSpan": {
                        "name": "TurnRoot",
                        "startTime": "2026-10-02T12:00:01Z",
                        "endTime": "2026-10-02T12:00:02Z",
                        "childSpans": [],
                    },
                }
            ],
        }

        # Matches static-prof-1 in APP_CONFIGS
        inner_event = {
            "insertId": "evt-static",
            "timestamp": "2026-10-02T12:00:05Z",
            "protoPayload": {
                "serviceName": "dialogflow.googleapis.com",
                "methodName": "google.cloud.dialogflow.v2beta1.Conversations.CompleteConversation",
                "resourceName": "projects/default-df-proj/locations/eu/conversations/sess-static-1",
                "response": {
                    "conversationProfile": "projects/default-df-proj/locations/eu/conversationProfiles/static-prof-1"
                },
            },
        }
        encoded = base64.b64encode(json.dumps(inner_event).encode("utf-8")).decode("utf-8")
        pubsub_payload = {"message": {"data": encoded}}

        body, status = self._invoke_endpoint(pubsub_payload)
        self.assertEqual(status, 200)
        resp_json = json.loads(body)
        self.assertEqual(resp_json["trace_project_id"], "static-trace-proj")
        mock_fetch_conv.assert_called_once_with(
            unittest.mock.ANY,
            project_id="static-ces-proj",
            location="eu",
            app_id="static-app-eu",
            session_id="sess-static-1",
        )


class TestIdempotencyGuard(unittest.TestCase):
    """Tests for the best-effort Cloud Trace idempotency guard."""

    def setUp(self):
        main._profile_cache.clear()

    _invoke_endpoint = TestCESTracerMain._invoke_endpoint

    @staticmethod
    def _audit_event(session_id):
        return {
            "insertId": f"evt-{session_id}",
            "timestamp": "2026-10-02T12:00:05Z",
            "protoPayload": {
                "serviceName": "dialogflow.googleapis.com",
                "methodName": "google.cloud.dialogflow.v2beta1.Conversations.CompleteConversation",
                "resourceName": f"projects/default-df-proj/locations/eu/conversations/{session_id}",
                "response": {
                    "conversationProfile": "projects/default-df-proj/locations/eu/conversationProfiles/static-prof-1"
                },
            },
        }

    @staticmethod
    def _conv():
        return {
            "turns": [
                {
                    "messages": [],
                    "rootSpan": {
                        "name": "TurnRoot",
                        "startTime": "2026-10-02T12:00:01Z",
                        "endTime": "2026-10-02T12:00:02Z",
                        "childSpans": [],
                    },
                }
            ]
        }

    @staticmethod
    def _resp(status_code, body=None):
        resp = MagicMock()
        resp.status_code = status_code
        resp.json.return_value = body or {}
        resp.text = json.dumps(body or {})
        return resp

    def test_trace_exists_true_when_root_span_present(self):
        session = MagicMock()
        session.get.return_value = self._resp(
            200, {"spans": [{"name": "Turn 1: hi"}, {"name": "Conversation: sess-1"}]}
        )
        self.assertTrue(main.trace_exists(session, "proj", "abc", "sess-1"))

    def test_trace_exists_matches_root_span_id_when_otel_span_names_enabled(self):
        from transform import hash_to_span_id

        session = MagicMock()
        root_id_hex = hash_to_span_id("sess-otel-1")
        root_id_dec = str(int(root_id_hex, 16))
        # Cloud Trace v1 returns spanId as a decimal uint64 string even when display name is invoke_agent
        session.get.return_value = self._resp(
            200, {"spans": [{"name": "invoke_agent root_agent", "spanId": root_id_dec}]}
        )
        self.assertTrue(main.trace_exists(session, "proj", "abc", "sess-otel-1"))
        session.get.return_value = self._resp(
            200, {"spans": [{"name": "invoke_agent root_agent", "spanId": root_id_hex}]}
        )
        self.assertTrue(main.trace_exists(session, "proj", "abc", "sess-otel-1"))

    def test_trace_exists_false_when_root_span_missing(self):
        session = MagicMock()
        session.get.return_value = self._resp(200, {"spans": [{"name": "Turn 1: hi"}]})
        self.assertFalse(main.trace_exists(session, "proj", "abc", "sess-1"))

    def test_trace_exists_false_on_404(self):
        session = MagicMock()
        session.get.return_value = self._resp(404)
        self.assertFalse(main.trace_exists(session, "proj", "abc", "sess-1"))

    def test_trace_exists_fails_open_on_error_status_and_exception(self):
        session = MagicMock()
        session.get.return_value = self._resp(403, {"error": "denied"})
        self.assertFalse(main.trace_exists(session, "proj", "abc", "sess-1"))
        session.get.side_effect = RuntimeError("boom")
        self.assertFalse(main.trace_exists(session, "proj", "abc", "sess-1"))

    @patch("main.write_trace_spans")
    @patch("main.fetch_conversation_logs", return_value=([], [], []))
    @patch("main.fetch_ces_conversation")
    @patch("main.trace_exists", return_value=True)
    @patch("main.fetch_dialogflow_logs", return_value=[])
    @patch("main.get_authorized_session")
    def test_skips_when_trace_already_exists(
        self, mock_auth, mock_df_logs, mock_exists, mock_fetch_conv, mock_conv_logs, mock_write
    ):
        mock_auth.return_value = (MagicMock(), "default-df-proj")
        body, status = self._invoke_endpoint(self._audit_event("sess-dup"))
        self.assertEqual(status, 200)
        self.assertIn("already exists", body)
        mock_exists.assert_called_once()
        mock_df_logs.assert_not_called()
        mock_conv_logs.assert_not_called()
        mock_fetch_conv.assert_not_called()
        mock_write.assert_not_called()

    @patch("main.write_trace_spans", return_value=True)
    @patch("main.fetch_conversation_logs", return_value=([], [], []))
    @patch("main.fetch_ces_conversation")
    @patch("main.trace_exists", return_value=False)
    @patch("main.get_authorized_session")
    def test_writes_when_trace_missing(
        self, mock_auth, mock_exists, mock_fetch_conv, _mock_conv_logs, mock_write
    ):
        mock_auth.return_value = (MagicMock(), "default-df-proj")
        mock_fetch_conv.return_value = self._conv()
        body, status = self._invoke_endpoint(self._audit_event("sess-new"))
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)["status"], "ok")
        mock_exists.assert_called_once()
        mock_write.assert_called_once()

    @patch("main.write_trace_spans", return_value=True)
    @patch("main.fetch_conversation_logs", return_value=([], [], []))
    @patch("main.fetch_ces_conversation")
    @patch("main.trace_exists", return_value=True)
    @patch("main.get_authorized_session")
    def test_force_direct_invocation_bypasses_guard(
        self, mock_auth, mock_exists, mock_fetch_conv, _mock_conv_logs, mock_write
    ):
        mock_auth.return_value = (MagicMock(), "default-df-proj")
        mock_fetch_conv.return_value = self._conv()
        payload = {
            "session_id": "sess-force",
            "project_id": "static-ces-proj",
            "location": "eu",
            "app_id": "static-app-eu",
            "force": True,
        }
        body, status = self._invoke_endpoint(payload)
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)["status"], "ok")
        mock_exists.assert_not_called()
        mock_write.assert_called_once()


class TestTraceWriteErrorHandling(unittest.TestCase):
    """Non-retryable 400s are acknowledged (200); other errors stay retryable (500)."""

    def setUp(self):
        main._profile_cache.clear()

    _invoke_endpoint = TestCESTracerMain._invoke_endpoint
    _audit_event = staticmethod(TestIdempotencyGuard._audit_event)
    _conv = staticmethod(TestIdempotencyGuard._conv)

    def _run_with_write_error(self, error):
        with patch("main.get_authorized_session", return_value=(MagicMock(), "default-df-proj")), \
                patch("main.trace_exists", return_value=False), \
                patch("main.fetch_ces_conversation", return_value=self._conv()), \
                patch("main.fetch_conversation_logs", return_value=([], [], [])), \
                patch("main.write_trace_spans", side_effect=error) as mock_write:
            body, status = self._invoke_endpoint(self._audit_event("sess-err"))
            mock_write.assert_called_once()
            return body, status

    def test_invalid_argument_400_is_acknowledged(self):
        body, status = self._run_with_write_error(main.OtlpPermanentError("HTTP 400 Bad Request"))
        self.assertEqual(status, 200)
        self.assertIn("Non-retryable error exporting traces via OTLP", body)

    def test_retryable_429_returns_500(self):
        body, status = self._run_with_write_error(main.OtlpRetryableError("HTTP 429 Quota exceeded"))
        self.assertEqual(status, 500)
        self.assertIn("Failed exporting traces via OTLP", body)

    def test_unexpected_exception_returns_500(self):
        body, status = self._run_with_write_error(RuntimeError("connection reset"))
        self.assertEqual(status, 500)
        self.assertIn("Failed exporting traces via OTLP", body)


class TestProjectNumberNormalization(unittest.TestCase):
    """CES agent references may use project numbers; Logging and Trace need project IDs."""

    def setUp(self):
        main._profile_cache.clear()
        main._project_id_cache.clear()

    _invoke_endpoint = TestCESTracerMain._invoke_endpoint
    _conv = staticmethod(TestIdempotencyGuard._conv)
    _resp = staticmethod(TestIdempotencyGuard._resp)

    def test_project_id_is_returned_unchanged_without_lookup(self):
        session = MagicMock()
        self.assertEqual(main.normalize_project_id(session, "my-proj"), "my-proj")
        session.get.assert_not_called()

    def test_project_number_is_resolved_and_cached(self):
        session = MagicMock()
        session.get.return_value = self._resp(200, {"name": "projects/123", "projectId": "my-proj"})
        self.assertEqual(main.normalize_project_id(session, "123"), "my-proj")
        self.assertEqual(main.normalize_project_id(session, "123"), "my-proj")
        session.get.assert_called_once()
        self.assertIn("/v3/projects/123", session.get.call_args[0][0])

    def test_permanent_lookup_failure_returns_none(self):
        for code in (403, 404):
            main._project_id_cache.clear()
            session = MagicMock()
            session.get.return_value = self._resp(code, {"error": "nope"})
            self.assertIsNone(main.normalize_project_id(session, "123"))

    def test_transient_lookup_failure_raises(self):
        session = MagicMock()
        session.get.return_value = self._resp(503, {"error": "unavailable"})
        with self.assertRaises(main.TransientLookupError):
            main.normalize_project_id(session, "123")
        session.get.side_effect = RuntimeError("timeout")
        with self.assertRaises(main.TransientLookupError):
            main.normalize_project_id(session, "123")

    @staticmethod
    def _numeric_agent_event():
        return {
            "insertId": "evt-num",
            "timestamp": "2026-10-26T16:02:19Z",
            "protoPayload": {
                "serviceName": "dialogflow.googleapis.com",
                "methodName": "google.cloud.dialogflow.v2beta1.Conversations.CompleteConversation",
                "resourceName": "projects/my-proj/locations/us/conversations/sess-num",
                "response": {
                    "conversationProfile": "projects/my-proj/locations/us/conversationProfiles/chat-prof"
                },
            },
        }

    def _numeric_profile(self):
        return {
            "name": "projects/my-proj/locations/us/conversationProfiles/chat-prof",
            "automatedAgentConfig": {
                "agent": "projects/123456789012/locations/us/apps/chat-app/deployments/d1"
            },
        }

    def test_handler_uses_resolved_project_id_for_logs_and_trace(self):
        with patch("main.get_authorized_session", return_value=(MagicMock(), "my-proj")), \
                patch("main.fetch_conversation_profile", return_value=self._numeric_profile()), \
                patch("main.normalize_project_id", side_effect=lambda s, p: "my-proj" if p == "123456789012" else p), \
                patch("main.trace_exists", return_value=False) as mock_exists, \
                patch("main.fetch_ces_conversation", return_value=self._conv()) as mock_conv, \
                patch("main.fetch_conversation_logs", return_value=([], [], [])) as mock_conv_logs, \
                patch("main.write_trace_spans", return_value=True) as mock_write:
            body, status = self._invoke_endpoint(self._numeric_agent_event())
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)["trace_project_id"], "my-proj")
        self.assertEqual(mock_conv.call_args.kwargs["project_id"], "my-proj")
        self.assertEqual(mock_conv_logs.call_args.kwargs["ces_project_id"], "my-proj")
        self.assertEqual(mock_exists.call_args[0][1], "my-proj")
        self.assertEqual(mock_write.call_args[0][0], "my-proj")

    def test_handler_acks_when_project_number_unresolvable(self):
        with patch("main.get_authorized_session", return_value=(MagicMock(), "my-proj")), \
                patch("main.fetch_dialogflow_logs", return_value=[]), \
                patch("main.fetch_conversation_profile", return_value=self._numeric_profile()), \
                patch("main.normalize_project_id", return_value=None), \
                patch("main.write_trace_spans") as mock_write:
            body, status = self._invoke_endpoint(self._numeric_agent_event())
        self.assertEqual(status, 200)
        self.assertIn("Unresolvable project number", body)
        mock_write.assert_not_called()

    def test_handler_retries_on_transient_lookup_error(self):
        with patch("main.get_authorized_session", return_value=(MagicMock(), "my-proj")), \
                patch("main.fetch_dialogflow_logs", return_value=[]), \
                patch("main.fetch_conversation_profile", return_value=self._numeric_profile()), \
                patch("main.normalize_project_id", side_effect=main.TransientLookupError("503")), \
                patch("main.write_trace_spans") as mock_write:
            body, status = self._invoke_endpoint(self._numeric_agent_event())
        self.assertEqual(status, 500)
        mock_write.assert_not_called()


class TestOtlpExport(unittest.TestCase):
    """Tests for OTLP/HTTP endpoint resolution, serialization, auth routing, TLS, and errors."""

    def setUp(self):
        main._profile_cache.clear()

    _invoke_endpoint = TestCESTracerMain._invoke_endpoint
    _audit_event = staticmethod(TestIdempotencyGuard._audit_event)
    _conv = staticmethod(TestIdempotencyGuard._conv)

    @staticmethod
    def _sample_span(status=None):
        from datetime import datetime, timezone

        t0 = datetime(2026, 12, 9, 16, 6, 57, tzinfo=timezone.utc)
        t1 = datetime(2026, 12, 9, 16, 6, 58, tzinfo=timezone.utc)
        span = {
            "name": "projects/p/traces/00000000000000000000000000000001/spans/0000000000000001",
            "trace_id": "00000000000000000000000000000001",
            "span_id": "0000000000000001",
            "parent_span_id": "",
            "display_name": "OpenApiTool (fetch_customer_profile)",
            "start_time": t0,
            "end_time": t1,
            "attributes": {"type": "OpenApiTool", "latency_s": 1.25},
        }
        if status is not None:
            span["status"] = status
        return span

    def test_resolve_otlp_traces_endpoint_precedence(self):
        self.assertEqual(
            main.resolve_otlp_traces_endpoint(traces_endpoint="", base_endpoint=""),
            "https://telemetry.googleapis.com/v1/traces",
        )
        self.assertEqual(
            main.resolve_otlp_traces_endpoint(traces_endpoint="", base_endpoint="http://10.0.0.5:4318"),
            "http://10.0.0.5:4318/v1/traces",
        )
        self.assertEqual(
            main.resolve_otlp_traces_endpoint(traces_endpoint="", base_endpoint="https://otel.internal:4318/v1/traces/"),
            "https://otel.internal:4318/v1/traces",
        )
        # Signal-specific endpoint is used verbatim and takes precedence over base endpoint
        self.assertEqual(
            main.resolve_otlp_traces_endpoint(
                traces_endpoint="https://collector.internal/custom/traces",
                base_endpoint="http://10.0.0.5:4318",
            ),
            "https://collector.internal/custom/traces",
        )

    def test_is_gcp_telemetry_endpoint(self):
        self.assertTrue(main.is_gcp_telemetry_endpoint("https://telemetry.googleapis.com/v1/traces"))
        self.assertTrue(main.is_gcp_telemetry_endpoint("https://europe-west1-telemetry.googleapis.com/v1/traces"))
        self.assertFalse(main.is_gcp_telemetry_endpoint("http://10.0.0.5:4318/v1/traces"))
        self.assertFalse(main.is_gcp_telemetry_endpoint("https://telemetry.googleapis.com.evil.com/v1/traces"))

    def test_to_otlp_protobuf_span_maps_ids_status_and_attributes(self):
        with patch.object(main, "Span", side_effect=lambda **kw: kw), \
                patch.object(main, "Status", side_effect=lambda **kw: kw) as mock_status_cls:
            mock_status_cls.STATUS_CODE_ERROR = 2

            ok_kw = main._to_otlp_protobuf_span(self._sample_span())
            self.assertEqual(ok_kw["trace_id"], bytes.fromhex("00000000000000000000000000000001"))
            self.assertEqual(ok_kw["span_id"], bytes.fromhex("0000000000000001"))
            self.assertNotIn("parent_span_id", ok_kw)
            self.assertNotIn("status", ok_kw)

            err_kw = main._to_otlp_protobuf_span(
                self._sample_span(status={"code": 7, "message": "blocked by VPC-SC"})
            )
            self.assertEqual(err_kw["status"], {"code": 2, "message": "blocked by VPC-SC"})

    def test_write_trace_spans_uses_adc_and_strict_tls_for_gcp_telemetry(self):
        mock_auth_session = MagicMock()
        resp = MagicMock(status_code=200, content=b"", text="")
        mock_auth_session.post.return_value = resp
        mock_plain_session = MagicMock()

        with patch.object(main, "OTEL_EXPORTER_OTLP_TRACES_ENDPOINT", ""), \
                patch.object(main, "OTEL_EXPORTER_OTLP_ENDPOINT", ""), \
                patch.object(main, "OTEL_EXPORTER_OTLP_PROTOCOL", "http/protobuf"), \
                patch.object(main, "OTEL_EXPORTER_OTLP_INSECURE", True), \
                patch("main.get_authorized_session", return_value=(mock_auth_session, "p")), \
                patch("main.get_otlp_session", return_value=mock_plain_session):
            self.assertTrue(main.write_trace_spans("my-proj", [self._sample_span()]))

        mock_plain_session.post.assert_not_called()
        mock_auth_session.post.assert_called_once()
        call_args = mock_auth_session.post.call_args
        self.assertEqual(call_args[0][0], "https://telemetry.googleapis.com/v1/traces")
        self.assertEqual(call_args.kwargs["headers"]["Content-Type"], "application/x-protobuf")
        # Insecure flag MUST be ignored for Google Cloud Telemetry API
        self.assertTrue(call_args.kwargs["verify"])

    def test_write_trace_spans_custom_vpc_collector_sends_no_gcp_auth_and_honors_insecure(self):
        mock_auth_session = MagicMock()
        mock_plain_session = MagicMock()
        resp = MagicMock(status_code=200, content=b"{}", text="{}")
        resp.json.return_value = {}
        mock_plain_session.post.return_value = resp

        with patch.object(main, "OTEL_EXPORTER_OTLP_TRACES_ENDPOINT", ""), \
                patch.object(main, "OTEL_EXPORTER_OTLP_ENDPOINT", "https://otel-collector.internal:4318"), \
                patch.object(main, "OTEL_EXPORTER_OTLP_PROTOCOL", "http/json"), \
                patch.object(main, "OTEL_EXPORTER_OTLP_INSECURE", True), \
                patch("main.get_authorized_session", return_value=(mock_auth_session, "p")), \
                patch("main.get_otlp_session", return_value=mock_plain_session):
            self.assertTrue(main.write_trace_spans("my-proj", [self._sample_span()]))

        mock_auth_session.post.assert_not_called()
        mock_plain_session.post.assert_called_once()
        call_args = mock_plain_session.post.call_args
        self.assertEqual(call_args[0][0], "https://otel-collector.internal:4318/v1/traces")
        self.assertEqual(call_args.kwargs["headers"], {"Content-Type": "application/json"})
        self.assertFalse(call_args.kwargs["verify"])
        sent_payload = json.loads(call_args.kwargs["data"].decode("utf-8"))
        self.assertEqual(
            sent_payload["resourceSpans"][0]["scopeSpans"][0]["spans"][0]["name"],
            "OpenApiTool (fetch_customer_profile)",
        )

    def test_write_trace_spans_classifies_permanent_vs_retryable_http_errors(self):
        mock_plain_session = MagicMock()
        with patch.object(main, "OTEL_EXPORTER_OTLP_ENDPOINT", "http://10.0.0.5:4318"), \
                patch.object(main, "OTEL_EXPORTER_OTLP_PROTOCOL", "http/json"), \
                patch("main.get_otlp_session", return_value=mock_plain_session):
            for permanent_code in (400, 413, 422):
                mock_plain_session.post.return_value = MagicMock(status_code=permanent_code, text="bad payload")
                with self.assertRaises(main.OtlpPermanentError):
                    main.write_trace_spans("my-proj", [self._sample_span()])

            for retryable_code in (401, 429, 500, 503):
                mock_plain_session.post.return_value = MagicMock(status_code=retryable_code, text="try later")
                with self.assertRaises(main.OtlpRetryableError):
                    main.write_trace_spans("my-proj", [self._sample_span()])

            mock_plain_session.post.side_effect = RuntimeError("TLS handshake failed")
            with self.assertRaises(main.OtlpRetryableError):
                main.write_trace_spans("my-proj", [self._sample_span()])

    def test_custom_otlp_endpoint_skips_cloud_trace_idempotency_guard(self):
        with patch.object(main, "OTEL_EXPORTER_OTLP_ENDPOINT", "http://10.0.0.5:4318"), \
                patch("main.get_authorized_session", return_value=(MagicMock(), "default-df-proj")), \
                patch("main.trace_exists") as mock_exists, \
                patch("main.fetch_ces_conversation", return_value=self._conv()), \
                patch("main.fetch_conversation_logs", return_value=([], [], [])), \
                patch("main.write_trace_spans", return_value=True) as mock_write:
            body, status = self._invoke_endpoint(self._audit_event("sess-custom-otlp"))
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)["status"], "ok")
        mock_exists.assert_not_called()
        mock_write.assert_called_once()

    def test_to_otlp_any_value_handles_nested_lists_and_dicts(self):
        any_val = main._to_otlp_any_value(
            {"messages": [{"role": "user", "score": 0.5, "ok": True, "empty": None}]}
        )
        self.assertIsNotNone(any_val)
        # Works with both real opentelemetry-proto and fallback _DummyProto
        if hasattr(any_val, "kvlist_value"):
            kv_list = any_val.kvlist_value.values
            self.assertEqual(len(kv_list), 1)
            self.assertEqual(kv_list[0].key, "messages")
            arr_vals = kv_list[0].value.array_value.values
            self.assertEqual(len(arr_vals), 1)
            nested = {kv.key: kv.value for kv in arr_vals[0].kvlist_value.values}
            self.assertEqual(nested["role"].string_value, "user")
            self.assertEqual(nested["score"].double_value, 0.5)
            self.assertTrue(nested["ok"].bool_value)

    def test_write_trace_spans_includes_main_agent_resource_attributes(self):
        mock_plain_session = MagicMock()
        resp = MagicMock(status_code=200, content=b"{}", text="{}")
        resp.json.return_value = {}
        mock_plain_session.post.return_value = resp

        with patch.object(main, "OTEL_EXPORTER_OTLP_TRACES_ENDPOINT", ""), \
                patch.object(main, "OTEL_EXPORTER_OTLP_ENDPOINT", "http://10.0.0.5:4318"), \
                patch.object(main, "OTEL_EXPORTER_OTLP_PROTOCOL", "http/json"), \
                patch("main.get_otlp_session", return_value=mock_plain_session):
            self.assertTrue(
                main.write_trace_spans(
                    "my-proj",
                    [self._sample_span()],
                    extra_resource_attributes={
                        "gen_ai.main_agent.id": "projects/p/locations/eu/apps/app1/agents/root_agent",
                        "gen_ai.main_agent.name": "root_agent",
                    },
                )
            )
        sent = json.loads(mock_plain_session.post.call_args.kwargs["data"].decode("utf-8"))
        res_map = {
            kv["key"]: kv["value"]
            for kv in sent["resourceSpans"][0]["resource"]["attributes"]
        }
        self.assertEqual(
            res_map["gen_ai.main_agent.id"],
            {"stringValue": "projects/p/locations/eu/apps/app1/agents/root_agent"},
        )
        self.assertEqual(res_map["gen_ai.main_agent.name"], {"stringValue": "root_agent"})

    def test_parse_session_variable_attributes(self):
        self.assertEqual(main.parse_session_variable_attributes(""), {})
        self.assertEqual(main.parse_session_variable_attributes("   "), {})
        self.assertEqual(main.parse_session_variable_attributes("{not-json"), {})
        self.assertEqual(main.parse_session_variable_attributes('["route"]'), {})
        self.assertEqual(
            main.parse_session_variable_attributes(
                json.dumps(
                    {
                        " x-headers.x-call-correlation-id ": " call.correlation_id ",
                        "route": "ces.route",
                        "  ": "ignored",
                        "fallback_var": "",
                    }
                )
            ),
            {
                "x-headers.x-call-correlation-id": "call.correlation_id",
                "route": "ces.route",
                "fallback_var": "",
            },
        )

    def test_handle_event_forwards_session_variable_attributes_to_root_span(self):
        conv = self._conv()
        conv["turns"] = [
            {
                "messages": [
                    {
                        "role": "user",
                        "chunks": [
                            {
                                "defaultVariables": {
                                    "x-headers": {"X-Call-Correlation-Id": "corr-999"},
                                    "route": "billing",
                                    "unlisted_pii": "secret-value",
                                }
                            }
                        ],
                    }
                ],
                "rootSpan": {
                    "name": "Turn",
                    "startTime": "2026-10-02T10:00:01Z",
                    "endTime": "2026-10-02T10:00:04Z",
                    "attributes": {},
                    "childSpans": [],
                },
            }
        ]
        with patch.object(main, "REDACT_PII", True), \
                patch.object(
                    main,
                    "SESSION_VARIABLE_ATTRIBUTES",
                    {
                        "x-headers.x-call-correlation-id": "call.correlation_id",
                        "route": "ces.route",
                    },
                ), \
                patch("main.get_authorized_session", return_value=(MagicMock(), "default-df-proj")), \
                patch("main.trace_exists", return_value=False), \
                patch("main.fetch_ces_conversation", return_value=conv), \
                patch("main.fetch_conversation_logs", return_value=([], [], [])), \
                patch("main.write_trace_spans", return_value=True) as mock_write:
            body, status = self._invoke_endpoint(self._audit_event("sess-var-attrs"))

        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)["status"], "ok")
        written_spans = mock_write.call_args[0][1]
        root_span = next(s for s in written_spans if s["parent_span_id"] == "")
        self.assertEqual(root_span["attributes"]["call.correlation_id"], "corr-999")
        self.assertEqual(root_span["attributes"]["ces.route"], "billing")
        self.assertNotIn("secret-value", json.dumps(root_span["attributes"]))

    def test_fetch_ces_agent_display_names_paginates_caches_and_fails_open(self):
        main._agent_display_names_cache.clear()
        mock_session = MagicMock()
        page1 = MagicMock(status_code=200)
        page1.json.return_value = {
            "agents": [
                {
                    "name": "projects/my-proj/locations/eu/apps/app-1/agents/uuid-root",
                    "displayName": "Root Agent",
                }
            ],
            "nextPageToken": "tok-2",
        }
        page2 = MagicMock(status_code=200)
        page2.json.return_value = {
            "agents": [
                {
                    "name": "projects/my-proj/locations/eu/apps/app-1/agents/uuid-sub",
                    "displayName": "Support Agent",
                }
            ],
        }
        mock_session.get.side_effect = [page1, page2]

        result1 = main.fetch_ces_agent_display_names(mock_session, "my-proj", "eu", "app-1")
        self.assertEqual(result1["uuid-root"], "Root Agent")
        self.assertEqual(
            result1["projects/my-proj/locations/eu/apps/app-1/agents/uuid-root"],
            "Root Agent",
        )
        self.assertEqual(result1["uuid-sub"], "Support Agent")
        self.assertEqual(mock_session.get.call_count, 2)

        # Second call within TTL hits in-memory cache (no additional HTTP requests)
        result2 = main.fetch_ces_agent_display_names(mock_session, "my-proj", "eu", "app-1")
        self.assertEqual(result2, result1)
        self.assertEqual(mock_session.get.call_count, 2)

        # Non-200 response fails open returning {} and does not cache the failure
        err_session = MagicMock()
        err_session.get.return_value = MagicMock(status_code=403, text="denied")
        self.assertEqual(
            main.fetch_ces_agent_display_names(err_session, "my-proj", "eu", "app-err"), {}
        )
        self.assertNotIn(("my-proj", "eu", "app-err"), main._agent_display_names_cache)
        main._agent_display_names_cache.clear()

    def test_handle_event_resolves_uuid_agents_on_resource_and_mcptool_spans(self):
        root_uuid = "11111111-2222-3333-4444-555555555555"
        sub_uuid = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
        conv = self._conv()
        conv["entryAgent"] = f"projects/999999/locations/eu/apps/static-app-eu/agents/{root_uuid}"
        conv["turns"] = [
            {
                "messages": [],
                "rootSpan": {
                    "name": "Turn",
                    "startTime": "2026-10-02T10:00:01Z",
                    "endTime": "2026-10-02T10:00:05Z",
                    "childSpans": [
                        {
                            "name": "Callback",
                            "startTime": "2026-10-02T10:00:01Z",
                            "endTime": "2026-10-02T10:00:04Z",
                            "attributes": {"stage": "BeforeAgent", "agent": sub_uuid},
                            "childSpans": [
                                {
                                    "name": "Tool",
                                    "startTime": "2026-10-02T10:00:02Z",
                                    "endTime": "2026-10-02T10:00:03Z",
                                    "attributes": {"type": "McpTool", "name": "check_account"},
                                }
                            ],
                        }
                    ],
                },
            }
        ]
        agent_map = {
            root_uuid: "Main Concierge",
            sub_uuid: "Accounts Specialist",
        }
        with patch("main.get_authorized_session", return_value=(MagicMock(), "default-df-proj")), \
                patch("main.trace_exists", return_value=False), \
                patch("main.fetch_ces_conversation", return_value=conv), \
                patch("main.fetch_ces_agent_display_names", return_value=agent_map), \
                patch("main.fetch_conversation_logs", return_value=([], [], [])), \
                patch("main.write_trace_spans", return_value=True) as mock_write:
            body, status = self._invoke_endpoint(self._audit_event("sess-uuid-mcp"))

        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)["status"], "ok")
        written_spans = mock_write.call_args[0][1]
        res_attrs = mock_write.call_args.kwargs["extra_resource_attributes"]
        self.assertEqual(res_attrs["gen_ai.main_agent.name"], "Main Concierge")
        root_span = next(s for s in written_spans if s["parent_span_id"] == "")
        mcp_span = next(s for s in written_spans if s["display_name"] == "McpTool (check_account)")
        self.assertEqual(root_span["attributes"]["gen_ai.agent.name"], "Main Concierge")
        self.assertEqual(mcp_span["attributes"]["gen_ai.agent.name"], "Accounts Specialist")


class TestHandleEventShortCircuiting(unittest.TestCase):
    """Verify handle_event avoids Cloud Logging reads and sleeps when skipping or duplicating work."""

    def setUp(self):
        main._profile_cache.clear()
        main._project_id_cache.clear()
        main._agent_display_names_cache.clear()

    _invoke_endpoint = TestCESTracerMain._invoke_endpoint
    _audit_event = staticmethod(TestIdempotencyGuard._audit_event)
    _conv = staticmethod(TestIdempotencyGuard._conv)

    def test_non_ces_skips_without_sleep_or_logging_reads(self):
        dfcx_profile = {
            "name": "projects/my-df-proj/locations/eu/conversationProfiles/dfcx-prof-fast",
            "automatedAgentConfig": {
                "agent": "projects/my-df-proj/locations/eu/agents/dfcx-agent-uuid"
            },
        }
        payload = {
            "insertId": "evt-dfcx-fast",
            "timestamp": "2026-10-02T12:00:05Z",
            "protoPayload": {
                "serviceName": "dialogflow.googleapis.com",
                "methodName": "google.cloud.dialogflow.v2beta1.Conversations.CompleteConversation",
                "resourceName": "projects/my-df-proj/locations/eu/conversations/sess-dfcx-fast",
                "response": {
                    "conversationProfile": dfcx_profile["name"],
                },
            },
        }
        with patch.object(main, "INITIAL_DELAY_SECONDS", 2.0), \
                patch("main.time.sleep") as mock_sleep, \
                patch("main.get_authorized_session", return_value=(MagicMock(), "default-df-proj")), \
                patch("main.fetch_conversation_profile", return_value=dfcx_profile), \
                patch("main.fetch_dialogflow_logs") as mock_df_logs, \
                patch("main.fetch_conversation_logs") as mock_conv_logs, \
                patch("main.fetch_ces_conversation") as mock_conv:
            body, status = self._invoke_endpoint(payload)

        self.assertEqual(status, 200)
        self.assertIn("Skipped non-CES conversation", body)
        mock_sleep.assert_not_called()
        mock_df_logs.assert_not_called()
        mock_conv_logs.assert_not_called()
        mock_conv.assert_not_called()

    def test_duplicate_trace_skips_without_sleep_or_logging_reads(self):
        with patch.object(main, "INITIAL_DELAY_SECONDS", 2.0), \
                patch("main.time.sleep") as mock_sleep, \
                patch("main.get_authorized_session", return_value=(MagicMock(), "default-df-proj")), \
                patch("main.trace_exists", return_value=True) as mock_exists, \
                patch("main.fetch_dialogflow_logs") as mock_df_logs, \
                patch("main.fetch_conversation_logs") as mock_conv_logs, \
                patch("main.fetch_ces_conversation") as mock_conv:
            body, status = self._invoke_endpoint(self._audit_event("sess-dup-fast"))

        self.assertEqual(status, 200)
        self.assertIn("already exists", body)
        mock_exists.assert_called_once()
        mock_sleep.assert_not_called()
        mock_df_logs.assert_not_called()
        mock_conv_logs.assert_not_called()
        mock_conv.assert_not_called()

    def test_missing_or_empty_ces_conversation_skips_without_sleep_or_logging_reads(self):
        for conv_result, expected_msg in (
            (None, "not found"),
            ({"turnCount": 0, "turns": []}, "No turns"),
        ):
            with patch.object(main, "INITIAL_DELAY_SECONDS", 2.0), \
                    patch("main.time.sleep") as mock_sleep, \
                    patch("main.get_authorized_session", return_value=(MagicMock(), "default-df-proj")), \
                    patch("main.trace_exists", return_value=False), \
                    patch("main.fetch_ces_conversation", return_value=conv_result), \
                    patch("main.fetch_dialogflow_logs") as mock_df_logs, \
                    patch("main.fetch_conversation_logs") as mock_conv_logs, \
                    patch("main.write_trace_spans") as mock_write:
                body, status = self._invoke_endpoint(self._audit_event("sess-empty"))

            self.assertEqual(status, 200)
            self.assertIn(expected_msg, body)
            mock_sleep.assert_not_called()
            mock_df_logs.assert_not_called()
            mock_conv_logs.assert_not_called()
            mock_write.assert_not_called()

    def test_valid_ces_call_sleeps_right_before_logging_reads_after_get_conversation(self):
        call_order = []

        def record(name, return_value):
            def _fn(*args, **kwargs):
                call_order.append(name)
                return return_value
            return _fn

        with patch.object(main, "INITIAL_DELAY_SECONDS", 2.0), \
                patch("main.time.sleep", side_effect=record("sleep", None)) as mock_sleep, \
                patch("main.get_authorized_session", return_value=(MagicMock(), "default-df-proj")), \
                patch("main.trace_exists", side_effect=record("trace_exists", False)), \
                patch("main.fetch_ces_conversation", side_effect=record("get_conv", self._conv())), \
                patch("main.fetch_ces_agent_display_names", side_effect=record("list_agents", {})), \
                patch("main.fetch_conversation_logs", side_effect=record("conv_logs", ([], [], []))) as mock_conv_logs, \
                patch("main.write_trace_spans", side_effect=record("write_spans", True)):
            body, status = self._invoke_endpoint(self._audit_event("sess-order"))

        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)["status"], "ok")
        mock_sleep.assert_called_once()
        self.assertTrue(mock_conv_logs.call_args.kwargs["include_audit"])
        self.assertIsNotNone(mock_conv_logs.call_args.kwargs["start_time"])
        self.assertIsNotNone(mock_conv_logs.call_args.kwargs["end_time"])
        self.assertEqual(
            call_order,
            [
                "trace_exists",
                "get_conv",
                "list_agents",
                "sleep",
                "conv_logs",
                "write_spans",
            ],
        )

    def test_missing_conversation_profile_falls_back_to_early_audit_lookup_once(self):
        event_without_profile = {
            "insertId": "evt-no-prof",
            "timestamp": "2026-10-02T10:00:05Z",
            "protoPayload": {
                "serviceName": "dialogflow.googleapis.com",
                "methodName": "google.cloud.dialogflow.v2beta1.Conversations.CompleteConversation",
                "resourceName": "projects/default-df-proj/locations/eu/conversations/sess-fallback",
                "response": {
                    "name": "projects/default-df-proj/locations/eu/conversations/sess-fallback",
                    "endTime": "2026-10-02T10:00:05Z",
                },
            },
        }
        create_audit_entry = {
            "insertId": "evt-create-1",
            "timestamp": "2026-10-02T10:00:00Z",
            "protoPayload": {
                "serviceName": "dialogflow.googleapis.com",
                "methodName": "google.cloud.dialogflow.v2beta1.Conversations.CreateConversation",
                "resourceName": "projects/default-df-proj/locations/eu/conversations/sess-fallback",
                "response": {
                    "name": "projects/default-df-proj/locations/eu/conversations/sess-fallback",
                    "conversationProfile": "projects/default-df-proj/locations/eu/conversationProfiles/static-prof-1",
                    "startTime": "2026-10-02T10:00:00Z",
                },
            },
        }

        with patch.object(main, "INITIAL_DELAY_SECONDS", 2.0), \
                patch("main.time.sleep") as mock_sleep, \
                patch("main.get_authorized_session", return_value=(MagicMock(), "default-df-proj")), \
                patch("main.trace_exists", return_value=False), \
                patch("main.fetch_ces_conversation", return_value=self._conv()), \
                patch("main.fetch_ces_agent_display_names", return_value={}), \
                patch("main.fetch_dialogflow_logs", return_value=[create_audit_entry]) as mock_df_logs, \
                patch("main.fetch_conversation_logs", return_value=([], [], [])) as mock_conv_logs, \
                patch("main.write_trace_spans", return_value=True) as mock_write:
            body, status = self._invoke_endpoint(event_without_profile)

        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)["status"], "ok")
        mock_sleep.assert_called_once_with(2.0)
        mock_df_logs.assert_called_once()
        mock_conv_logs.assert_called_once()
        self.assertFalse(mock_conv_logs.call_args.kwargs["include_audit"])
        written_spans = mock_write.call_args[0][1]
        span_names = [s["display_name"] for s in written_spans]
        self.assertIn("CreateConversation", span_names)
        self.assertIn("CompleteConversation", span_names)


class TestBatchedLogFetching(unittest.TestCase):
    """Tests for batched Cloud Logging queries, stream partitioning, and timestamp windows."""

    @staticmethod
    def _ok_resp(entries):
        resp = MagicMock(status_code=200)
        resp.json.return_value = {"entries": entries}
        return resp

    def test_same_project_combines_all_three_streams_into_one_query(self):
        session = MagicMock()
        audit_entry = {
            "logName": "projects/proj-a/logs/cloudaudit.googleapis.com%2Fdata_access",
            "insertId": "a1",
        }
        incoming_entry = {
            "logName": "projects/proj-a/logs/dialogflow.googleapis.com%2Fincoming_call",
            "insertId": "i1",
        }
        ces_entry = {
            "logName": "projects/proj-a/logs/ces.googleapis.com%2Fresponses",
            "insertId": "c1",
        }
        session.post.return_value = self._ok_resp([audit_entry, incoming_entry, ces_entry])

        audit, incoming, ces = main.fetch_conversation_logs(
            session,
            df_project_id="proj-a",
            ces_project_id="proj-a",
            session_id="sess-1",
            start_time="2026-10-02T09:45:00Z",
            end_time="2026-10-02T10:15:00Z",
        )

        self.assertEqual(session.post.call_count, 1)
        req_body = session.post.call_args.kwargs["json"]
        self.assertEqual(req_body["resourceNames"], ["projects/proj-a"])
        flt = req_body["filter"]
        self.assertIn('timestamp>="2026-10-02T09:45:00Z"', flt)
        self.assertIn('timestamp<="2026-10-02T10:15:00Z"', flt)
        self.assertIn("cloudaudit.googleapis.com%2Fdata_access", flt)
        self.assertIn("dialogflow.googleapis.com%2Fincoming_call", flt)
        self.assertIn("ces.googleapis.com%2Fresponses", flt)
        self.assertEqual(audit, [audit_entry])
        self.assertEqual(incoming, [incoming_entry])
        self.assertEqual(ces, [ces_entry])

    def test_cross_project_uses_two_queries(self):
        session = MagicMock()
        audit_entry = {
            "logName": "projects/df-proj/logs/cloudaudit.googleapis.com%2Fdata_access",
            "insertId": "a1",
        }
        incoming_entry = {
            "logName": "projects/df-proj/logs/dialogflow.googleapis.com%2Fincoming_call",
            "insertId": "i1",
        }
        ces_entry = {
            "logName": "projects/ces-proj/logs/ces.googleapis.com%2Fresponses",
            "insertId": "c1",
        }
        session.post.side_effect = [
            self._ok_resp([audit_entry, incoming_entry]),
            self._ok_resp([ces_entry]),
        ]

        audit, incoming, ces = main.fetch_conversation_logs(
            session,
            df_project_id="df-proj",
            ces_project_id="ces-proj",
            session_id="sess-2",
        )

        self.assertEqual(session.post.call_count, 2)
        df_req = session.post.call_args_list[0].kwargs["json"]
        ces_req = session.post.call_args_list[1].kwargs["json"]
        self.assertEqual(df_req["resourceNames"], ["projects/df-proj"])
        self.assertIn("cloudaudit.googleapis.com%2Fdata_access", df_req["filter"])
        self.assertIn("dialogflow.googleapis.com%2Fincoming_call", df_req["filter"])
        self.assertNotIn("ces.googleapis.com%2Fresponses", df_req["filter"])
        self.assertEqual(ces_req["resourceNames"], ["projects/ces-proj"])
        self.assertIn("ces.googleapis.com%2Fresponses", ces_req["filter"])
        self.assertEqual(audit, [audit_entry])
        self.assertEqual(incoming, [incoming_entry])
        self.assertEqual(ces, [ces_entry])

    def test_include_audit_false_omits_audit_clause_and_all_false_makes_zero_calls(self):
        session = MagicMock()
        session.post.return_value = self._ok_resp([])

        main.fetch_conversation_logs(
            session,
            df_project_id="proj-a",
            ces_project_id="proj-a",
            session_id="sess-3",
            include_audit=False,
        )
        self.assertEqual(session.post.call_count, 1)
        flt = session.post.call_args.kwargs["json"]["filter"]
        self.assertNotIn("cloudaudit.googleapis.com%2Fdata_access", flt)
        self.assertIn("dialogflow.googleapis.com%2Fincoming_call", flt)
        self.assertIn("ces.googleapis.com%2Fresponses", flt)

        session.reset_mock()
        result = main.fetch_conversation_logs(
            session,
            df_project_id="proj-a",
            ces_project_id="proj-a",
            session_id="sess-3",
            include_audit=False,
            include_incoming_call=False,
            include_ces_responses=False,
        )
        self.assertEqual(result, ([], [], []))
        session.post.assert_not_called()

    def test_compute_log_time_window(self):
        event_info = {
            "audit_log_entry": {
                "timestamp": "2026-10-02T10:00:05Z",
                "protoPayload": {
                    "response": {
                        "startTime": "2026-10-02T10:00:00Z",
                        "endTime": "2026-10-02T10:00:05Z",
                    }
                },
            }
        }
        conv = {
            "turns": [
                {
                    "rootSpan": {
                        "startTime": "2026-10-02T10:00:01Z",
                        "endTime": "2026-10-02T10:00:04Z",
                    }
                }
            ]
        }
        self.assertEqual(
            main._compute_log_time_window(event_info, conv=conv),
            ("2026-10-02T09:45:00Z", "2026-10-02T10:15:05Z"),
        )

        # End-only timestamp (no startTime, no conv) uses wider 60m lookback
        end_only_event = {"audit_log_entry": {"timestamp": "2026-10-02T10:00:05Z"}}
        self.assertEqual(
            main._compute_log_time_window(end_only_event),
            ("2026-10-02T09:00:05Z", "2026-10-02T10:15:05Z"),
        )

        # No timestamps yields (None, None)
        self.assertEqual(main._compute_log_time_window({}), (None, None))

    def test_include_cloud_logs_false_skips_sleep_and_logging_while_exporting_trace(self):
        from datetime import datetime, timezone

        event = {
            "insertId": "evt-no-logs",
            "timestamp": "2026-10-02T12:00:10Z",
            "protoPayload": {
                "serviceName": "dialogflow.googleapis.com",
                "methodName": "google.cloud.dialogflow.v2beta1.Conversations.CompleteConversation",
                "resourceName": "projects/default-df-proj/locations/eu/conversations/sess-no-logs",
                "response": {
                    "conversationProfile": "projects/default-df-proj/locations/eu/conversationProfiles/static-prof-1",
                    "startTime": "2026-10-02T12:00:00Z",
                    "endTime": "2026-10-02T12:00:10Z",
                },
            },
        }
        with patch.object(main, "INCLUDE_CLOUD_LOGS", False), \
                patch.object(main, "INITIAL_DELAY_SECONDS", 2.0), \
                patch("main.time.sleep") as mock_sleep, \
                patch("main.get_authorized_session", return_value=(MagicMock(), "default-df-proj")), \
                patch("main.trace_exists", return_value=False), \
                patch("main.fetch_ces_conversation", return_value=TestIdempotencyGuard._conv()), \
                patch("main.fetch_ces_agent_display_names", return_value={}), \
                patch("main.fetch_dialogflow_logs") as mock_df_logs, \
                patch("main.fetch_conversation_logs") as mock_conv_logs, \
                patch("main.write_trace_spans", return_value=True) as mock_write:
            body, status = TestCESTracerMain._invoke_endpoint(self, event)

        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)["status"], "ok")
        mock_sleep.assert_not_called()
        mock_df_logs.assert_not_called()
        mock_conv_logs.assert_not_called()
        mock_write.assert_called_once()
        written_spans = mock_write.call_args[0][1]
        root_span = next(s for s in written_spans if s["parent_span_id"] == "")
        self.assertEqual(root_span["start_time"], datetime(2026, 10, 2, 12, 0, 0, tzinfo=timezone.utc))
        self.assertEqual(root_span["end_time"], datetime(2026, 10, 2, 12, 0, 10, tzinfo=timezone.utc))
        self.assertIn("CompleteConversation", [s["display_name"] for s in written_spans])

    def test_include_cloud_logs_false_never_queries_logging_when_profile_missing(self):
        event_without_profile = {
            "insertId": "evt-no-prof-disabled",
            "timestamp": "2026-10-02T12:00:05Z",
            "protoPayload": {
                "serviceName": "dialogflow.googleapis.com",
                "methodName": "google.cloud.dialogflow.v2beta1.Conversations.CompleteConversation",
                "resourceName": "projects/default-df-proj/locations/eu/conversations/sess-no-prof",
                "response": {
                    "name": "projects/default-df-proj/locations/eu/conversations/sess-no-prof",
                    "endTime": "2026-10-02T12:00:05Z",
                },
            },
        }
        with patch.object(main, "INCLUDE_CLOUD_LOGS", False), \
                patch.object(main, "INITIAL_DELAY_SECONDS", 2.0), \
                patch("main.time.sleep") as mock_sleep, \
                patch("main.get_authorized_session", return_value=(MagicMock(), "default-df-proj")), \
                patch("main.fetch_dialogflow_logs") as mock_df_logs, \
                patch("main.fetch_conversation_logs") as mock_conv_logs:
            body, status = TestCESTracerMain._invoke_endpoint(self, event_without_profile)

        self.assertEqual(status, 200)
        self.assertIn("Skipped non-CES conversation", body)
        mock_sleep.assert_not_called()
        mock_df_logs.assert_not_called()
        mock_conv_logs.assert_not_called()


class TestCloudLoggingRetryHandling(unittest.TestCase):
    """Transient Cloud Logging 429/5xx/network errors defer to Pub/Sub; permanent 4xx fail open."""

    def setUp(self):
        main._profile_cache.clear()
        main._project_id_cache.clear()
        main._agent_display_names_cache.clear()

    _invoke_endpoint = TestCESTracerMain._invoke_endpoint
    _audit_event = staticmethod(TestIdempotencyGuard._audit_event)
    _conv = staticmethod(TestIdempotencyGuard._conv)

    def test_query_logging_entries_raises_retryable_on_429_and_logs_single_line(self):
        session = MagicMock()
        multiline_429 = '{\n  "error": {\n    "code": 429,\n    "message": "Quota exceeded"\n  }\n}'
        session.post.return_value = MagicMock(status_code=429, text=multiline_429)

        with self.assertLogs("ces_tracer_app", level="WARNING") as cm:
            with self.assertRaises(main.CloudLoggingRetryableError) as ctx:
                main._query_logging_entries(session, "proj-a", 'logName="x"')

        self.assertEqual(ctx.exception.status_code, 429)
        self.assertEqual(len(cm.output), 1)
        self.assertNotIn("\n", cm.output[0])
        self.assertIn("Quota exceeded", cm.output[0])

    def test_query_logging_entries_raises_503_on_5xx_and_network_errors(self):
        for status_code in (500, 502, 503):
            session = MagicMock()
            session.post.return_value = MagicMock(status_code=status_code, text="backend unavailable")
            with self.assertRaises(main.CloudLoggingRetryableError) as ctx:
                main._query_logging_entries(session, "proj-a", 'logName="x"')
            self.assertEqual(ctx.exception.status_code, 503)

        net_session = MagicMock()
        net_session.post.side_effect = RuntimeError("connection reset\nby peer")
        with self.assertLogs("ces_tracer_app", level="WARNING") as cm:
            with self.assertRaises(main.CloudLoggingRetryableError) as ctx:
                main._query_logging_entries(net_session, "proj-a", 'logName="x"')
        self.assertEqual(ctx.exception.status_code, 503)
        self.assertNotIn("\n", cm.output[0])

    def test_query_logging_entries_fails_open_on_permanent_4xx(self):
        for status_code in (400, 403, 404):
            session = MagicMock()
            session.post.return_value = MagicMock(status_code=status_code, text="permission\ndenied")
            with self.assertLogs("ces_tracer_app", level="WARNING") as cm:
                entries = main._query_logging_entries(session, "proj-a", 'logName="x"')
            self.assertEqual(entries, [])
            self.assertNotIn("\n", cm.output[0])

    def test_handle_event_returns_429_or_503_without_writing_spans_on_retryable_logging_error(self):
        for err_status in (429, 503):
            err = main.CloudLoggingRetryableError("quota exceeded", status_code=err_status)
            with patch("main.get_authorized_session", return_value=(MagicMock(), "default-df-proj")), \
                    patch("main.trace_exists", return_value=False), \
                    patch("main.fetch_ces_conversation", return_value=self._conv()), \
                    patch("main.fetch_ces_agent_display_names", return_value={}), \
                    patch("main.fetch_conversation_logs", side_effect=err), \
                    patch("main.write_trace_spans") as mock_write:
                body, status = self._invoke_endpoint(self._audit_event("sess-log-retry"))
            self.assertEqual(status, err_status)
            self.assertIn("Transient error querying Cloud Logging", body)
            mock_write.assert_not_called()

    def test_handle_event_returns_429_on_early_profile_lookup_quota_error(self):
        event_without_profile = {
            "insertId": "evt-early-429",
            "timestamp": "2026-10-02T10:00:05Z",
            "protoPayload": {
                "serviceName": "dialogflow.googleapis.com",
                "methodName": "google.cloud.dialogflow.v2beta1.Conversations.CompleteConversation",
                "resourceName": "projects/default-df-proj/locations/eu/conversations/sess-early-429",
                "response": {
                    "name": "projects/default-df-proj/locations/eu/conversations/sess-early-429",
                    "endTime": "2026-10-02T10:00:05Z",
                },
            },
        }
        err = main.CloudLoggingRetryableError("quota exceeded", status_code=429)
        with patch("main.get_authorized_session", return_value=(MagicMock(), "default-df-proj")), \
                patch("main.fetch_dialogflow_logs", side_effect=err), \
                patch("main.write_trace_spans") as mock_write:
            body, status = self._invoke_endpoint(event_without_profile)

        self.assertEqual(status, 429)
        self.assertIn("Transient error querying Cloud Logging", body)
        mock_write.assert_not_called()

    def test_handle_event_exports_trace_when_cloud_logging_returns_403(self):
        mock_session = MagicMock()
        mock_session.post.return_value = MagicMock(status_code=403, text="missing logging.viewer")
        with patch("main.get_authorized_session", return_value=(mock_session, "default-df-proj")), \
                patch("main.trace_exists", return_value=False), \
                patch("main.fetch_ces_conversation", return_value=self._conv()), \
                patch("main.fetch_ces_agent_display_names", return_value={}), \
                patch("main.write_trace_spans", return_value=True) as mock_write:
            body, status = self._invoke_endpoint(self._audit_event("sess-log-403"))

        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)["status"], "ok")
        mock_write.assert_called_once()


if __name__ == "__main__":
    unittest.main()
