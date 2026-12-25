---
name: triage-data-access-and-deploy-audits
description: >-
  Triages Cloud Audit Data Access alerts (separating benign read-only Console UI
  checks from real mutations) and correlates Dialogflow CX Agents.RestoreAgent
  CI/CD deployments across voice and chat host projects.
---

# Triage Data Access & Deployment Audit Alerts Skill

Use this skill when investigating Data Access audit alerts (`cloudaudit.googleapis.com/data_access`), unexpected admin activity, or verifying whether a routing/behavior regression correlates with a recent Dialogflow CX deployment.

---

## 1. Triaging Data Access Audit Alerts

### Step 1: Identify Triggering Principal, Service & Method
```bash
gcloud logging read 'labels.policy_id="<DATA_ACCESS_POLICY_ID>" timestamp>="<START_UTC>"' \
  --project=<MONITORING_PROJECT_ID> \
  --limit=20 \
  --format='table(timestamp,labels.activity_type_name,labels.terse_message)'
```

### Step 2: Inspect the Underlying Audit Log Entry
```bash
gcloud logging read 'logName:"cloudaudit.googleapis.com%2Fdata_access"
protoPayload.authenticationInfo.principalEmail="<PRINCIPAL_EMAIL>"
timestamp>="<START_UTC>"' \
  --project=<LOGS_PROJECT_ID> \
  --limit=20 \
  --format=json
```
Evaluate these key fields before escalating:
- **`protoPayload.authorizationInfo[].permissionType`:** Distinguish strictly read-only (`ADMIN_READ`, `DATA_READ`) from mutating operations (`ADMIN_WRITE`, `DATA_WRITE`).
- **`protoPayload.methodName` & `protoPayload.serviceName`:** Check whether the method is an automatic GCP Console UI background check rather than an explicit data export or mutation.
- **`protoPayload.requestMetadata.callerSuppliedUserAgent`:** Browser user-agent (`Mozilla/5.0 ...`) indicates interactive Console browsing vs. CLI/SDK/automation (`google-cloud-sdk`, `grpc-python`).

### Common Benign Console UI False Positives
- **`aiplatform.googleapis.com` → `google.cloud.aiplatform.ui.ModelGardenService.CheckPublisherModelAccessControl` (`ADMIN_READ`):** Fired automatically by the GCP Console when a user opens Vertex AI / Model Garden. Often missed by read-only regex exclusions (`get|list|query|search`). Confirm with the user for audit closure and consider adding the method to your metric's exclusion filter.

---

## 2. Correlating Dialogflow CX Deployments (`Agents.RestoreAgent`)

### Important Architecture Facts
- **CI/CD Deployments Appear as `Agents.RestoreAgent`:** Automated Dialogflow CX promotion pipelines typically deploy releases from NPE to PROD by calling **`google.cloud.dialogflow.cx.v3beta1.Agents.RestoreAgent`** with `request.agentUri = "gs://<EXPORT_BUCKET>/<AGENT_BUNDLE>"`. Seeing `RestoreAgent` in Admin Activity logs usually indicates a standard CI/CD release, not a disaster-recovery backup restore.
- **Check the Right Host Project:** In multi-project GECX topologies, voice agents and chat agents frequently live in **different GCP projects** (e.g., voice agents in a dedicated Dialogflow project, chat agents in the CCaaS project). Verify the agent's host project from `gecx_environments.yaml` or runtime `currentPlaybooks` / `currentPage` resource paths before querying audit logs.

### Query Agent Deployment History
```bash
gcloud logging read 'protoPayload.serviceName="dialogflow.googleapis.com"
logName:"cloudaudit.googleapis.com%2Factivity"
protoPayload.resourceName:"agents/<AGENT_ID>"
timestamp>="<START_UTC>"' \
  --project=<AGENT_HOST_PROJECT_ID> \
  --limit=20 \
  --format='table(timestamp,protoPayload.authenticationInfo.principalEmail,protoPayload.methodName,protoPayload.request.agentUri,protoPayload.status)'
```

### What to Check
- Compare the `RestoreAgent` timestamp against the exact onset of a routing deflection, queue volume drop, or webhook error spike.
- Check for **back-to-back `RestoreAgent` calls** on the same agent (e.g., an initial release followed by a same-day re-deploy or hotfix) versus a broader release batch across multiple agents.
