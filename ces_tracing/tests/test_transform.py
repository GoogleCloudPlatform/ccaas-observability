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
from datetime import datetime, timezone
import hashlib
import json
import os
import sys
import unittest

# Add src/ to python path
src_dir = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "src"))
if src_dir not in sys.path:
    sys.path.insert(0, src_dir)

from transform import (
    MAX_ATTRIBUTE_STRING_BYTES,
    OTLP_SPAN_KIND_CLIENT,
    OTLP_SPAN_KIND_INTERNAL,
    OTLP_STATUS_CODE_ERROR,
    build_otlp_export_trace_request_json,
    build_otlp_resource_attributes,
    convert_attribute_value,
    convert_to_trace_spans,
    datetime_to_unix_nano,
    extract_allowlisted_session_attributes,
    extract_ces_span_status,
    extract_complete_conversation_event,
    extract_session_variables,
    extract_turn_genai_messages,
    format_ces_display_name,
    format_span_for_otlp_json,
    get_span_id,
    get_user_utterance,
    hash_to_span_id,
    hash_to_trace_id,
    parse_ces_agent_resource,
    parse_conversation_resource,
    resolve_capture_content,
)


class TestCESTransform(unittest.TestCase):
    def test_w3c_trace_and_span_id_hashing(self):
        session_id = "test-session-12345"
        expected_trace_id = hashlib.md5(session_id.encode("utf-8")).hexdigest()
        self.assertEqual(hash_to_trace_id(session_id), expected_trace_id)
        self.assertEqual(len(hash_to_trace_id(session_id)), 32)

        expected_span_id = hashlib.sha256(session_id.encode("utf-8")).hexdigest()[:16]
        self.assertEqual(hash_to_span_id(session_id), expected_span_id)
        self.assertEqual(len(hash_to_span_id(session_id)), 16)

    def test_get_span_id_w3c_tool_call_correlation(self):
        parent_id = "abcdef0123456789"
        tool_call_id = "adk-function-call-uuid-999"

        # 1. Span with "tool call id" attribute must hash tool_call_id directly
        span_with_tool_call_id = {
            "name": "Tool: get_weather",
            "startTime": "2026-10-02T10:00:01Z",
            "attributes": {
                "tool call id": tool_call_id,
                "name": "get_weather",
            },
        }
        self.assertEqual(
            get_span_id(span_with_tool_call_id, parent_id),
            hash_to_span_id(tool_call_id),
        )

        # 2. Span named "Tool" without "tool call id" hashes "{parent_id}/{tool_name}/{call_number}"
        span_tool_by_name = {
            "name": "Tool",
            "startTime": "2026-10-02T10:00:01Z",
            "attributes": {
                "name": "get_weather",
            },
        }
        self.assertEqual(
            get_span_id(span_tool_by_name, parent_id),
            hash_to_span_id(f"{parent_id}/get_weather/1"),
        )
        self.assertEqual(
            get_span_id(span_tool_by_name, parent_id, 2),
            hash_to_span_id(f"{parent_id}/get_weather/2"),
        )

        # 3. Other spans fall back to "{parent_id}/{name}/{startTime}"
        llm_span = {
            "name": "LLM",
            "startTime": "2026-10-02T10:00:01Z",
            "attributes": {"model": "gemini-2.5-flash"},
        }
        self.assertEqual(
            get_span_id(llm_span, parent_id),
            hash_to_span_id(f"{parent_id}/LLM/2026-10-02T10:00:01Z"),
        )

    def test_parse_conversation_and_ces_agent_resources(self):
        conv_res = parse_conversation_resource(
            "projects/my-df-proj/locations/eu/conversations/sess-abc-123"
        )
        self.assertEqual(
            conv_res,
            {
                "project_id": "my-df-proj",
                "location": "eu",
                "session_id": "sess-abc-123",
            },
        )

        # Global conversation path without explicit /locations/ segment
        conv_global = parse_conversation_resource(
            "projects/my-df-proj/conversations/sess-global-1"
        )
        self.assertEqual(
            conv_global,
            {
                "project_id": "my-df-proj",
                "location": "global",
                "session_id": "sess-global-1",
            },
        )

        # CES App URI
        ces_app = parse_ces_agent_resource(
            "projects/my-ces-proj/locations/eu/apps/weather-eu"
        )
        self.assertEqual(
            ces_app,
            {
                "project_id": "my-ces-proj",
                "location": "eu",
                "app_id": "weather-eu",
            },
        )

        # CES App URI with deployment suffix
        ces_app_dep = parse_ces_agent_resource(
            "projects/my-ces-proj/locations/us/apps/banking-app/deployments/dep-123"
        )
        self.assertEqual(
            ces_app_dep,
            {
                "project_id": "my-ces-proj",
                "location": "us",
                "app_id": "banking-app",
            },
        )

        # Dialogflow CX Agent URI must return None (not a CES app)
        df_cx_agent = parse_ces_agent_resource(
            "projects/my-df-proj/locations/eu/agents/agent-uuid-123"
        )
        self.assertIsNone(df_cx_agent)

    def test_extract_complete_conversation_event_formats(self):
        audit_payload = {
            "insertId": "audit-insert-1",
            "timestamp": "2026-10-02T12:05:00Z",
            "severity": "INFO",
            "protoPayload": {
                "serviceName": "dialogflow.googleapis.com",
                "methodName": "google.cloud.dialogflow.v2beta1.Conversations.CompleteConversation",
                "resourceName": "projects/my-proj/locations/eu/conversations/conv-999",
                "response": {
                    "name": "projects/my-proj/locations/eu/conversations/conv-999",
                    "conversationProfile": "projects/my-proj/locations/eu/conversationProfiles/prof-1",
                    "endTime": "2026-10-02T12:05:00Z",
                },
            },
        }

        # 1. Direct Eventarc Audit Log payload
        info_direct = extract_complete_conversation_event(audit_payload)
        self.assertIsNotNone(info_direct)
        self.assertEqual(info_direct["session_id"], "conv-999")
        self.assertEqual(info_direct["df_project_id"], "my-proj")
        self.assertEqual(info_direct["df_location"], "eu")
        self.assertEqual(
            info_direct["conversation_profile"],
            "projects/my-proj/locations/eu/conversationProfiles/prof-1",
        )

        # 2. Pub/Sub push message envelope
        encoded = base64.b64encode(json.dumps(audit_payload).encode("utf-8")).decode("utf-8")
        pubsub_payload = {"message": {"data": encoded, "messageId": "m-1"}}
        info_pubsub = extract_complete_conversation_event(pubsub_payload)
        self.assertIsNotNone(info_pubsub)
        self.assertEqual(info_pubsub["session_id"], "conv-999")

        # 3. Direct manual invocation JSON
        manual_payload = {
            "session_id": "manual-sess-1",
            "project_id": "my-proj",
            "location": "eu",
            "app_id": "weather-eu",
        }
        info_manual = extract_complete_conversation_event(manual_payload)
        self.assertIsNotNone(info_manual)
        self.assertEqual(info_manual["session_id"], "manual-sess-1")
        self.assertEqual(info_manual["ces_app_id"], "weather-eu")
        self.assertEqual(info_manual["method_name"], "direct_invocation")

    def test_get_user_utterance_ignores_state_updates(self):
        turn = {
            "messages": [
                {
                    "role": "user",
                    "chunks": [
                        {"text": "<session_state_update>"},
                        {"text": "What is the weather in Zurich?"},
                    ],
                },
                {
                    "role": "model",
                    "chunks": [{"text": "It is sunny and 21 degrees."}],
                },
            ]
        }
        self.assertEqual(get_user_utterance(turn), "What is the weather in Zurich?")

    def test_convert_to_trace_spans_full_hierarchy(self):
        session_id = "conv-trace-test-1"
        project_id = "test-trace-proj"

        conv = {
            "name": f"projects/{project_id}/locations/eu/apps/weather-eu/conversations/{session_id}",
            "turnCount": 1,
            "turns": [
                {
                    "messages": [
                        {
                            "role": "user",
                            "chunks": [{"text": "Check weather in Berlin"}],
                        }
                    ],
                    "rootSpan": {
                        "name": "TurnRoot",
                        "startTime": "2026-10-02T12:00:05Z",
                        "endTime": "2026-10-02T12:00:08Z",
                        "attributes": {"turn_number": 1},
                        "childSpans": [
                            {
                                "name": "Tool",
                                "startTime": "2026-10-02T12:00:06Z",
                                "endTime": "2026-10-02T12:00:07Z",
                                "attributes": {
                                    "name": "fetch_weather",
                                    "tool call id": "call-id-xyz-789",
                                    "city": "Berlin",
                                },
                                "childSpans": [],
                            }
                        ],
                    },
                }
            ],
        }

        audit_entries = [
            {
                "insertId": "create-1",
                "timestamp": "2026-10-02T12:00:01Z",
                "severity": "INFO",
                "protoPayload": {
                    "methodName": "google.cloud.dialogflow.v2beta1.Conversations.CreateConversation",
                    "resourceName": f"projects/{project_id}/locations/eu/conversations/{session_id}",
                    "response": {"startTime": "2026-10-02T12:00:01Z"},
                },
            },
            {
                "insertId": "bidi-start",
                "timestamp": "2026-10-02T12:00:02Z",
                "severity": "INFO",
                "operation": {"id": "op-bidi-1", "first": True, "last": False},
                "protoPayload": {
                    "methodName": "google.cloud.dialogflow.v2beta1.Conversations.BidiStreamingAnalyzeContent",
                    "resourceName": f"projects/{project_id}/locations/eu/conversations/{session_id}",
                },
            },
            {
                "insertId": "bidi-end",
                "timestamp": "2026-10-02T12:00:09Z",
                "receiveTimestamp": "2026-10-02T12:00:09.500Z",
                "severity": "INFO",
                "operation": {"id": "op-bidi-1", "first": False, "last": True},
                "protoPayload": {
                    "methodName": "google.cloud.dialogflow.v2beta1.Conversations.BidiStreamingAnalyzeContent",
                    "resourceName": f"projects/{project_id}/locations/eu/conversations/{session_id}",
                    "status": {"code": 0, "message": "OK"},
                },
            },
            {
                "insertId": "complete-1",
                "timestamp": "2026-10-02T12:00:10Z",
                "severity": "INFO",
                "protoPayload": {
                    "methodName": "google.cloud.dialogflow.v2beta1.Conversations.CompleteConversation",
                    "resourceName": f"projects/{project_id}/locations/eu/conversations/{session_id}",
                    "response": {"endTime": "2026-10-02T12:00:10Z"},
                },
            },
        ]

        incoming_call_entries = [
            {
                "insertId": "inc-1",
                "timestamp": "2026-10-02T12:00:00Z",
                "severity": "INFO",
                "jsonPayload": {
                    "action": "connectCall",
                    "conversation": f"projects/{project_id}/locations/eu/conversations/{session_id}",
                    "sipCallId": "sip-123",
                },
            }
        ]

        ces_response_entries = [
            {
                "insertId": "ces-resp-1",
                "timestamp": "2026-10-02T12:00:08Z",
                "jsonPayload": {
                    "turnIndex": 1,
                    "turnCompleted": True,
                    "supervisor": {
                        "detections": [
                            {
                                "issue_type": "HALLUCINATION",
                                "details": "Minor discrepancy detected",
                            }
                        ]
                    },
                },
            }
        ]

        spans = convert_to_trace_spans(
            conv=conv,
            log_entries=audit_entries,
            incoming_call_entries=incoming_call_entries,
            ces_response_entries=ces_response_entries,
            project_id=project_id,
            session_id=session_id,
            redact_pii=False,
            extra_root_attributes={"ces.app_id": "weather-eu"},
        )

        # Expected spans:
        # 1. Conversation root span
        # 2. BidiStreamingAnalyzeContent operation span
        # 3. CreateConversation single span
        # 4. CompleteConversation single span
        # 5. connectCall incoming_call span
        # 6. Turn 1 root span
        # 7. Tool child span
        self.assertEqual(len(spans), 7)

        spans_by_id = {s["span_id"]: s for s in spans}
        root_span_id = hash_to_span_id(session_id)
        bidi_span_id = hash_to_span_id("op-bidi-1")
        turn_span_id = hash_to_span_id(f"{session_id}/turn/0")
        tool_span_id = hash_to_span_id("call-id-xyz-789")

        # Root span checks
        root_span = spans_by_id[root_span_id]
        self.assertEqual(root_span["parent_span_id"], "")
        self.assertEqual(root_span["display_name"], f"Conversation: {session_id}")
        self.assertEqual(root_span["attributes"]["turn_count"], 1)
        self.assertEqual(root_span["attributes"]["ces.app_id"], "weather-eu")

        # Bidi operation span checks
        bidi_span = spans_by_id[bidi_span_id]
        self.assertEqual(bidi_span["parent_span_id"], root_span_id)
        self.assertEqual(bidi_span["display_name"], "BidiStreamingAnalyzeContent")
        self.assertEqual(bidi_span["attributes"]["status_code"], 0)

        # Turn 1 span checks (must be parented under BidiStreamingAnalyzeContent!)
        turn_span = spans_by_id[turn_span_id]
        self.assertEqual(turn_span["parent_span_id"], bidi_span_id)
        self.assertEqual(turn_span["display_name"], "Turn 1: Check weather in Berlin")
        self.assertTrue(turn_span["attributes"]["turn_completed"])
        self.assertTrue(turn_span["attributes"]["supervisor.has_issue"])
        self.assertEqual(turn_span["attributes"]["supervisor.detection_count"], 1)
        self.assertEqual(
            turn_span["attributes"]["supervisor.detection[0].issue_type"],
            "HALLUCINATION",
        )

        # Tool child span checks (must use hash_to_span_id("call-id-xyz-789") and parent under Turn 1)
        tool_span = spans_by_id[tool_span_id]
        self.assertEqual(tool_span["parent_span_id"], turn_span_id)
        self.assertEqual(tool_span["display_name"], "Tool (fetch_weather)")

        # Verify OTLP/JSON formatting helper
        json_span = format_span_for_otlp_json(turn_span)
        self.assertEqual(json_span["traceId"], hash_to_trace_id(session_id))
        self.assertEqual(json_span["spanId"], turn_span_id)
        self.assertEqual(json_span["parentSpanId"], bidi_span_id)
        self.assertEqual(json_span["name"], "Turn 1: Check weather in Berlin")
        self.assertEqual(json_span["kind"], OTLP_SPAN_KIND_INTERNAL)
        attr_by_key = {a["key"]: a["value"] for a in json_span["attributes"]}
        self.assertEqual(attr_by_key["turn_completed"], {"boolValue": True})
        self.assertEqual(attr_by_key["turn_number"], {"intValue": "1"})

    def test_redact_pii_masks_utterance_and_sensitive_attributes(self):
        session_id = "conv-pii-test"
        conv = {
            "turnCount": 1,
            "turns": [
                {
                    "messages": [
                        {
                            "role": "user",
                            "chunks": [{"text": "My phone is +15551234567"}],
                        }
                    ],
                    "rootSpan": {
                        "name": "TurnRoot",
                        "startTime": "2026-10-02T12:00:05Z",
                        "endTime": "2026-10-02T12:00:08Z",
                        "attributes": {
                            "user_input": "My phone is +15551234567",
                            "phone_number": "+15551234567",
                            "safe_metric": 42,
                        },
                        "childSpans": [],
                    },
                }
            ],
        }

        spans = convert_to_trace_spans(
            conv=conv,
            log_entries=[],
            incoming_call_entries=[],
            ces_response_entries=[],
            project_id="proj-1",
            session_id=session_id,
            redact_pii=True,
        )
        turn_span_id = hash_to_span_id(f"{session_id}/turn/0")
        turn_span = [s for s in spans if s["span_id"] == turn_span_id][0]

        # Display name should not include raw user utterance when redact_pii=True
        self.assertEqual(turn_span["display_name"], "Turn 1")
        self.assertEqual(turn_span["attributes"]["user_input"], "<REDACTED>")
        self.assertEqual(turn_span["attributes"]["phone_number"], "<REDACTED>")
        self.assertEqual(turn_span["attributes"]["safe_metric"], 42)

    @staticmethod
    def _async_conv(turn1_children, turn2_children=None):
        turns = [
            {
                "rootSpan": {
                    "name": "root",
                    "startTime": "2026-11-12T07:08:43.027Z",
                    "endTime": "2026-11-12T07:08:45.909Z",
                    "childSpans": turn1_children,
                }
            }
        ]
        if turn2_children is not None:
            turns.append(
                {
                    "rootSpan": {
                        "name": "root",
                        "startTime": "2026-11-12T07:08:51.228Z",
                        "endTime": "2026-11-12T07:08:54.821Z",
                        "childSpans": turn2_children,
                    }
                }
            )
        return {"turnCount": len(turns), "turns": turns}

    def test_llm_started_async_tool_has_no_duplicate_ids_and_run_nests_under_schedule(self):
        # LLM-started async tool: CES reports the same tool call id on the
        # scheduled span (Turn 1) and on the completed run (Turn 2).
        tcid = "adk-00000000-0000-4000-8000-000000000001"
        scheduled = {
            "name": "Async Tool",
            "startTime": "2026-11-12T07:08:43.592000Z",
            "endTime": "2026-11-12T07:08:43.592100Z",
            "attributes": {
                "name": "get_active_region_monitoring",
                "type": "PythonFunctionTool",
                "tool call id": tcid,
                "response": {"result": "pending"},
            },
        }
        completed = {
            "name": "Async Tool",
            "startTime": "2026-11-12T07:08:43.592150Z",
            "endTime": "2026-11-12T07:08:44.163000Z",
            "attributes": {
                "name": "get_active_region_monitoring",
                "type": "PythonFunctionTool",
                "tool call id": tcid,
                "response": {"result": {"region": "europe-west1"}},
            },
        }
        conv = self._async_conv([scheduled], [completed])
        spans = convert_to_trace_spans(conv, [], [], [], "p", "sess-async-llm")

        ids = [s["span_id"] for s in spans]
        self.assertEqual(len(ids), len(set(ids)), "span IDs must be unique")

        async_spans = [
            s for s in spans if s["display_name"] == "Async PythonFunctionTool (get_active_region_monitoring)"
        ]
        sched_span = [s for s in async_spans if s["start_time"].microsecond == 592000][0]
        run_span = [s for s in async_spans if s is not sched_span][0]

        # The run keeps SHA256(tool call id) so downstream calls built from function_call_id attach to it.
        self.assertEqual(run_span["span_id"], hash_to_span_id(tcid))
        self.assertEqual(sched_span["span_id"], hash_to_span_id(f"{tcid}/scheduled"))
        # Turn 1 -> scheduled -> run
        self.assertEqual(sched_span["parent_span_id"], hash_to_span_id("sess-async-llm/turn/0"))
        self.assertEqual(run_span["parent_span_id"], sched_span["span_id"])

    def test_callback_started_async_tool_run_nests_under_schedule(self):
        # Callback-started async tool: a BeforeAgent callback starts it; CES sets no
        # tool call id on the scheduled span and a different one on the completed run.
        scheduled = {
            "name": "Async Tool",
            "startTime": "2026-11-11T05:32:41.489655Z",
            "endTime": "2026-11-11T05:32:41.489731Z",
            "attributes": {
                "name": "load_reference_data",
                "type": "PythonFunctionTool",
                "response": {"result": "pending"},
            },
        }
        callback = {
            "name": "Callback",
            "startTime": "2026-11-11T05:32:41.469405Z",
            "endTime": "2026-11-11T05:32:41.496979Z",
            "attributes": {"stage": "BeforeAgent"},
            "childSpans": [scheduled],
        }
        run_tcid = "parent-span-1111aaaa-tool-execution-2222bbbb"
        completed = {
            "name": "Async Tool",
            "startTime": "2026-11-11T05:32:41.489746Z",
            "endTime": "2026-11-11T05:32:43.238806Z",
            "attributes": {
                "name": "load_reference_data",
                "type": "PythonFunctionTool",
                "tool call id": run_tcid,
                "response": {"result": {"status": "success"}},
            },
        }
        conv = self._async_conv([callback], [completed])
        spans = convert_to_trace_spans(conv, [], [], [], "p", "sess-async-cb")

        ids = [s["span_id"] for s in spans]
        self.assertEqual(len(ids), len(set(ids)))
        by_id = {s["span_id"]: s for s in spans}
        run_span = by_id[hash_to_span_id(run_tcid)]
        sched_span = by_id[run_span["parent_span_id"]]
        self.assertEqual(sched_span["display_name"], "Async PythonFunctionTool (load_reference_data)")
        self.assertEqual(sched_span["attributes"]["gen_ai.tool.call.result"], {"result": "pending"})
        self.assertNotIn("response", sched_span["attributes"])
        # Scheduled span keeps its existing ID (it has no tool call id, so nothing collided).
        callback_id = sched_span["parent_span_id"]
        self.assertEqual(
            sched_span["span_id"],
            hash_to_span_id(f"{callback_id}/Async Tool/2026-11-11T05:32:41.489655Z"),
        )

    def test_repeated_child_tool_calls_are_numbered(self):
        # A callback-started
        # Python tool calls two OpenAPI tools twice each (listed out of start-time order here).
        def call(name, start, end, args):
            return {
                "name": "Tool",
                "startTime": start,
                "endTime": end,
                "attributes": {"name": name, "type": "OpenApiTool", "args": args},
            }

        sub, otp = "backend_getSubscriptions", "backend_getPurchases"
        calls = [
            call(sub, "2026-10-30T15:33:21.760965Z", "2026-10-30T15:33:31.481479Z", {"case_id": "C-1"}),
            call(sub, "2026-10-30T15:33:12.376066Z", "2026-10-30T15:33:21.412377Z", {"chat_id": "1001"}),
            call(otp, "2026-10-30T15:33:21.417628Z", "2026-10-30T15:33:21.754667Z", {"chat_id": "1001"}),
            call(otp, "2026-10-30T15:33:31.488508Z", "2026-10-30T15:33:37.040612Z", {"case_id": "C-1"}),
        ]
        wrapper = {
            "name": "Tool",
            "startTime": "2026-10-30T15:33:12.318055Z",
            "endTime": "2026-10-30T15:33:37.067584Z",
            "attributes": {"name": "load_account_data", "type": "PythonFunctionTool"},
            "childSpans": calls,
        }
        conv = self._async_conv([wrapper])
        spans = convert_to_trace_spans(conv, [], [], [], "p", "sess-repeat")

        ids = [s["span_id"] for s in spans]
        self.assertEqual(len(ids), len(set(ids)), "span IDs must be unique")

        wrapper_id = hash_to_span_id(f"{hash_to_span_id('sess-repeat/turn/0')}/load_account_data/1")
        by_start = {s["start_time"].isoformat(): s for s in spans}
        expected = {
            "2026-10-30T15:33:12.376066+00:00": f"{wrapper_id}/{sub}/1",
            "2026-10-30T15:33:21.417628+00:00": f"{wrapper_id}/{otp}/1",
            "2026-10-30T15:33:21.760965+00:00": f"{wrapper_id}/{sub}/2",
            "2026-10-30T15:33:31.488508+00:00": f"{wrapper_id}/{otp}/2",
        }
        for start, key in expected.items():
            self.assertEqual(by_start[start]["span_id"], hash_to_span_id(key))
            self.assertEqual(by_start[start]["parent_span_id"], wrapper_id)

    def test_redact_pii_keeps_tool_name_and_suppresses_tool_io_while_masking_dict_pii(self):
        # Tool identity (gen_ai.tool.name) stays readable under redact_pii=True, while tool
        # arguments/results (PII-bearing GenAI content) are suppressed completely.
        tool = {
            "name": "Tool",
            "startTime": "2026-11-12T09:40:00.200000Z",
            "endTime": "2026-11-12T09:40:00.300000Z",
            "attributes": {
                "name": "greet_user",
                "type": "PythonFunctionTool",
                "args": {"name": "Ada", "city": "Zurich"},
                "response": {"result": "Hello, Ada!"},
            },
        }
        spans = convert_to_trace_spans(self._async_conv([tool]), [], [], [], "p", "sess-tool-name", redact_pii=True)
        span = [s for s in spans if s["display_name"] == "PythonFunctionTool (greet_user)"][0]
        self.assertEqual(span["attributes"]["gen_ai.tool.name"], "greet_user")
        self.assertEqual(span["attributes"]["type"], "PythonFunctionTool")
        self.assertNotIn("name", span["attributes"])
        self.assertNotIn("args", span["attributes"])
        self.assertNotIn("response", span["attributes"])
        self.assertNotIn("gen_ai.tool.call.arguments", span["attributes"])
        self.assertNotIn("gen_ai.tool.call.result", span["attributes"])
        # Non-tool dict redaction via convert_attribute_value still masks PII keys one level deep.
        self.assertEqual(
            json.loads(convert_attribute_value({"name": "Ada", "city": "Zurich"}, key="payload", redact_pii=True)),
            {"name": "<REDACTED>", "city": "Zurich"},
        )

    def _callback_with_child_tools(self, children, stdout=None):
        callback = {
            "name": "Callback",
            "startTime": "2026-11-12T09:40:00.100000Z",
            "endTime": "2026-11-12T09:40:01.000000Z",
            "attributes": {"stage": "BeforeAgent"},
            "childSpans": children,
        }
        if stdout is not None:
            callback["attributes"]["stdout"] = stdout
        return self._async_conv([callback])

    @staticmethod
    def _openapi_child(start, args, name="openapi_get_weather_ew1_getWeather", tool_type="OpenApiTool"):
        return {
            "name": "Tool",
            "startTime": start,
            "endTime": start.replace(".2", ".9"),
            "attributes": {"name": name, "type": tool_type, "args": args},
        }

    def test_callback_invoked_openapi_tool_adopts_propagated_random_span_id(self):
        # A callback has no function_call_id, so CXAS sends a random span ID in the OpenAPI
        # 'traceparent' header argument, which CES records in attributes['args'].
        session = "sess-callback-openapi"
        trace_id = hash_to_trace_id(session)
        random_span = "1f2e3d4c5b6a7980"
        child = self._openapi_child(
            "2026-11-12T09:40:00.200000Z",
            {"city": "Zurich", "traceparent": f"00-{trace_id}-{random_span}-01"},
        )
        spans = convert_to_trace_spans(self._callback_with_child_tools([child]), [], [], [], "p", session)
        tool = [s for s in spans if s["attributes"].get("type") == "OpenApiTool"][0]
        self.assertEqual(tool["span_id"], random_span)

    def test_propagated_span_id_for_another_trace_is_ignored(self):
        session = "sess-other-trace"
        child = self._openapi_child(
            "2026-11-12T09:40:00.200000Z",
            {"city": "Zurich", "traceparent": f"00-{'a' * 32}-1f2e3d4c5b6a7980-01"},
        )
        spans = convert_to_trace_spans(self._callback_with_child_tools([child]), [], [], [], "p", session)
        tool = [s for s in spans if s["attributes"].get("type") == "OpenApiTool"][0]
        self.assertEqual(
            tool["span_id"],
            hash_to_span_id(f"{tool['parent_span_id']}/openapi_get_weather_ew1_getWeather/1"),
        )

    def test_mcp_tools_adopt_span_ids_from_stdout_hints_in_call_order(self):
        # MCP custom headers are not recorded by CES; the caller prints one hint line per call.
        session = "sess-mcp-hints"
        trace_id = hash_to_trace_id(session)
        tool = "mcp_get_weather_ew1_get_weather"
        stdout = (
            f"traceparent tool={tool} 00-{trace_id}-aaaaaaaaaaaaaaa1-01\n"
            f"traceparent tool={tool} 00-{trace_id}-aaaaaaaaaaaaaaa2-01\n"
        )
        children = [
            self._openapi_child("2026-11-12T09:40:00.500000Z", {"city": "Tokyo"}, tool, "McpTool"),
            self._openapi_child("2026-11-12T09:40:00.200000Z", {"city": "Paris"}, tool, "McpTool"),
        ]
        spans = convert_to_trace_spans(
            self._callback_with_child_tools(children, stdout), [], [], [], "p", session
        )
        by_city = {
            s["attributes"]["gen_ai.tool.call.arguments"]["city"]: s["span_id"]
            for s in spans
            if s["attributes"].get("type") == "McpTool"
        }
        self.assertEqual(by_city, {"Paris": "aaaaaaaaaaaaaaa1", "Tokyo": "aaaaaaaaaaaaaaa2"})

    def test_mcp_tool_without_stdout_hint_falls_back_to_hashed_span_id(self):
        # Reproduces Gaurav's case: a callback (no function_call_id) calls an MCP tool with a
        # random span ID in the traceparent header, without printing a 'traceparent tool=...'
        # hint. Because CES does not record MCP custom headers in args, ces_tracing cannot know
        # the random span ID and generates hash(parent/tool/1) instead.
        session = "sess-mcp-no-hint"
        tool = "mcp_get_weather_ew1_get_weather"
        child = self._openapi_child("2026-11-12T09:40:00.200000Z", {"city": "Zurich"}, tool, "McpTool")
        spans = convert_to_trace_spans(
            self._callback_with_child_tools([child], stdout=""), [], [], [], "p", session
        )
        mcp_span = [s for s in spans if s["attributes"].get("type") == "McpTool"][0]
        self.assertEqual(
            mcp_span["span_id"],
            hash_to_span_id(f"{mcp_span['parent_span_id']}/{tool}/1"),
        )

    def test_same_propagated_span_id_sent_twice_is_adopted_once(self):
        session = "sess-dup-propagated"
        trace_id = hash_to_trace_id(session)
        tp = f"00-{trace_id}-1f2e3d4c5b6a7980-01"
        children = [
            self._openapi_child("2026-11-12T09:40:00.200000Z", {"city": "Zurich", "traceparent": tp}),
            self._openapi_child("2026-11-12T09:40:00.400000Z", {"city": "Zurich", "traceparent": tp}),
        ]
        spans = convert_to_trace_spans(self._callback_with_child_tools(children), [], [], [], "p", session)
        ids = [s["span_id"] for s in spans]
        self.assertEqual(len(ids), len(set(ids)))
        self.assertIn("1f2e3d4c5b6a7980", ids)

    def test_scheduled_only_async_tool_is_unchanged(self):
        # Async tools fired in the last turn (e.g. at hang-up) never get a completed span recorded.
        tcid = "adk-00000000-0000-4000-8000-000000000002"
        scheduled = {
            "name": "Async Tool",
            "startTime": "2026-11-10T11:30:20.032288Z",
            "endTime": "2026-11-10T11:30:20.032312Z",
            "attributes": {
                "name": "start_verification",
                "tool call id": tcid,
                "response": {"result": "pending"},
            },
        }
        conv = self._async_conv([scheduled])
        spans = convert_to_trace_spans(conv, [], [], [], "p", "sess-async-last")
        sched_span = [s for s in spans if s["display_name"] == "Async Tool (start_verification)"][0]
        self.assertEqual(sched_span["span_id"], hash_to_span_id(tcid))
        self.assertEqual(sched_span["parent_span_id"], hash_to_span_id("sess-async-last/turn/0"))

    def test_format_ces_display_name_enriches_callback_tool_and_llm_spans(self):
        self.assertEqual(
            format_ces_display_name({"name": "Callback", "attributes": {"stage": "BeforeModel", "agent": "root_agent"}}),
            "Callback (BeforeModel)",
        )
        self.assertEqual(
            format_ces_display_name({
                "name": "Tool",
                "attributes": {"name": "fetch_customer_profile_fetchCustomerProfile", "type": "OpenApiTool"},
            }),
            "OpenApiTool (fetch_customer_profile_fetchCustomerProfile)",
        )
        self.assertEqual(
            format_ces_display_name({
                "name": "Tool",
                "attributes": {"name": "update_session_state", "type": "PythonFunctionTool"},
            }),
            "PythonFunctionTool (update_session_state)",
        )
        self.assertEqual(
            format_ces_display_name({
                "name": "Tool",
                "attributes": {"name": "mcp_get_weather_ew1_get_weather", "type": "McpTool"},
            }),
            "McpTool (mcp_get_weather_ew1_get_weather)",
        )
        self.assertEqual(
            format_ces_display_name({
                "name": "Tool",
                "attributes": {"name": "end_session", "type": "EndSessionTool"},
            }),
            "EndSessionTool (end_session)",
        )
        self.assertEqual(
            format_ces_display_name({
                "name": "Async Tool",
                "attributes": {"name": "get_active_region_monitoring", "type": "PythonFunctionTool"},
            }),
            "Async PythonFunctionTool (get_active_region_monitoring)",
        )
        self.assertEqual(
            format_ces_display_name({"name": "LLM", "attributes": {"agent": "root_agent", "model": "gemini-2.5-flash"}}),
            "LLM (root_agent)",
        )
        # Missing/blank attributes fall back cleanly; other span types stay unchanged.
        self.assertEqual(format_ces_display_name({"name": "Tool", "attributes": {"name": "fetch_weather"}}), "Tool (fetch_weather)")
        self.assertEqual(format_ces_display_name({"name": "Tool", "attributes": {"type": "OpenApiTool"}}), "OpenApiTool")
        self.assertEqual(format_ces_display_name({"name": "Async Tool", "attributes": {"name": "bg_job"}}), "Async Tool (bg_job)")
        self.assertEqual(format_ces_display_name({"name": "Callback", "attributes": {}}), "Callback")
        self.assertEqual(format_ces_display_name({"name": "Tool", "attributes": {"name": "  "}}), "Tool")
        self.assertEqual(format_ces_display_name({"name": "LLM"}), "LLM")
        self.assertEqual(format_ces_display_name({"name": "TTS", "attributes": {"voice": "Aoede"}}), "TTS")

    def test_enriched_display_names_survive_pii_redaction_without_changing_span_ids(self):
        session = "sess-display-names"
        cb_start = "2026-12-09T16:06:35.672624Z"
        llm_start = "2026-12-09T16:06:36.000000Z"
        tool_tcid = "adk-9d994b62-e178-4a81-80d5-beeda0e95ddb"
        children = [
            {
                "name": "Callback",
                "startTime": cb_start,
                "endTime": "2026-12-09T16:06:35.698314Z",
                "attributes": {"stage": "BeforeModel", "agent": "root_agent"},
            },
            {
                "name": "LLM",
                "startTime": llm_start,
                "endTime": "2026-12-09T16:06:36.400000Z",
                "attributes": {"agent": "root_agent", "model": "gemini-composite-v2"},
            },
            {
                "name": "Tool",
                "startTime": "2026-12-09T16:06:36.500000Z",
                "endTime": "2026-12-09T16:06:36.600000Z",
                "attributes": {
                    "name": "fetch_customer_profile_fetchCustomerProfile",
                    "type": "OpenApiTool",
                    "tool call id": tool_tcid,
                },
            },
        ]
        spans = convert_to_trace_spans(self._async_conv(children), [], [], [], "p", session, redact_pii=True)
        by_id = {s["span_id"]: s for s in spans}
        turn_id = hash_to_span_id(f"{session}/turn/0")

        # Span IDs still hash the raw CES span names ("Callback", "LLM", tool_tcid).
        cb_span = by_id[hash_to_span_id(f"{turn_id}/Callback/{cb_start}")]
        llm_span = by_id[hash_to_span_id(f"{turn_id}/LLM/{llm_start}")]
        tool_span = by_id[hash_to_span_id(tool_tcid)]

        self.assertEqual(cb_span["display_name"], "Callback (BeforeModel)")
        self.assertEqual(llm_span["display_name"], "LLM (root_agent)")
        self.assertEqual(tool_span["display_name"], "OpenApiTool (fetch_customer_profile_fetchCustomerProfile)")

    def test_extract_ces_span_status_maps_vpcsc_and_tool_errors(self):
        vpcsc_msg = (
            "Failed to execute tool call: HTTP request to "
            "https://telecom-cx-gateway.uc.gateway.dev/v1/customers/profile is blocked as the "
            "project is protected by VPC-SC and domain https://telecom-cx-gateway.uc.gateway.dev "
            "is not in the list of allowed origins. Alternatively, tools configured with Service "
            "Directory are allowed when the project is protected by VPC-SC."
        )
        vpcsc_span = {
            "name": "Tool",
            "attributes": {
                "name": "fetch_customer_profile_fetchCustomerProfile",
                "type": "OpenApiTool",
                "error": vpcsc_msg,
                "response": {
                    "status": "error",
                    "errorCode": "PERMISSION_DENIED",
                    "error": vpcsc_msg,
                },
            },
        }
        status = extract_ces_span_status(vpcsc_span)
        self.assertEqual(status, {"code": 7, "message": vpcsc_msg})
        # Full VPC-SC explanation (> 256 chars) is preserved in status.message.
        self.assertGreater(len(status["message"]), 256)

        # HTTP 500 INTERNAL error
        internal_span = {
            "name": "Tool",
            "attributes": {
                "error": "500 Internal Server Error",
                "response": {"status": "error", "errorCode": "INTERNAL"},
            },
        }
        self.assertEqual(
            extract_ces_span_status(internal_span),
            {"code": 13, "message": "500 Internal Server Error"},
        )

        # Missing/unknown errorCode falls back to UNKNOWN (2)
        unknown_span = {"name": "Tool", "attributes": {"error": "Unexpected failure"}}
        self.assertEqual(
            extract_ces_span_status(unknown_span),
            {"code": 2, "message": "Unexpected failure"},
        )

        # Response-only error dict (no top-level attributes['error'])
        resp_only_span = {
            "name": "Tool",
            "attributes": {
                "response": {"status": "error", "errorCode": "DEADLINE_EXCEEDED", "error": "Timed out"}
            },
        }
        self.assertEqual(
            extract_ces_span_status(resp_only_span),
            {"code": 4, "message": "Timed out"},
        )

        # Successful response with error=None must not produce an error status
        ok_span = {
            "name": "Tool",
            "attributes": {
                "name": "update_session_state",
                "response": {"result": {"status": "SUCCESS", "error": None}},
            },
        }
        self.assertIsNone(extract_ces_span_status(ok_span))

    def test_convert_to_trace_spans_sets_status_on_ces_and_audit_errors(self):
        session = "sess-error-spans"
        tcid = "adk-vpcsc-err-1"
        err_msg = "Blocked by VPC-SC"
        conv = self._async_conv(
            [
                {
                    "name": "Tool",
                    "startTime": "2026-12-09T16:06:57.044581Z",
                    "endTime": "2026-12-09T16:06:57.064634Z",
                    "attributes": {
                        "name": "fetch_customer_profile_fetchCustomerProfile",
                        "type": "OpenApiTool",
                        "tool call id": tcid,
                        "error": err_msg,
                        "response": {"status": "error", "errorCode": "PERMISSION_DENIED", "error": err_msg},
                    },
                }
            ]
        )
        audit_entries = [
            {
                "insertId": "op-err-end",
                "timestamp": "2026-12-09T16:07:01.499602Z",
                "receiveTimestamp": "2026-12-09T16:07:01.770321Z",
                "severity": "ERROR",
                "operation": {"id": "op-bidi-err", "first": True, "last": True},
                "protoPayload": {
                    "methodName": "google.cloud.dialogflow.v2beta1.Participants.BidiStreamingAnalyzeContent",
                    "resourceName": f"projects/p/locations/europe-west1/conversations/{session}",
                    "status": {"code": 9, "message": "Session has already ended."},
                },
            },
            {
                "insertId": "single-ok",
                "timestamp": "2026-12-09T16:07:01.498118Z",
                "severity": "INFO",
                "protoPayload": {
                    "methodName": "google.cloud.dialogflow.v2beta1.Conversations.CompleteConversation",
                    "resourceName": f"projects/p/locations/europe-west1/conversations/{session}",
                    "status": {"code": 0, "message": ""},
                },
            },
            {
                "insertId": "single-err",
                "timestamp": "2026-12-09T16:07:02.000000Z",
                "severity": "ERROR",
                "protoPayload": {
                    "methodName": "google.cloud.dialogflow.v2beta1.Conversations.UpdateConversation",
                    "resourceName": f"projects/p/locations/europe-west1/conversations/{session}",
                    "status": {"code": 7, "message": "Permission denied"},
                },
            },
        ]
        spans = convert_to_trace_spans(conv, audit_entries, [], [], "p", session, redact_pii=True)
        by_id = {s["span_id"]: s for s in spans}

        tool_span = by_id[hash_to_span_id(tcid)]
        self.assertEqual(tool_span["status"], {"code": 7, "message": err_msg})
        tool_json = format_span_for_otlp_json(tool_span)
        self.assertEqual(tool_json["status"], {"code": OTLP_STATUS_CODE_ERROR, "message": err_msg})

        op_span = by_id[hash_to_span_id("op-bidi-err")]
        self.assertEqual(op_span["status"], {"code": 9, "message": "Session has already ended."})

        ok_span = by_id[hash_to_span_id("single-ok")]
        self.assertNotIn("status", ok_span)
        self.assertNotIn("status", format_span_for_otlp_json(ok_span))

        err_event_span = by_id[hash_to_span_id("single-err")]
        self.assertEqual(err_event_span["status"], {"code": 7, "message": "Permission denied"})

    def test_otlp_json_export_preserves_nanos_floats_and_long_attributes(self):
        from datetime import datetime, timezone

        t0 = datetime(2026, 12, 10, 9, 54, 12, 944396, tzinfo=timezone.utc)
        t1 = datetime(2026, 12, 10, 9, 54, 13, 123456, tzinfo=timezone.utc)
        # Exact integer nanosecond math avoids float64 rounding errors for 2026 timestamps
        self.assertEqual(datetime_to_unix_nano(t0), 1796896452944396000)
        self.assertEqual(datetime_to_unix_nano(t1), 1796896453123456000)

        # Native float survives convert_attribute_value -> doubleValue in OTLP/JSON
        self.assertEqual(convert_attribute_value(0.401), 0.401)
        # Long attribute (>256 bytes, under 16 KiB OTLP cap) is NOT truncated
        long_err = "VPC-SC blocked: " + ("x" * 400)
        self.assertEqual(convert_attribute_value(long_err), long_err)
        self.assertGreater(MAX_ATTRIBUTE_STRING_BYTES, 4096)

        span = {
            "trace_id": "a" * 32,
            "span_id": "b" * 16,
            "parent_span_id": "",
            "display_name": "Conversation: sess-1",
            "start_time": t0,
            "end_time": t1,
            "attributes": {"score": 0.95, "count": 3, "ok": True, "detail": long_err},
        }
        req = build_otlp_export_trace_request_json(
            [span],
            resource_attributes={"service.name": "ces-tracer", "gcp.project_id": "my-proj"},
        )
        rs = req["resourceSpans"][0]
        res_map = {a["key"]: a["value"] for a in rs["resource"]["attributes"]}
        self.assertEqual(
            res_map,
            {
                "service.name": {"stringValue": "ces-tracer"},
                "gcp.project_id": {"stringValue": "my-proj"},
            },
        )
        otlp_span = rs["scopeSpans"][0]["spans"][0]
        self.assertEqual(otlp_span["traceId"], "a" * 32)
        self.assertEqual(otlp_span["spanId"], "b" * 16)
        self.assertNotIn("parentSpanId", otlp_span)
        self.assertEqual(otlp_span["startTimeUnixNano"], "1796896452944396000")
        self.assertEqual(otlp_span["endTimeUnixNano"], "1796896453123456000")
        attrs = {a["key"]: a["value"] for a in otlp_span["attributes"]}
        self.assertEqual(attrs["score"], {"doubleValue": 0.95})
        self.assertEqual(attrs["count"], {"intValue": "3"})
        self.assertEqual(attrs["ok"], {"boolValue": True})
        self.assertEqual(attrs["detail"], {"stringValue": long_err})

    def test_genai_semantic_conventions_span_kinds_attributes_and_raw_key_replacement(self):
        session_id = "sess-genai-full"
        conv = {
            "name": f"projects/ces-proj/locations/eu/apps/weather-eu/conversations/{session_id}",
            "channelType": "AUDIO",
            "entryAgent": "projects/123456789012/locations/eu/apps/weather-eu/agents/greeting-agent",
            "turnCount": 2,
            "turns": [
                {
                    "messages": [
                        {"role": "user", "chunks": [{"defaultVariables": {"k": "v"}}, {"text": "<state>"}]},
                        {"role": "user", "chunks": [{"transcript": "Weather in Zurich?"}]},
                        {
                            "role": "greeting_agent",
                            "chunks": [
                                {
                                    "toolCall": {
                                        "id": "call-1",
                                        "displayName": "openapi_weather",
                                        "args": {"city": "Zurich"},
                                    }
                                }
                            ],
                        },
                        {
                            "role": "greeting_agent",
                            "chunks": [
                                {
                                    "toolResponse": {
                                        "id": "call-1",
                                        "displayName": "openapi_weather",
                                        "response": {"temp_c": 18},
                                    }
                                }
                            ],
                        },
                        {"role": "greeting_agent", "chunks": [{"transcript": "It is 18 degrees in Zurich."}]},
                        {
                            "role": "greeting_agent",
                            "chunks": [
                                {
                                    "agentTransfer": {
                                        "displayName": "weather_agent",
                                        "targetAgent": "projects/p/locations/eu/apps/weather-eu/agents/weather_agent",
                                    }
                                }
                            ],
                        },
                    ],
                    "rootSpan": {
                        "name": "root",
                        "startTime": "2026-12-10T10:00:00Z",
                        "endTime": "2026-12-10T10:00:05Z",
                        "attributes": {"connection index": 1},
                        "childSpans": [
                            {
                                "name": "VAD",
                                "startTime": "2026-12-10T10:00:00.100Z",
                                "endTime": "2026-12-10T10:00:00.500Z",
                                "attributes": {"barge-in": False},
                            },
                            {
                                "name": "Callback",
                                "startTime": "2026-12-10T10:00:00.600Z",
                                "endTime": "2026-12-10T10:00:00.700Z",
                                "attributes": {"stage": "BeforeAgent", "agent": "greeting_agent", "stdout": "ok"},
                            },
                            {
                                "name": "LLM",
                                "startTime": "2026-12-10T10:00:01Z",
                                "endTime": "2026-12-10T10:00:02Z",
                                "attributes": {
                                    "agent": "greeting_agent",
                                    "model": "gemini-live-flash",
                                    "input token count": 1000,
                                    "output token count": 50,
                                    "cached token count": 400,
                                    "thought token count": 0,
                                    "time to first chunk (ms)": 416,
                                    "audio duration (ms)": 1200,
                                },
                            },
                            {
                                "name": "Tool",
                                "startTime": "2026-12-10T10:00:02Z",
                                "endTime": "2026-12-10T10:00:03Z",
                                "attributes": {
                                    "name": "openapi_weather",
                                    "type": "OpenApiTool",
                                    "agent": "greeting_agent",
                                    "tool call id": "call-1",
                                    "request uri": "https://weather.example.com/v1/forecast?city=Zurich&key=secret",
                                    "args": {"city": "Zurich"},
                                    "response": {"temp_c": 18},
                                },
                            },
                            {
                                "name": "Tool",
                                "startTime": "2026-12-10T10:00:03Z",
                                "endTime": "2026-12-10T10:00:03.500Z",
                                "attributes": {
                                    "name": "mcp_weather",
                                    "type": "McpTool",
                                    "agent": "greeting_agent",
                                    "tool call id": "call-mcp-1",
                                    "args": {"city": "Zurich"},
                                    "response": {"ok": True},
                                },
                            },
                            {
                                "name": "Tool",
                                "startTime": "2026-12-10T10:00:03.600Z",
                                "endTime": "2026-12-10T10:00:03.700Z",
                                "attributes": {
                                    "name": "transfer_to_agent",
                                    "type": "TransferToAgentTool",
                                    "agent": "greeting_agent",
                                    "tool call id": "call-xfer-1",
                                    "args": {"agent_name": "weather_agent"},
                                },
                            },
                            {
                                "name": "Tool",
                                "startTime": "2026-12-10T10:00:03.800Z",
                                "endTime": "2026-12-10T10:00:03.900Z",
                                "attributes": {
                                    "name": "kb_search",
                                    "type": "DataStoreTool",
                                    "agent": "greeting_agent",
                                },
                            },
                            {
                                "name": "TTS",
                                "startTime": "2026-12-10T10:00:04Z",
                                "endTime": "2026-12-10T10:00:05Z",
                                "attributes": {
                                    "voice": "Aoede",
                                    "model": "gemini-composite",
                                    "input token count": 49,
                                    "output token count": 327,
                                    "tts input token count": 49,
                                    "tts output token count": 327,
                                    "time to first audio (ms)": 286,
                                    "audio duration (ms)": 13080,
                                },
                            },
                        ],
                    },
                },
                {
                    "messages": [],
                    "rootSpan": {
                        "name": "root",
                        "startTime": "2026-12-10T10:00:06Z",
                        "endTime": "2026-12-10T10:00:07Z",
                        "childSpans": [
                            {
                                "name": "LLM",
                                "startTime": "2026-12-10T10:00:06.100Z",
                                "endTime": "2026-12-10T10:00:06.900Z",
                                "attributes": {
                                    "agent": "weather_agent",
                                    "model": "gemini-composite",
                                    "input token count": 500,
                                    "output token count": 25,
                                    "thought token count": 12,
                                    "time to first chunk (ms)": 250,
                                },
                            }
                        ],
                    },
                },
            ],
        }

        spans = convert_to_trace_spans(conv, [], [], [], "trace-proj", session_id, redact_pii=False)
        by_name = {s["display_name"]: s for s in spans}

        # Conversation root span
        root = by_name[f"Conversation: {session_id}"]
        self.assertEqual(root["kind"], OTLP_SPAN_KIND_INTERNAL)
        self.assertEqual(root["attributes"]["gen_ai.operation.name"], "invoke_agent")
        self.assertTrue(root["attributes"]["gen_ai.agent.invocation.root"])
        self.assertEqual(root["attributes"]["gen_ai.conversation.id"], session_id)
        self.assertEqual(
            root["attributes"]["gen_ai.agent.id"],
            "projects/123456789012/locations/eu/apps/weather-eu/agents/greeting-agent",
        )
        self.assertEqual(root["attributes"]["gen_ai.agent.name"], "greeting_agent")
        self.assertEqual(root["attributes"]["gen_ai.output.type"], "speech")
        self.assertEqual(root["attributes"]["gen_ai.usage.input_tokens"], 1549)
        self.assertEqual(root["attributes"]["gen_ai.usage.output_tokens"], 402)

        # Turn 1 root span (includes LLM + Gemini TTS tokens)
        turn1 = by_name["Turn 1"]
        self.assertEqual(turn1["kind"], OTLP_SPAN_KIND_INTERNAL)
        self.assertEqual(turn1["attributes"]["gen_ai.operation.name"], "invoke_agent")
        self.assertNotIn("gen_ai.agent.invocation.root", turn1["attributes"])
        self.assertEqual(turn1["attributes"]["gen_ai.agent.name"], "greeting_agent")
        self.assertEqual(turn1["attributes"]["gen_ai.usage.input_tokens"], 1049)
        self.assertEqual(turn1["attributes"]["gen_ai.usage.output_tokens"], 377)
        self.assertEqual(
            turn1["attributes"]["gen_ai.input.messages"],
            [{"role": "user", "parts": [{"type": "transcription", "content": "Weather in Zurich?"}]}],
        )
        out_msgs = turn1["attributes"]["gen_ai.output.messages"]
        self.assertEqual(out_msgs[0]["role"], "assistant")
        self.assertEqual(out_msgs[0]["name"], "greeting_agent")
        self.assertEqual(out_msgs[0]["parts"][0]["type"], "tool_call")
        self.assertEqual(out_msgs[0]["parts"][0]["arguments"], {"city": "Zurich"})
        self.assertEqual(out_msgs[1]["role"], "tool")
        self.assertEqual(out_msgs[1]["name"], "openapi_weather")
        self.assertEqual(out_msgs[1]["parts"][0]["response"], {"temp_c": 18})
        self.assertEqual(out_msgs[2]["parts"][0], {"type": "transcription", "content": "It is 18 degrees in Zurich."})
        self.assertEqual(out_msgs[3]["parts"][0]["type"], "_OTHER")
        self.assertEqual(out_msgs[3]["parts"][0]["type_original"], "ces.agent_transfer")

        # Live LLM span (Turn 1)
        llm_live = by_name["LLM (greeting_agent)"]
        self.assertEqual(llm_live["kind"], OTLP_SPAN_KIND_CLIENT)
        self.assertEqual(llm_live["attributes"]["gen_ai.operation.name"], "realtime_inference")
        self.assertEqual(llm_live["attributes"]["gen_ai.provider.name"], "gcp.gen_ai")
        self.assertEqual(llm_live["attributes"]["gen_ai.request.model"], "gemini-live-flash")
        self.assertEqual(llm_live["attributes"]["gen_ai.response.model"], "gemini-live-flash")
        self.assertEqual(llm_live["attributes"]["gen_ai.agent.name"], "greeting_agent")
        self.assertEqual(llm_live["attributes"]["gen_ai.response.time_to_first_chunk"], 0.416)
        self.assertNotIn("gen_ai.request.stream", llm_live["attributes"])
        self.assertEqual(llm_live["attributes"]["gen_ai.usage.input_tokens"], 1000)
        self.assertEqual(llm_live["attributes"]["gen_ai.usage.output_tokens"], 50)
        self.assertEqual(llm_live["attributes"]["gen_ai.usage.cache_read.input_tokens"], 400)
        # thought token count == 0 must be omitted per spec
        self.assertNotIn("gen_ai.usage.reasoning.output_tokens", llm_live["attributes"])
        # Redundant raw CES keys replaced; CES-only keys preserved
        for raw_key in ("model", "agent", "input token count", "output token count", "cached token count", "thought token count", "time to first chunk (ms)"):
            self.assertNotIn(raw_key, llm_live["attributes"])
        self.assertEqual(llm_live["attributes"]["audio duration (ms)"], 1200)

        # Non-live LLM span (Turn 2)
        llm_std = by_name["LLM (weather_agent)"]
        self.assertEqual(llm_std["kind"], OTLP_SPAN_KIND_CLIENT)
        self.assertEqual(llm_std["attributes"]["gen_ai.operation.name"], "generate_content")
        self.assertTrue(llm_std["attributes"]["gen_ai.request.stream"])
        self.assertEqual(llm_std["attributes"]["gen_ai.response.time_to_first_chunk"], 0.25)
        self.assertEqual(llm_std["attributes"]["gen_ai.usage.reasoning.output_tokens"], 12)

        # OpenApiTool span
        openapi = by_name["OpenApiTool (openapi_weather)"]
        self.assertEqual(openapi["kind"], OTLP_SPAN_KIND_INTERNAL)
        self.assertEqual(openapi["attributes"]["gen_ai.operation.name"], "execute_tool")
        self.assertEqual(openapi["attributes"]["gen_ai.tool.name"], "openapi_weather")
        self.assertEqual(openapi["attributes"]["gen_ai.tool.type"], "extension")
        self.assertEqual(openapi["attributes"]["gen_ai.tool.call.id"], "call-1")
        self.assertEqual(openapi["attributes"]["type"], "OpenApiTool")
        self.assertEqual(openapi["attributes"]["server.address"], "weather.example.com")
        self.assertEqual(openapi["attributes"]["server.port"], 443)
        self.assertEqual(
            openapi["attributes"]["url.full"],
            "https://weather.example.com/v1/forecast?city=Zurich&key=secret",
        )
        self.assertEqual(openapi["attributes"]["gen_ai.tool.call.arguments"], {"city": "Zurich"})
        self.assertEqual(openapi["attributes"]["gen_ai.tool.call.result"], {"temp_c": 18})
        for raw_key in ("name", "agent", "tool call id", "request uri", "args", "response"):
            self.assertNotIn(raw_key, openapi["attributes"])

        # McpTool span
        mcp = by_name["McpTool (mcp_weather)"]
        self.assertEqual(mcp["kind"], OTLP_SPAN_KIND_CLIENT)
        self.assertEqual(mcp["attributes"]["gen_ai.operation.name"], "execute_tool")
        self.assertEqual(mcp["attributes"]["gen_ai.tool.type"], "extension")
        self.assertEqual(mcp["attributes"]["mcp.method.name"], "tools/call")

        # TransferToAgentTool span
        xfer = by_name["TransferToAgentTool (transfer_to_agent)"]
        self.assertEqual(xfer["kind"], OTLP_SPAN_KIND_INTERNAL)
        self.assertEqual(xfer["attributes"]["gen_ai.tool.type"], "function")
        self.assertEqual(xfer["attributes"]["gen_ai.transfer.mode"], "pass_control")
        self.assertEqual(xfer["attributes"]["gen_ai.transfer.target.name"], "weather_agent")

        # DataStoreTool span
        ds = by_name["DataStoreTool (kb_search)"]
        self.assertEqual(ds["attributes"]["gen_ai.tool.type"], "datastore")

        # VAD, Callback, TTS spans
        vad = by_name["VAD"]
        self.assertEqual(vad["kind"], OTLP_SPAN_KIND_INTERNAL)
        self.assertEqual(vad["attributes"]["gen_ai.operation.name"], "user_speech")
        self.assertEqual(vad["attributes"]["gen_ai.provider.name"], "gcp.gen_ai")
        self.assertFalse(vad["attributes"]["barge-in"])

        cb = by_name["Callback (BeforeAgent)"]
        self.assertEqual(cb["kind"], OTLP_SPAN_KIND_INTERNAL)
        self.assertEqual(cb["attributes"]["gen_ai.agent.name"], "greeting_agent")
        self.assertEqual(cb["attributes"]["stage"], "BeforeAgent")
        self.assertEqual(cb["attributes"]["stdout"], "ok")
        self.assertNotIn("agent", cb["attributes"])

        tts = by_name["TTS"]
        self.assertEqual(tts["kind"], OTLP_SPAN_KIND_CLIENT)
        self.assertEqual(tts["attributes"]["gen_ai.conversation.id"], session_id)
        self.assertEqual(tts["attributes"]["gen_ai.operation.name"], "generate_content")
        self.assertEqual(tts["attributes"]["gen_ai.provider.name"], "gcp.gen_ai")
        self.assertEqual(tts["attributes"]["gen_ai.output.type"], "speech")
        self.assertEqual(tts["attributes"]["gen_ai.request.model"], "gemini-composite")
        self.assertEqual(tts["attributes"]["gen_ai.response.model"], "gemini-composite")
        self.assertTrue(tts["attributes"]["gen_ai.request.stream"])
        self.assertEqual(tts["attributes"]["gen_ai.response.time_to_first_chunk"], 0.286)
        self.assertEqual(tts["attributes"]["gen_ai.usage.input_tokens"], 49)
        self.assertEqual(tts["attributes"]["gen_ai.usage.text.input_tokens"], 49)
        self.assertEqual(tts["attributes"]["gen_ai.usage.output_tokens"], 327)
        self.assertEqual(tts["attributes"]["gen_ai.usage.audio.output_tokens"], 327)
        self.assertEqual(tts["attributes"]["voice"], "Aoede")
        self.assertEqual(tts["attributes"]["audio duration (ms)"], 13080)
        for raw_key in (
            "model",
            "input token count",
            "output token count",
            "tts input token count",
            "tts output token count",
            "time to first audio (ms)",
        ):
            self.assertNotIn(raw_key, tts["attributes"])

        # Non-model TTS span (no model/token attrs) keeps speech output without inference op
        plain_tts_spans = convert_to_trace_spans(
            self._async_conv(
                [
                    {
                        "name": "TTS",
                        "startTime": "2026-12-10T10:00:00Z",
                        "endTime": "2026-12-10T10:00:01Z",
                        "attributes": {"voice": "Aoede", "time to first audio (ms)": 120},
                    }
                ]
            ),
            [],
            [],
            [],
            "p",
            "sess-plain-tts",
        )
        plain_tts = [s for s in plain_tts_spans if s["display_name"] == "TTS"][0]
        self.assertEqual(plain_tts["kind"], OTLP_SPAN_KIND_CLIENT)
        self.assertNotIn("gen_ai.operation.name", plain_tts["attributes"])
        self.assertEqual(plain_tts["attributes"]["gen_ai.output.type"], "speech")
        self.assertEqual(plain_tts["attributes"]["gen_ai.response.time_to_first_chunk"], 0.12)
        self.assertEqual(plain_tts["attributes"]["voice"], "Aoede")

        # Verify PII redaction strips query params from url.full, keeps transfer target, omits content
        redacted_spans = convert_to_trace_spans(conv, [], [], [], "trace-proj", session_id, redact_pii=True)
        redacted_by_name = {s["display_name"]: s for s in redacted_spans}
        self.assertEqual(
            redacted_by_name["OpenApiTool (openapi_weather)"]["attributes"]["url.full"],
            "https://weather.example.com/v1/forecast",
        )
        self.assertNotIn("gen_ai.input.messages", redacted_by_name["Turn 1"]["attributes"])
        self.assertNotIn("gen_ai.output.messages", redacted_by_name["Turn 1"]["attributes"])
        self.assertNotIn(
            "gen_ai.tool.call.arguments",
            redacted_by_name["OpenApiTool (openapi_weather)"]["attributes"],
        )
        self.assertEqual(
            redacted_by_name["TransferToAgentTool (transfer_to_agent)"]["attributes"]["gen_ai.transfer.target.name"],
            "weather_agent",
        )

    def test_genai_error_type_on_ces_and_audit_spans(self):
        session = "sess-err-type"
        conv = self._async_conv(
            [
                {
                    "name": "Tool",
                    "startTime": "2026-12-10T10:00:01Z",
                    "endTime": "2026-12-10T10:00:02Z",
                    "attributes": {
                        "name": "vpcsc_tool",
                        "type": "OpenApiTool",
                        "tool call id": "tc-vpcsc",
                        "error": "Blocked by VPC-SC",
                        "response": {"status": "error", "errorCode": "PERMISSION_DENIED"},
                    },
                },
                {
                    "name": "Tool",
                    "startTime": "2026-12-10T10:00:03Z",
                    "endTime": "2026-12-10T10:00:04Z",
                    "attributes": {
                        "name": "generic_fail",
                        "type": "PythonFunctionTool",
                        "tool call id": "tc-other",
                        "error": "Something broke",
                    },
                },
            ]
        )
        audit_entries = [
            {
                "insertId": "audit-err",
                "timestamp": "2026-12-10T10:00:05Z",
                "severity": "ERROR",
                "protoPayload": {
                    "methodName": "google.cloud.dialogflow.v2beta1.Conversations.UpdateConversation",
                    "resourceName": f"projects/p/locations/eu/conversations/{session}",
                    "status": {"code": 9, "message": "Precondition failed"},
                },
            }
        ]
        spans = convert_to_trace_spans(conv, audit_entries, [], [], "p", session)
        by_id = {s["span_id"]: s for s in spans}
        self.assertEqual(by_id[hash_to_span_id("tc-vpcsc")]["attributes"]["error.type"], "PERMISSION_DENIED")
        self.assertEqual(by_id[hash_to_span_id("tc-other")]["attributes"]["error.type"], "_OTHER")
        self.assertEqual(by_id[hash_to_span_id("audit-err")]["attributes"]["error.type"], "FAILED_PRECONDITION")

    def test_resolve_capture_content_and_explicit_override(self):
        self.assertFalse(resolve_capture_content(redact_pii=True, capture_content_env=""))
        self.assertFalse(resolve_capture_content(redact_pii=True, capture_content_env="SPAN_ONLY"))
        self.assertFalse(resolve_capture_content(redact_pii=True, capture_content_env="SPAN_AND_EVENT"))
        self.assertTrue(resolve_capture_content(redact_pii=False, capture_content_env=""))
        self.assertTrue(resolve_capture_content(redact_pii=False, capture_content_env="span_only"))
        self.assertTrue(resolve_capture_content(redact_pii=False, capture_content_env="SPAN_AND_EVENT"))
        self.assertFalse(resolve_capture_content(redact_pii=False, capture_content_env="NO_CONTENT"))
        self.assertFalse(resolve_capture_content(redact_pii=False, capture_content_env="EVENT_ONLY"))
        self.assertFalse(resolve_capture_content(redact_pii=False, capture_content_env="bogus"))

        # Explicit capture_content=False suppresses messages & tool I/O even when redact_pii=False
        conv = {
            "turns": [
                {
                    "messages": [{"role": "user", "chunks": [{"text": "Hello"}]}],
                    "rootSpan": {
                        "name": "root",
                        "startTime": "2026-12-10T10:00:00Z",
                        "endTime": "2026-12-10T10:00:01Z",
                        "childSpans": [
                            {
                                "name": "Tool",
                                "startTime": "2026-12-10T10:00:00.200Z",
                                "endTime": "2026-12-10T10:00:00.500Z",
                                "attributes": {"name": "greet", "args": {"a": 1}, "response": {"ok": True}},
                            }
                        ],
                    },
                }
            ]
        }
        spans = convert_to_trace_spans(conv, [], [], [], "p", "sess-nocontent", redact_pii=False, capture_content=False)
        by_name = {s["display_name"]: s for s in spans}
        self.assertNotIn("gen_ai.input.messages", by_name["Turn 1: Hello"]["attributes"])
        self.assertNotIn("gen_ai.tool.call.arguments", by_name["Tool (greet)"]["attributes"])
        self.assertNotIn("gen_ai.tool.call.result", by_name["Tool (greet)"]["attributes"])

    def test_strict_otel_span_names_toggle_preserves_span_ids(self):
        session = "sess-otel-names"
        conv = {
            "entryAgent": "projects/123/locations/eu/apps/app1/agents/root_agent",
            "turns": [
                {
                    "rootSpan": {
                        "name": "root",
                        "startTime": "2026-12-10T10:00:00Z",
                        "endTime": "2026-12-10T10:00:04Z",
                        "childSpans": [
                            {
                                "name": "VAD",
                                "startTime": "2026-12-10T10:00:00.100Z",
                                "endTime": "2026-12-10T10:00:00.200Z",
                            },
                            {
                                "name": "LLM",
                                "startTime": "2026-12-10T10:00:01Z",
                                "endTime": "2026-12-10T10:00:02Z",
                                "attributes": {"agent": "root_agent", "model": "gemini-live-flash"},
                            },
                            {
                                "name": "Tool",
                                "startTime": "2026-12-10T10:00:02Z",
                                "endTime": "2026-12-10T10:00:02.500Z",
                                "attributes": {"name": "get_weather", "type": "OpenApiTool", "tool call id": "tc-1"},
                            },
                            {
                                "name": "Tool",
                                "startTime": "2026-12-10T10:00:02.600Z",
                                "endTime": "2026-12-10T10:00:03Z",
                                "attributes": {"name": "mcp_weather", "type": "McpTool", "tool call id": "tc-2"},
                            },
                            {
                                "name": "Callback",
                                "startTime": "2026-12-10T10:00:03.100Z",
                                "endTime": "2026-12-10T10:00:03.200Z",
                                "attributes": {"stage": "AfterModel"},
                            },
                            {
                                "name": "TTS",
                                "startTime": "2026-12-10T10:00:03.300Z",
                                "endTime": "2026-12-10T10:00:03.900Z",
                                "attributes": {"model": "gemini-composite", "voice": "Aoede"},
                            },
                        ],
                    }
                }
            ],
        }
        readable = convert_to_trace_spans(conv, [], [], [], "p", session, use_otel_span_names=False)
        strict = convert_to_trace_spans(conv, [], [], [], "p", session, use_otel_span_names=True)
        # Span IDs must be identical between readable and strict OTel span naming modes.
        self.assertEqual([s["span_id"] for s in readable], [s["span_id"] for s in strict])
        strict_names = [s["display_name"] for s in strict]
        self.assertEqual(
            strict_names,
            [
                "invoke_agent root_agent",
                "invoke_agent root_agent",
                "user_speech",
                "realtime_inference gemini-live-flash",
                "execute_tool get_weather",
                "tools/call mcp_weather",
                "Callback (AfterModel)",
                "generate_content gemini-composite",
            ],
        )

    def test_otlp_json_nested_any_value_and_resource_main_agent(self):
        from datetime import datetime, timezone

        t0 = datetime(2026, 12, 10, 10, 0, 0, tzinfo=timezone.utc)
        t1 = datetime(2026, 12, 10, 10, 0, 1, tzinfo=timezone.utc)
        res = build_otlp_resource_attributes(
            conv={"entryAgent": "projects/123/locations/eu/apps/weather-eu/agents/greeting-agent"},
            service_name="ces-tracer",
            project_id="my-proj",
        )
        self.assertEqual(
            res,
            {
                "service.name": "ces-tracer",
                "gcp.project_id": "my-proj",
                "gen_ai.main_agent.id": "projects/123/locations/eu/apps/weather-eu/agents/greeting-agent",
                "gen_ai.main_agent.name": "greeting-agent",
            },
        )
        # Fallback to CES app URI when entryAgent is absent
        res_fallback = build_otlp_resource_attributes(
            conv={},
            service_name="ces-tracer",
            project_id="my-proj",
            ces_project_id="ces-proj",
            ces_location="eu",
            ces_app_id="telco-app",
        )
        self.assertEqual(
            res_fallback["gen_ai.main_agent.id"],
            "projects/ces-proj/locations/eu/apps/telco-app",
        )
        self.assertEqual(res_fallback["gen_ai.main_agent.name"], "telco-app")

        span = {
            "trace_id": "a" * 32,
            "span_id": "b" * 16,
            "parent_span_id": "",
            "kind": OTLP_SPAN_KIND_CLIENT,
            "display_name": "LLM (root_agent)",
            "start_time": t0,
            "end_time": t1,
            "attributes": {
                "gen_ai.tool.call.arguments": {"city": "Paris", "tags": ["eu", None], "limit": 5},
            },
        }
        req = build_otlp_export_trace_request_json([span], resource_attributes=res)
        otlp_span = req["resourceSpans"][0]["scopeSpans"][0]["spans"][0]
        self.assertEqual(otlp_span["kind"], OTLP_SPAN_KIND_CLIENT)
        attr = otlp_span["attributes"][0]
        self.assertEqual(attr["key"], "gen_ai.tool.call.arguments")
        self.assertEqual(
            attr["value"],
            {
                "kvlistValue": {
                    "values": [
                        {"key": "city", "value": {"stringValue": "Paris"}},
                        {
                            "key": "tags",
                            "value": {"arrayValue": {"values": [{"stringValue": "eu"}, {}]}},
                        },
                        {"key": "limit", "value": {"intValue": "5"}},
                    ]
                }
            },
        )

    def test_extract_session_variables_merges_turns_without_mutating_input(self):
        original_x_headers = {
            "X-Call-Correlation-Id": "corr-001",
            "x-initial": "keep",
        }
        conv = {
            "turns": [
                {
                    "messages": [
                        {
                            "chunks": [
                                {
                                    "defaultVariables": {
                                        "route": "initial",
                                        "x-headers": original_x_headers,
                                        "session_metadata": {
                                            "client_metadata": {"visitor_id": "v1"},
                                            "tier": "gold",
                                        },
                                    }
                                },
                                {
                                    "updatedVariables": {
                                        "x-headers": {
                                            "x-added": "extra",
                                            "X-Vendor.Trace.Id": "vt-42",
                                        },
                                    }
                                },
                            ]
                        }
                    ]
                },
                {
                    "messages": [
                        {
                            "chunks": [
                                {
                                    "updatedVariables": {
                                        "route": "billing",
                                        "session_metadata": {
                                            "client_metadata": {"visitor_id": "v2"},
                                        },
                                        "is_verified": False,
                                        "retry_count": 0,
                                        "empty_str": "   ",
                                        "null_val": None,
                                    }
                                }
                            ]
                        }
                    ]
                },
            ]
        }

        merged = extract_session_variables(conv)
        self.assertEqual(merged["route"], "billing")
        self.assertEqual(
            merged["x-headers"],
            {
                "X-Call-Correlation-Id": "corr-001",
                "x-initial": "keep",
                "x-added": "extra",
                "X-Vendor.Trace.Id": "vt-42",
            },
        )
        self.assertEqual(
            merged["session_metadata"],
            {"client_metadata": {"visitor_id": "v2"}, "tier": "gold"},
        )
        self.assertFalse(merged["is_verified"])
        self.assertEqual(merged["retry_count"], 0)
        # Ensure original conversation dict was not mutated
        self.assertEqual(
            original_x_headers,
            {"X-Call-Correlation-Id": "corr-001", "x-initial": "keep"},
        )

    def test_extract_allowlisted_session_attributes_paths_and_types(self):
        conv = {
            "turns": [
                {
                    "messages": [
                        {
                            "chunks": [
                                {
                                    "defaultVariables": {
                                        "route": "billing",
                                        "x-headers": {
                                            "X-Call-Correlation-Id": "corr-abc-123",
                                            "X-Vendor.Trace.Id": "vt-99",
                                        },
                                        "session_metadata": {
                                            "client_metadata": {"visitor_id": "vis-7"}
                                        },
                                        "is_verified": False,
                                        "retry_count": 0,
                                        "confidence": 0.75,
                                        "tags": ["voice", "eu"],
                                        "blank": "   ",
                                        "missing_null": None,
                                        "unlisted_secret": "do-not-expose",
                                    }
                                }
                            ]
                        }
                    ]
                }
            ]
        }

        attrs = extract_allowlisted_session_attributes(
            conv,
            {
                "x-headers.x-call-correlation-id": "call.correlation_id",
                "x-headers.x-vendor.trace.id": "vendor.trace_id",
                "route": "ces.session.route",
                "session_metadata.client_metadata.visitor_id": "session.visitor_id",
                "is_verified": "ces.is_verified",
                "retry_count": "ces.retry_count",
                "confidence": "ces.confidence",
                "tags": "ces.tags",
                "blank": "ces.blank",
                "missing_null": "ces.missing_null",
                "does_not_exist": "ces.missing",
                "x-headers.x-missing": "ces.missing_header",
                "route ": "",  # blank target falls back to default prefix
            },
        )

        self.assertEqual(attrs["call.correlation_id"], "corr-abc-123")
        self.assertEqual(attrs["vendor.trace_id"], "vt-99")
        self.assertEqual(attrs["ces.session.route"], "billing")
        self.assertEqual(attrs["session.visitor_id"], "vis-7")
        self.assertIs(attrs["ces.is_verified"], False)
        self.assertEqual(attrs["ces.retry_count"], 0)
        self.assertEqual(attrs["ces.confidence"], 0.75)
        self.assertEqual(attrs["ces.tags"], '["voice","eu"]')
        self.assertEqual(attrs["ces.session.variable.route"], "billing")
        self.assertNotIn("ces.blank", attrs)
        self.assertNotIn("ces.missing_null", attrs)
        self.assertNotIn("ces.missing", attrs)
        self.assertNotIn("ces.missing_header", attrs)
        self.assertNotIn("unlisted_secret", attrs)

    def test_convert_to_trace_spans_session_vars_on_root_span_bypass_redact_pii(self):
        conv = {
            "name": "projects/p/locations/eu/apps/app1/conversations/sess-sv",
            "startTime": "2026-10-02T10:00:00Z",
            "endTime": "2026-10-02T10:00:05Z",
            "entryAgent": "projects/p/locations/eu/apps/app1/agents/root",
            "turns": [
                {
                    "messages": [
                        {
                            "role": "user",
                            "chunks": [
                                {"text": "My email is alice@example.com"},
                                {
                                    "defaultVariables": {
                                        "x-headers": {
                                            "X-Call-Correlation-Id": "corr-555",
                                        },
                                        "route": "initial",
                                        "phone_number": "+15550001111",
                                    }
                                },
                                {
                                    "updatedVariables": {
                                        "route": "support",
                                        "account_ref": "acct-999",
                                    }
                                },
                            ],
                        }
                    ],
                    "rootSpan": {
                        "name": "Turn",
                        "startTime": "2026-10-02T10:00:01Z",
                        "endTime": "2026-10-02T10:00:04Z",
                        "attributes": {"user_input": "My email is alice@example.com"},
                        "childSpans": [],
                    },
                }
            ],
        }

        spans = convert_to_trace_spans(
            conv,
            log_entries=[],
            incoming_call_entries=[],
            ces_response_entries=[],
            project_id="my-proj",
            session_id="sess-sv",
            redact_pii=True,
            session_variable_attributes={
                "x-headers.x-call-correlation-id": "call.correlation_id",
                "route": "ces.session.route",
                # Even if a target key happens to collide with a PII key name, explicit allowlist wins
                "account_ref": "phone_number",
            },
        )
        root_span = next(s for s in spans if s["parent_span_id"] == "")
        turn_span = next(s for s in spans if s["display_name"].startswith("Turn"))

        # Allowlisted variables appear on root span unredacted
        self.assertEqual(root_span["attributes"]["call.correlation_id"], "corr-555")
        self.assertEqual(root_span["attributes"]["ces.session.route"], "support")
        self.assertEqual(root_span["attributes"]["phone_number"], "acct-999")

        # Unlisted session variable value never leaks, and turn content stays redacted
        for span in spans:
            self.assertNotIn("+15550001111", json.dumps(span["attributes"]))
        self.assertEqual(turn_span["display_name"], "Turn 1")
        self.assertEqual(turn_span["attributes"]["user_input"], "<REDACTED>")
        self.assertNotIn("gen_ai.input.messages", turn_span["attributes"])

        # Empty allowlist adds nothing
        spans_default = convert_to_trace_spans(
            conv,
            log_entries=[],
            incoming_call_entries=[],
            ces_response_entries=[],
            project_id="my-proj",
            session_id="sess-sv",
            redact_pii=True,
        )
        root_default = next(s for s in spans_default if s["parent_span_id"] == "")
        self.assertNotIn("call.correlation_id", root_default["attributes"])
        self.assertNotIn("ces.session.route", root_default["attributes"])
        self.assertNotIn("phone_number", root_default["attributes"])

    def test_uuid_agent_ids_resolve_to_display_names_and_nested_mcptool_inherits_agent(self):
        root_uuid = "308e4ad5-7806-402a-9be3-5121e7009bdb"
        sub_uuid = "9a1b2c3d-4e5f-6789-abcd-0123456789ef"
        conv = {
            "name": "projects/my-proj/locations/eu/apps/app-uuid/conversations/sess-mcp-agent",
            "startTime": "2026-10-02T10:00:00Z",
            "endTime": "2026-10-02T10:00:10Z",
            "entryAgent": f"projects/123456789012/locations/eu/apps/app-uuid/agents/{root_uuid}",
            "turns": [
                {
                    "messages": [{"role": "user", "chunks": [{"text": "Check weather"}]}],
                    "rootSpan": {
                        "name": "Turn",
                        "startTime": "2026-10-02T10:00:01Z",
                        "endTime": "2026-10-02T10:00:09Z",
                        "childSpans": [
                            {
                                "name": "LLM",
                                "startTime": "2026-10-02T10:00:01Z",
                                "endTime": "2026-10-02T10:00:02Z",
                                "attributes": {
                                    "agent": root_uuid,
                                    "model": "gemini-live-flash",
                                },
                            },
                            {
                                "name": "Tool",
                                "startTime": "2026-10-02T10:00:02Z",
                                "endTime": "2026-10-02T10:00:03Z",
                                "attributes": {
                                    "type": "TransferToAgentTool",
                                    "name": "transfer_to_agent",
                                    "agent": root_uuid,
                                    "args": {"target_agent": sub_uuid},
                                },
                            },
                            {
                                "name": "Callback",
                                "startTime": "2026-10-02T10:00:03Z",
                                "endTime": "2026-10-02T10:00:06Z",
                                "attributes": {
                                    "stage": "BeforeAgent",
                                    "agent": f"projects/my-proj/locations/eu/apps/app-uuid/agents/{sub_uuid}",
                                },
                                "childSpans": [
                                    {
                                        "name": "Tool",
                                        "startTime": "2026-10-02T10:00:04Z",
                                        "endTime": "2026-10-02T10:00:05Z",
                                        "attributes": {
                                            "type": "McpTool",
                                            "name": "lookup_balance",
                                            # Nested tool omits agent (just like CES ToolTracer)
                                        },
                                    },
                                    {
                                        "name": "Tool",
                                        "startTime": "2026-10-02T10:00:05Z",
                                        "endTime": "2026-10-02T10:00:06Z",
                                        "attributes": {
                                            "type": "McpTool",
                                            "name": "lookup_transactions",
                                            # Internal wrapper agent name must be ignored
                                            "agent": "ToolExecutionAgent",
                                        },
                                    },
                                ],
                            },
                        ],
                    },
                }
            ],
        }
        agent_display_names = {
            f"projects/my-proj/locations/eu/apps/app-uuid/agents/{root_uuid}": "Root Agent",
            root_uuid: "Root Agent",
            f"projects/my-proj/locations/eu/apps/app-uuid/agents/{sub_uuid}": "Banking Subagent",
            sub_uuid: "Banking Subagent",
        }

        res = build_otlp_resource_attributes(
            conv=conv,
            service_name="ces-tracer",
            project_id="my-proj",
            agent_display_names=agent_display_names,
        )
        self.assertEqual(
            res["gen_ai.main_agent.id"],
            f"projects/123456789012/locations/eu/apps/app-uuid/agents/{root_uuid}",
        )
        self.assertEqual(res["gen_ai.main_agent.name"], "Root Agent")

        spans = convert_to_trace_spans(
            conv,
            log_entries=[],
            incoming_call_entries=[],
            ces_response_entries=[],
            project_id="my-proj",
            session_id="sess-mcp-agent",
            redact_pii=True,
            agent_display_names=agent_display_names,
        )
        by_name = {s["display_name"]: s for s in spans}

        # Root span keeps canonical URI in gen_ai.agent.id, human-readable displayName in gen_ai.agent.name
        root_span = by_name["Conversation: sess-mcp-agent"]
        self.assertEqual(
            root_span["attributes"]["gen_ai.agent.id"],
            f"projects/123456789012/locations/eu/apps/app-uuid/agents/{root_uuid}",
        )
        self.assertEqual(root_span["attributes"]["gen_ai.agent.name"], "Root Agent")

        # LLM span display name & attribute resolve UUID -> displayName
        self.assertIn("LLM (Root Agent)", by_name)
        self.assertEqual(by_name["LLM (Root Agent)"]["attributes"]["gen_ai.agent.name"], "Root Agent")

        # Transfer target UUID resolves to displayName
        xfer = by_name["TransferToAgentTool (transfer_to_agent)"]
        self.assertEqual(xfer["attributes"]["gen_ai.transfer.target.name"], "Banking Subagent")

        # Callback resolves full URI -> displayName, and both nested McpTools inherit it
        cb = by_name["Callback (BeforeAgent)"]
        self.assertEqual(cb["attributes"]["gen_ai.agent.name"], "Banking Subagent")
        mcp1 = by_name["McpTool (lookup_balance)"]
        mcp2 = by_name["McpTool (lookup_transactions)"]
        self.assertEqual(mcp1["attributes"]["gen_ai.agent.name"], "Banking Subagent")
        self.assertEqual(mcp2["attributes"]["gen_ai.agent.name"], "Banking Subagent")

    def test_entry_agent_uuid_falls_back_to_turn1_display_name_without_api_map(self):
        root_uuid = "308e4ad5-7806-402a-9be3-5121e7009bdb"
        conv = {
            "name": "projects/my-proj/locations/eu/apps/app-uuid/conversations/sess-fallback",
            "startTime": "2026-10-02T10:00:00Z",
            "endTime": "2026-10-02T10:00:05Z",
            "entryAgent": f"projects/123456789012/locations/eu/apps/app-uuid/agents/{root_uuid}",
            "turns": [
                {
                    "messages": [{"role": "greeting_agent", "chunks": [{"text": "Hello"}]}],
                    "rootSpan": {
                        "name": "Turn",
                        "startTime": "2026-10-02T10:00:01Z",
                        "endTime": "2026-10-02T10:00:04Z",
                        "childSpans": [
                            {
                                "name": "LLM",
                                "startTime": "2026-10-02T10:00:01Z",
                                "endTime": "2026-10-02T10:00:03Z",
                                "attributes": {"agent": "greeting_agent", "model": "gemini-live"},
                            }
                        ],
                    },
                }
            ],
        }
        res = build_otlp_resource_attributes(conv=conv, service_name="ces-tracer", project_id="my-proj")
        self.assertEqual(res["gen_ai.main_agent.name"], "greeting_agent")
        spans = convert_to_trace_spans(conv, [], [], [], "my-proj", "sess-fallback", redact_pii=True)
        root_span = next(s for s in spans if s["parent_span_id"] == "")
        self.assertEqual(root_span["attributes"]["gen_ai.agent.name"], "greeting_agent")

    def test_complete_conversation_start_time_fallback_and_precedence(self):
        conv = {
            "name": "projects/my-proj/locations/eu/apps/app-1/conversations/sess-times",
            "turns": [
                {
                    "messages": [],
                    "rootSpan": {
                        "name": "Turn",
                        "startTime": "2026-10-02T10:00:05Z",
                        "endTime": "2026-10-02T10:00:08Z",
                        "childSpans": [],
                    },
                }
            ],
        }
        complete_entry = {
            "insertId": "evt-complete",
            "timestamp": "2026-10-02T10:00:10Z",
            "protoPayload": {
                "methodName": "google.cloud.dialogflow.v2beta1.Conversations.CompleteConversation",
                "resourceName": "projects/my-proj/locations/eu/conversations/sess-times",
                "response": {
                    "startTime": "2026-10-02T10:00:02Z",
                    "endTime": "2026-10-02T10:00:10Z",
                },
            },
        }
        create_entry = {
            "insertId": "evt-create",
            "timestamp": "2026-10-02T10:00:01Z",
            "protoPayload": {
                "methodName": "google.cloud.dialogflow.v2beta1.Conversations.CreateConversation",
                "resourceName": "projects/my-proj/locations/eu/conversations/sess-times",
                "response": {
                    "startTime": "2026-10-02T10:00:01Z",
                },
            },
        }
        connect_entry = {
            "insertId": "evt-connect",
            "timestamp": "2026-10-02T10:00:00Z",
            "jsonPayload": {"action": "connectCall"},
        }

        # 1. CompleteConversation alone supplies both start_time and end_time (earlier than turn 1)
        spans_only_complete = convert_to_trace_spans(
            conv, [complete_entry], [], [], "my-proj", "sess-times"
        )
        root_only_complete = next(s for s in spans_only_complete if s["parent_span_id"] == "")
        self.assertEqual(root_only_complete["start_time"], datetime(2026, 10, 2, 10, 0, 2, tzinfo=timezone.utc))
        self.assertEqual(root_only_complete["end_time"], datetime(2026, 10, 2, 10, 0, 10, tzinfo=timezone.utc))

        # 2. CreateConversation still takes precedence over CompleteConversation.response.startTime
        spans_with_create = convert_to_trace_spans(
            conv, [complete_entry, create_entry], [], [], "my-proj", "sess-times"
        )
        root_with_create = next(s for s in spans_with_create if s["parent_span_id"] == "")
        self.assertEqual(root_with_create["start_time"], datetime(2026, 10, 2, 10, 0, 1, tzinfo=timezone.utc))

        # 3. incoming_call connectCall is not overwritten by CompleteConversation.response.startTime
        spans_with_connect = convert_to_trace_spans(
            conv, [complete_entry], [connect_entry], [], "my-proj", "sess-times"
        )
        root_with_connect = next(s for s in spans_with_connect if s["parent_span_id"] == "")
        self.assertEqual(root_with_connect["start_time"], datetime(2026, 10, 2, 10, 0, 0, tzinfo=timezone.utc))


if __name__ == "__main__":
    unittest.main()
