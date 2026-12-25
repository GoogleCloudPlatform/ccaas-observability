# Gemini for CX Observability Agent Skills

This directory contains reusable, vendor-agnostic agent skills for discovering, querying, auditing, and triaging **Google Cloud Contact Center as a Service (CCaaS / CCAIP)**, **Dialogflow CX**, **CX Agent Studio (CES)**, and **CX Insights** environments.

All skills use parameterized placeholders (e.g., `<LOGS_PROJECT_ID>`, `<MONITORING_PROJECT_ID>`, `<AGENT_ID>`, `<PROXY_NAME>`) so they can be adapted to any GCP project topology or `gecx_environments.yaml` configuration. Legacy skill and config names retain the `gecx` identifier for backwards compatibility.

## Available Skills

| Skill | Purpose |
| :--- | :--- |
| [**discover-gecx-environments**](discover-gecx-environments/SKILL.md) | Discovers CCaaS contact centers, Dialogflow CX agents, Conversation Profiles, CES apps, CX Insights locations, and log destinations via REST APIs; generates `gecx_environments.yaml`. |
| [**query-gecx-logs**](query-gecx-logs/SKILL.md) | Queries and correlates Cloud Logging and BigQuery Log Analytics across CCaaS, Dialogflow CX/ES, CES, Telephony Ingestion, and CX Insights. |
| [**audit-alert-policy-fidelity**](audit-alert-policy-fidelity/SKILL.md) | Audits Cloud Monitoring alert policies for display name vs. threshold drift, TPS vs. cumulative delta unit mismatches, hidden filter exclusions, and false absence auto-resolves. |
| [**triage-dfcx-apigee-webhooks**](triage-dfcx-apigee-webhooks/SKILL.md) | Triages Dialogflow CX webhook 4xx/5xx errors, Apigee proxy faults, TPS spikes, and DFCX ↔ CES handoff loops by correlating Monitoring incidents, DFCX `Execution Sequence`, and Apigee logs. |
| [**correlate-ccaip-agent-location**](correlate-ccaip-agent-location/SKILL.md) | Correlates CCaaS agent-side errors (e.g., `TwilioVoipDevice` WebRTC drops) with physical site, vendor, and WFH metadata to separate local site/VDI network issues from platform/edge blips. |
| [**triage-data-access-and-deploy-audits**](triage-data-access-and-deploy-audits/SKILL.md) | Triages Data Access audit alerts (separating benign read-only Console UI checks from mutations) and correlates Dialogflow CX `Agents.RestoreAgent` CI/CD deployments across host projects. |

## Directory Structure

```text
skills/
├── README.md
├── discover-gecx-environments/
│   └── SKILL.md
├── query-gecx-logs/
│   └── SKILL.md
├── audit-alert-policy-fidelity/
│   └── SKILL.md
├── triage-dfcx-apigee-webhooks/
│   └── SKILL.md
├── correlate-ccaip-agent-location/
│   └── SKILL.md
└── triage-data-access-and-deploy-audits/
    └── SKILL.md
```

## Adapting to Your Environment

1. Run `discover-gecx-environments` first to populate your local `gecx_environments.yaml` (see [gecx_environments.yaml.sample](../gecx_environments.yaml.sample)).
2. Replace placeholders (`<LOGS_PROJECT_ID>`, `<MONITORING_PROJECT_ID>`, `<CCAIP_BQ_DATASET>`, etc.) with your project and resource identifiers, or let your AI assistant resolve them from `gecx_environments.yaml`.
