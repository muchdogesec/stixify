# Obstracts

## Product purpose and users

Obstracts turns public security blogs and RSS/Atom feeds into structured STIX
2.1 threat intelligence. It continuously collects current and historical posts,
extracts IoCs, TTPs and related context, and makes the results searchable and
available through REST, TAXII, MCP, and STIX exports.

Primary users are threat-intelligence and SOC teams, threat hunters, detection
and purple teams, and engineers building CTI automations. The product is both an
analyst research interface and a structured upstream source for TIPs and other
security systems.

## Feed subscriptions

Obstracts has no default feed. During onboarding, Obstracts automatically
selects feeds based on the intelligence requirements users choose. Treat
these as ordinary team subscriptions. Users can unsubscribe from them and
subscribe again. Use the team's subscription state for controls and bulk
selection. Ignore legacy `is_default` fields in older responses and fixtures.

## Repositories

| Repository | Owns |
| --- | --- |
| `obstracts` | Feed/post domain model, history retrieval integration, HTML/document processing, extraction jobs, STIX graph storage, topics/clustering, and core REST API |
| `obstracts_web_be` | Hosted users/teams/plans, feed subscriptions/bookmarks, team authorization, core proxy/presentation API, MCP tools, TAXII mapping, schemas and sitemaps |
| `obstracts_web_fe` | Feed/post/topic/observable/TTP browser workflows, bookmarks, integrations, staff feed/profile/job workflows |
| `obstracts_web_deploy` | Production services, Nginx routes, MCP/REST/TAXII gateways, backups, health/startup and deployment |

## Processing path

1. A user or staff member adds a feed and selects an extraction profile.
2. `history4feed` discovers the live feed and Wayback history, retrieves posts,
   and stores HTML/post metadata inside the core Django application.
3. Core Celery tasks use `dogesec_commons.stixifier.StixifyProcessor` to run
   `file2txt` in HTML/article mode, then `txt2stix` with the selected profile.
4. The processor emits STIX bundles plus extraction metadata, summaries,
   ATT&CK Navigator/Attack Flow context, and media artifacts.
5. `stix2arango` persists objects/relationships in per-feed ArangoDB
   collections; PostgreSQL stores feeds, posts, jobs, profiles, and clustering
   metadata.
6. The web backend authorizes the hosted team and proxies/presents core data to
   the frontend, public API, MCP, and TAXII clients.

Obstracts also calls CTI Butler and Vulmatch for knowledge-base and vulnerability
lookups used during extraction/enrichment. Those are service dependencies, not
code that should be copied into Obstracts.

## Feed consolidation

- Use one Obstracts feed per vendor blog. Combine relevant sections of the same blog in that feed. Keep independently published blogs on distinct URLs as separate feeds, such as Google Project Zero and Google Online Security Blog.
- When consolidating feeds, migrate subscriptions and backfill the combined feed with all existing posts from the legacy feeds. Deduplicate by canonical article URL and verify historical coverage before deleting the legacy feeds from Obstracts and removing their rows from the master spreadsheet. Keep only the combined feed in both places.

## Developer ownership guide

- Historical discovery, feed parsing, article retrieval: `history4feed` first,
  then its integration in `obstracts`.
- HTML/file-to-Markdown fidelity or OCR: `file2txt`.
- Extractor definitions, AI/pattern extraction, relationship generation,
  Attack Flow/Navigator output: `txt2stix`, then profile/orchestration behavior
  in `dogesec_commons` and `obstracts`.
- Feed/post/jobs/topics/core graph API: `obstracts`.
- Team subscriptions, bookmarks, hosted access rules, API keys, MCP adapter, or
  hosted proxy response: `obstracts_web_be` and possibly `web_commons`.
- Customer/staff interaction: `obstracts_web_fe` plus its API contract.
- Public host/path/body-size/container/backup change:
  `obstracts_web_deploy`.

## Important code surfaces

- Core routes: `obstracts/urls.py`; processing: `obstracts/cjob/tasks.py`;
  models/storage: `obstracts/server/models.py`.
- Web routes: `obstracts_web/urls.py`; product proxy/API: `obstracts_api/`;
  MCP: `obstracts_mcp/`; hosted team extensions: `obstracts_teams/`.
- Frontend routes include `/feeds`, `/posts`, `/topics`, `/observables`,
  `/ttps`, `/bookmark`, `/integrations`, and `/staff/...`.
- Deployment runs core, core Celery/beat, backend, backend Celery/beat,
  frontend, and Nginx. Dedicated API, TAXII, and MCP listeners proxy through the
  web backend.

## Production SSH

Use this route for authorized server work. On 22 December 2026, the deployer
session verified the production hostname, listed running containers and read
feed counts in both Core and the hosted backend.

1. Follow the [broker identity checks](../../AGENTS.md#1password-broker).
   In `SERVER-obstracts-web-prod`, locate the `Obstracts Production SSH Deployer User`
   Login. Confirm the destination against trusted production records. Verify
   the host key against a trusted fingerprint or existing known-hosts entry.
   A fresh `ssh-keyscan` result alone cannot authenticate the host.
2. Start an isolated, short-lived `ssh-agent`. Use `stage_document` on the
   standalone `deployer-obstracts-web-production-private` Document. Use
   `copy_login_field` on the `deployer-obstracts-web-production-private.pem`
   Login for its password. Feed it directly to `ssh-add -t 900` through a
   private clipboard-only `SSH_ASKPASS` helper. Immediately call
   `clear_clipboard` and `clear_staged_document`, even on failure.
3. Connect as `deployer` with `BatchMode=yes` and `StrictHostKeyChecking=yes`.
   Before privileged commands, confirm `hostname -s` returns
   `obstracts-web-production` and `id -un` returns `deployer`.
4. If sudo prompts, use the separate deployer user Login password via the
   broker. Pass it directly to sudo on standard input and clear the clipboard
   immediately. Keep credentials out of arguments, logs and command output.
   Use scoped `sudo docker ps` to discover live container names. Check the
   `obstracts` service for posts and jobs and `backend` for subscriptions
   and catalogue visibility. Start with read-only checks.
5. Close the session, stop the temporary agent and remove its helper and
   temporary files, including on error.

## Restarting during feed jobs

Obstracts supports restarting while checkpointed feed indexing jobs are
active. Use the ordinary deployment workflow. If work is pending, its check
requires recovery support in both the running and target Core images and
requires every pending job to be a feed job marked as restartable. Legacy
feed jobs, standalone PDF indexing, post reprocessing, and other job types
still block ordinary restarts.

Before restarting, record the original feed job IDs, saved progress, and
worker claims. Check database headroom and the pinned target image. After
the old workers stop, the deploy script releases orphaned claims and makes
unfinished work due. Verify the running image and worker readiness, then
check that the same jobs complete, advance, or have a live replacement claim.
Keep existing cancellation requests in effect.

On December 8, 2026, the production rollout automatically released four
extraction checkpoints and made three retrieval jobs ready to dispatch.
All seven tracked feed jobs advanced under their original IDs. A subsequent
ordinary deployment attempt stopped before restarting services while post
reprocessing and topic clustering were active. Discovery and feed PDF
recovery also passed the isolated worker-kill test with fixture external
calls.
[Production rollout](https://github.com/muchdogesec/obstracts_web_deploy/actions/runs/48047852080) ·
[Production guard check](https://github.com/muchdogesec/obstracts_web_deploy/actions/runs/48048600829) ·
[Core restart tests](https://github.com/muchdogesec/obstracts/actions/runs/48044247721)

## Validation focus

Exercise feed isolation, team authorization, subscription limits, default-feed
rules, retries/cancellation, extraction-profile compatibility, Arango collection
selection, and schemas across both REST and MCP. Pipeline tests must distinguish
mocked processor coverage from a real core stack with PostgreSQL, Redis,
ArangoDB, worker, and seed feed.

## OpenRouter workspace

Use the approved AI-codex Chrome profile and verify that the OpenRouter
profile belongs to `ai-codex@dogesec.com`. Switch to the `dogesec` organization
and select the [`obstracts` workspace](https://openrouter.ai/workspaces/obstracts/keys).
Set an explicit spending limit on every key created for Obstracts. Use the
smallest limit that covers the intended workload, and keep total production
AI spend below USD 50 per month. Include provider-direct usage in that total.
OpenRouter workspace credits measure OpenRouter activity only.

## Supporting repositories

`history4feed`, `file2txt`, `txt2stix`, `dogesec_commons`, `stix2arango`,
`web_commons`, `arango_taxii_server`, `ctibutler`, and `vulmatch`.

Public positioning is maintained in `obstracts-website`.

The `dogesec-obstracts` OpenCTI connector is a production-critical downstream
API consumer. See [external API consumers](../components/external-api-consumers.md).
