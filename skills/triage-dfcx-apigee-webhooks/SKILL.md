---
name: triage-dfcx-apigee-webhooks
description: >-
  Triages Dialogflow CX webhook 4xx/5xx errors, Apigee proxy error and TPS
  alerts, and DFCX <-> CES (NGA) handoff loops. Correlates Cloud Monitoring
  incidents with Dialogflow CX Execution Sequence and Apigee fault logs to
  assess root cause and real customer impact.
---

# Triage Dialogflow CX Webhooks, Apigee Faults & Handoff Loops Skill

Use this skill when investigating Dialogflow CX webhook 4xx/5xx alerts, Apigee proxy error spikes, or Apigee throughput/TPS breaches in a GECX environment.

---

## 1. Check Alert State & Triggering Labels

Confirm whether the violation is still open or auto-resolved, and extract the triggering `Agent` / `Proxy` / `Response_Code` labels:

```bash
gcloud logging read 'labels.policy_id="<POLICY_ID>" timestamp>="<START_UTC>"' \
  --project=<MONITORING_PROJECT_ID> \
  --limit=25 \
  --format="table(timestamp,labels.activity_type_name,labels.violation_id,labels.terse_message)"
```

---

## 2. Correlate Dialogflow Webhook Errors with Apigee Fault Logs

### A. Dialogflow CX Webhook Errors
> [!NOTE]
> Dialogflow CX often logs webhook HTTP 4xx/5xx failures at `INFO` severity inside `jsonPayload.message`. Do not filter solely by `severity>=ERROR`.

```bash
gcloud logging read 'log_id("dialogflow-runtime.googleapis.com/requests")
labels.agent_id="<AGENT_ID>"
jsonPayload.message=~"HTTP status code: (4|5)"
timestamp>="<START_UTC>"' \
  --project=<LOGS_PROJECT_ID> \
  --limit=100 \
  --format=json
```
Aggregate by **webhook URL**, **HTTP status code**, and **distinct `labels.session_id`** to distinguish a broad outage from 1–2 looping sessions.

### B. Apigee Proxy Faults & Backend Payloads
```bash
gcloud logging read 'jsonPayload.api_proxy="<PROXY_NAME>"
severity=ERROR
timestamp>="<START_UTC>"' \
  --project=<LOGS_PROJECT_ID> \
  --limit=100 \
  --format=json
```
Inspect:
- `jsonPayload.fault_information.fault_reason`
- `jsonPayload.fault_information.fault_additional_info` (`backend_response_code`, `backend_response_payload`)
- `jsonPayload.application_logs.proxy_inputs` (from matching `INFO` logs for the same `dfcx_session_id` and `webhook_tag`) — check for **unresolved Dialogflow parameter literals** (e.g., `"$session.params.<param>"`) or empty mandatory fields.

### C. Isolate Top Proxies During Apigee TPS / Volume Spikes
Query Cloud Monitoring `timeSeries` on your Apigee request-count metric over the spike window grouped by **`metric.label.proxy_name`** (not `resource.label.proxy_name`) to pinpoint whether a single proxy (e.g., an authentication or routing webhook) surged above baseline.

---

## 3. Pinpoint Exact Flow, Page, Playbook, or Handoff Loop

For a failing or high-frequency `session_id`, inspect `jsonPayload.queryResult` in `dialogflow-runtime.googleapis.com/requests`:
- **`currentFlow` & `currentPage`:** Identify the deterministic flow and page calling the webhook.
- **`generativeInfo`:** Confirm whether a Generative Playbook is active or if the session is in deterministic flows (`playbooks/-/examples/-`).
- **`diagnosticInfo['Execution Sequence']`:** Trace `FlowState`, `PageState`, `FunctionExecution.Webhook` (`URL`, `Tag`, `Latency`, `Status`), and `TriggeredEvent` (e.g., `webhook.error.unavailable`).

### Detecting DFCX ↔ CES (NGA) Ping-Pong Handoff Loops
When a single session (or small set of sessions) fires dozens of identical webhook calls per minute (driving both 5xx and TPS spikes):
1. Check `Execution Sequence` for a handoff payload (e.g., `transferToNga` / external app transfer) emitted right after a webhook failure or `Fail` status.
2. Verify whether the target CES/NGA app immediately hands the session right back to the same DFCX entry/return page, creating an infinite loop every 0.5–2 seconds.
3. Capture the parent flow ID, sub-flow ID, page ID, target CES app ID, and 2–3 sample `session_id`s for the VA engineering team.

---

## 4. Assess Real Customer Impact & Common Pitfalls

- **Distinct Callers vs. Retries:** Always deduplicate failing sessions by `labels.session_id` and `call_id` before estimating customer impact.
- **Apigee Log Multiplication:** A single failed Apigee request can emit multiple `ERROR` entries (fault + access summary). Deduplicate by `message_id` or `dfcx_session_id`.
- **Early `ExtractVariables` Aborts:** When an Apigee `ExtractVariables` policy fails early in the request pipeline, `dfcx_session_id`, `dfcx_agent_id`, and `webhook_tag` are logged as empty (`""`). Cross-check DFCX runtime logs in the same time window to confirm whether live customer sessions are affected.
- **Backend 4xx Mapped to 500:** Apigee response-check policies frequently translate upstream `401` or `429` responses into HTTP `500` returned to Dialogflow.
- **`debugMode: true` Caveat:** Some production telephony/CES integrations set `debugMode: true` on all live calls. Always compare against normal live traffic before assuming a session is a test call.
