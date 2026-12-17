# December usage changes

Ollama Cloud polling is paused by default. Use **Poll Ollama Cloud** on the dashboard to re-enable it. This affects the cloud usage dashboard only. Local Ollama inference and its processes are unchanged. Historical cloud snapshots remain stored.

The relay persists the toggle in `settings.json` beside `routes.json`. GET `/settings` returns `ollamaCloudEnabled`; POST `/settings` accepts that boolean. The extension uses the relay setting when available and its local preference otherwise. Reload the installed extension once after updating its files so its worker loads this release.

Budget routes support `primaryBucket` and `backupBucket` values `other` or `cursor`. A Cursor route then uses that bucket plus any shared weekly limit. Missing bucket data stays unknown. `preferHighestHeadroom: true` selects the backup seat when it has more measured headroom, including before the primary falls below 20%. Fikra wallet dollars remain separate from percentage allowances.

HP routes were seeded for Coding, Research, Background/Cron, and Cursor Other models. Coding compares the two ChatGPT seats. Research and background work prefer Fikra, with ChatGPT backups. The Cursor route uses `gpt-5.3-codex`, which is present in the live Cursor catalog. `gemini-4-neon` was absent. Cursor billing remains controlled by Cursor; confirm subsequent usage against its Other-model meter.

HP and Contabo Hermes now prefer Fikra `deepseek-v4.1-flash-1017`. Their cron defaults use the installed Hermes keys `cron.model_provider` and `cron.model`. Eleven enabled HP agent jobs were explicitly pinned. Contabo had zero enabled Hermes cron jobs in its own jobs file. A named `chatgpt-balanced` fallback uses the existing HP CLIProxyAPI pool over localhost on HP and Tailscale HTTPS from Contabo. Both ChatGPT accounts passed live read-only usage checks. CLIProxyAPI already had round-robin selection, refresh credentials, and quota-error failover. This does not predict a future burst cap.

HP's automatic value-router Nous routes are paused. Explicit interactive Nous access remains available. The doctor now tries Fikra first and stops live probing after success. Its schedule changed from every 15 minutes to 01:15 EAT on both hosts. Cron model defaults survive doctor updates. Backups use the suffix `bak-usage-opt-20261217`. Revisit the Nous pause after its December 30 reset and the Cursor preference after December 23.

| Host | Job | Before EAT | After EAT |
| --- | --- | --- | --- |
| HP | Scholarship monthly driver | 08:00 on 25th | 02:10 on 25th |
| HP | LinkedIn draft for approval | 09:00 on 1st | 02:30 on 1st |
| Both | Provider doctor | Every 15 minutes | 01:15 daily |
| Contabo | AHP briefs pull | Wednesday 10:30 | Wednesday 01:30 |
| Contabo | Consulting TOR queue | Every 2 hours at :25 | 01:25 and 03:25 |
| Contabo | Summit enrichment | Every 15 minutes | Every 15 minutes, 01:00–04:45 |
| Contabo | Unit numbering sync | M/W/F 06:00 | M/W/F 02:00 |
| Contabo | SDHUD batch upload | Daily 09:00 | Daily 03:00 |
| Contabo job container | Failure learning | Every 2 hours at :40 | Daily 02:40 |
| Contabo job container | Policy learning | Every 2 hours at :50 | Daily 03:10 |
| Contabo consulting container | Failure learning | Every 2 hours at :45 | Daily 02:45 |
| Contabo consulting container | Policy learning | Every 2 hours at :55 | Daily 03:20 |
| Contabo article container | Idea refresh | 08:00 on 1st/15th | 02:00 on 1st/15th |

Class capture, live monitors, timed reminders, morning briefs, and application submission pipelines keep their schedules.

Antigravity was already authenticated through `agy` with 20 models and passed a minimal live Hermes request on HP. Fikra passed minimal live requests on HP and Contabo.

T3 project-default changes were rejected with `capability_denied` because this run came through a restricted linked environment. Those project settings remain unchanged. Cursor CLI's own supported model preference was updated. No direct database workaround was used.

Validation: 56 JavaScript tests, 14 Python tests including real localhost settings requests, syntax checks, and whitespace checks passed. The doctor regression check confirmed a successful first provider triggers one probe only. Container crontabs are validated before graceful reload.
