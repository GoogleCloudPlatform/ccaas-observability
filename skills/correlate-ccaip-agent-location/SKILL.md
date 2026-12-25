---
name: correlate-ccaip-agent-location
description: >-
  Correlates CCaaS (CCAIP) agent IDs from Cloud Logging error spikes (e.g.,
  TwilioVoipDevice WebRTC errors, agent disconnects, or site slowness) with
  physical site, vendor/company, and WFH metadata in BigQuery to isolate local
  site network issues from platform or edge-gateway blips.
---

# Correlate CCaaS Agent Location & Site Impact Skill

Use this skill when investigating CCaaS error spikes, Twilio WebRTC (`TwilioVoipDevice`) connectivity errors, agent disconnects, or reports of slowness from a specific location to determine whether impact is isolated to one office/site, one vendor/VDI, or spread across multiple regions.

---

## 1. Extract Impacted Agent IDs from CCaaS Logs

Pull impacted `jsonPayload.user_id` values and `jsonPayload.client_timezone` from CCaaS logs during the incident window:

```bash
gcloud logging read 'resource.type="contactcenteraiplatform.googleapis.com/ContactCenter"
jsonPayload.channel="TwilioVoipDevice"
jsonPayload.message:"Handle Twilio device error"
timestamp>="<START_UTC>" AND timestamp<="<END_UTC>"' \
  --project=<LOGS_PROJECT_ID> \
  --limit=500 \
  --format='table(timestamp,jsonPayload.user_id,jsonPayload.client_timezone,jsonPayload.message.slice(0:90))'
```

### Common Twilio Voice SDK Error Codes
| Code | Error | Typical Layer |
| :--- | :--- | :--- |
| `31005` | `ConnectionError` | WebSocket / signaling or media connection dropped mid-call |
| `31009` | `TransportError` | No transport available (local network / VPN / proxy / firewall block) |
| `31000` | `UnknownError` | Generic SDK transport/session failure (often paired with `31005`/`31009`) |
| `53405` | `ConnectionError` | Media connection failure |
| `20104` | `AccessTokenExpired` | Stale browser tab / token refresh issue (usually isolated client-side) |
| `31402` | `AcquisitionFailedError` | Browser microphone/headset permission or hardware issue (client-side) |

---

## 2. Correlate Agent IDs with Site, Vendor & WFH Metadata

> [!IMPORTANT]
> In many CCaaS BigQuery exports (`<CCAIP_BQ_DATASET>.users`), `users.location` and `company_locations` are unpopulated (`NULL`), and `jsonPayload.client_timezone` only reflects the workstation/VDI OS clock (remote/offshore VDI pools often standardize on one timezone). Whenever available, join against an HR/agent-roster reference table containing physical `Site`, `Company`/`Vendor`, and `WorkingFromHomeFlag`.

### Option A: Join with an Agent Location Reference Table (Preferred)
```sql
WITH impacted_agents AS (
  -- Replace with (agent_id, error_count) pairs extracted from Step 1
  SELECT * FROM UNNEST([
    STRUCT(<AGENT_ID_1> AS agent_id, <ERR_CNT_1> AS err_cnt),
    STRUCT(<AGENT_ID_2> AS agent_id, <ERR_CNT_2> AS err_cnt)
  ])
)
SELECT
  COALESCE(m.Company, '(Unmapped)') AS company,
  COALESCE(m.Site, '(Unmapped)') AS site,
  m.WorkingFromHomeFlag AS is_wfh,
  COUNT(DISTINCT a.agent_id) AS affected_agents,
  SUM(a.err_cnt) AS total_errors
FROM impacted_agents a
LEFT JOIN `<PROJECT_ID>.<DATASET>.<AGENT_LOCATION_TABLE>` m
  ON a.agent_id = m.agent_id
GROUP BY company, site, is_wfh
ORDER BY total_errors DESC, affected_agents DESC;
```
*Check `MAX(agent_id)` in your reference table if a large share of agents return `(Unmapped)` — stale roster syncs will miss newer CCaaS `user_id`s.*

### Option B: Fallback via CCaaS Team Hierarchy (`<CCAIP_BQ_DATASET>`)
When an agent is unmapped or no roster table exists, derive vendor/queue grouping from CCaaS team memberships:
```sql
WITH latest_teams AS (
  SELECT id, name, parent_id
  FROM `<CCAIP_PROJECT_ID>.<CCAIP_BQ_DATASET>.teams`
  QUALIFY ROW_NUMBER() OVER (PARTITION BY id ORDER BY timestamp DESC) = 1
),
latest_tm AS (
  SELECT user_id, team_id
  FROM `<CCAIP_PROJECT_ID>.<CCAIP_BQ_DATASET>.team_memberships`
  WHERE user_id IN (<AGENT_IDS_CSV>)
  QUALIFY ROW_NUMBER() OVER (PARTITION BY user_id, team_id ORDER BY timestamp DESC) = 1
)
SELECT
  tm.user_id,
  STRING_AGG(DISTINCT t.name, ' | ') AS teams
FROM latest_tm tm
JOIN latest_teams t ON tm.team_id = t.id
GROUP BY tm.user_id;
```

---

## 3. Interpreting Impact Patterns

- **Single `Site` with `WorkingFromHomeFlag = FALSE`:** Strong indicator of a **local office network, WAN/firewall, or site ISP issue** — not a CCaaS platform outage.
- **Single `Company`/Vendor across multiple sites or WFH:** Points to a **shared vendor VDI pool, corporate VPN, or forward proxy** issue.
- **Multiple `Company` + multiple `Site` + both On-site & WFH spiking together:** Points to a **Twilio edge gateway, regional carrier, or CCaaS platform** event.
- **Zero CCaaS/Twilio errors for reported agents (with `fail_reason = 0` on calls):** Points to a **local browser, workstation, or corporate proxy latency** issue; request a browser HAR trace from affected agents.
