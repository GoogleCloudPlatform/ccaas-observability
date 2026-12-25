---
name: audit-alert-policy-fidelity
description: >-
  Audits Google Cloud Monitoring Alert Policies for semantic fidelity issues,
  including display name vs. threshold drift, TPS vs. cumulative delta unit
  mismatches, hidden filter exclusions, rapid auto-close risks, and false
  auto-resolve events.
---

# Audit Alert Policy Fidelity Skill

Use this skill when an alert fires unexpectedly, fails to fire when a dashboard crosses a threshold, or auto-resolves while users are still reporting impact. It audits Cloud Monitoring alert policy definitions to catch configuration drift and semantic mismatches.

---

## 1. Fetch Alert Policy & Recent Violation Events

### Inspect Policy Definition
```bash
gcloud monitoring policies describe <POLICY_ID> \
  --project=<MONITORING_PROJECT_ID> \
  --format=json
```
Or list by display name substring:
```bash
gcloud monitoring policies list \
  --project=<MONITORING_PROJECT_ID> \
  --filter='displayName:"<POLICY_NAME_SUBSTRING>"' \
  --format=json
```

### Check Recent Violation Open / Auto-Resolve Events
```bash
gcloud logging read 'labels.policy_id="<POLICY_ID>" timestamp>="<START_UTC>"' \
  --project=<MONITORING_PROJECT_ID> \
  --limit=25 \
  --format="table(timestamp,labels.activity_type_name,labels.violation_id,labels.terse_message)"
```

---

## 2. Core Fidelity Checks

Inspect each condition in `conditions[]` (`conditionThreshold` or `conditionAbsent`) and `alertStrategy` against the following anti-patterns:

| Check | Severity | What to Look For |
| :--- | :--- | :--- |
| **Display Name vs. Threshold Drift** | **HIGH** | Condition `displayName` states one threshold (e.g., `> 12000`) while `thresholdValue` is different (e.g., `16000`). |
| **TPS / Rate vs. Cumulative Delta Mismatch** | **HIGH** | Policy/condition is named "TPS" or "RPS", but uses `perSeriesAligner: ALIGN_DELTA` over an `alignmentPeriod > 1s` (e.g., `300s`). A threshold of `16,000` over `300s` is actually **53.3 TPS**, not 16,000 TPS. |
| **Hidden Filter Exclusions** | **MEDIUM** | Alert filter excludes specific labels (e.g., `proxy_name != "healthcheck"` or `agent_id != one_of(...)`) that dashboards do not exclude — causing chart vs. alert discrepancies. |
| **Catch-All Exclusion Drift** | **MEDIUM** | A resource has a dedicated higher-threshold condition in the same policy, but was omitted from the catch-all condition's `!=` exclusion list, causing duplicate or premature alerts. |
| **False Absence Auto-Resolve** | **MEDIUM** | `conditionAbsent` policies can emit `ViolationAutoResolveEventv1` when the underlying time series expires (typically after ~24h of no data), even when the pipeline is still down. Always verify the raw metric/logs directly. |
| **Rapid Auto-Close Trap** | **MEDIUM** | Short `alertStrategy.autoClose` windows (`<= 4h`) may auto-close active incidents during overnight traffic lulls or regional traffic drains. |
| **Zero-Duration Sensitivity** | **LOW** | `duration: "0s"` fires on a single alignment window blip without sustained confirmation. |

---

## 3. Remediation Checklist

1. **Keep Names and Thresholds in Sync:** Update condition `displayName` whenever `thresholdValue` changes in Terraform or Console.
2. **Use `ALIGN_RATE` for True Rate Alerts:** If alerting on TPS/RPS, use `ALIGN_RATE`; if using `ALIGN_DELTA` over `300s`, name the condition accurately (e.g., `Requests per 5m > 16,000`).
3. **Align Dashboard & Alert Filters:** Keep exclusion filters identical between Cloud Monitoring dashboards and alert policies.
4. **Verify Auto-Resolves:** Before closing an incident on `ViolationAutoResolveEventv1`, confirm via logs or metrics that healthy traffic/uploads actually resumed rather than draining or expiring.
