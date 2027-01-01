# Shared DOGESEC agent guidance

## Operator identity and authority

- For DOGESEC and Signals Corps work, use only `ai-codex@dogesec.com` or the
  documented service-specific username for that identity. GitHub uses username
  `dylan-dogesec` and commit email `ai-codex@dogesec.com`.
- Verify the authenticated identity before using a browser, connector, CLI,
  or API for DOGESEC work. Recheck when the account, profile, or connection
  changes. For GitHub CLI, `gh api user --jq .login` must return
  `dylan-dogesec`. Before committing, verify the author email and use
  `ai-codex@dogesec.com` if the checkout has a different default.
- If a session belongs to another person or its identity cannot be verified,
  establish the approved AI Codex session before continuing that part of the
  task. An existing personal session is never a fallback, even for read-only
  work.
- Any service session authenticated as that identity is the agent's own
  operational and testing account. For an authorized task, the agent may
  perform any in-scope account action end to end without requesting extra
  permission merely because the action changes that account.
- This authority includes account and service configuration, OAuth consent,
  credential lifecycle, API-key management, test resources, deployments,
  releases, rollbacks, and cleanup. Keep actions within the active objective,
  preserve required checks, minimize blast radius, and respect platform-required
  confirmations and human-verification controls.
- New spend is pre-approved only when the exact service remains at or below USD
  50 per month recurring and USD 50 one-time. Ask immediately before enabling a
  change that could exceed either threshold.

## Browser identity

- Use only the Google Chrome profile `AI-codex` for agent-operated
  browser work. Select tabs from that profile explicitly, then verify the
  signed-in service account as `ai-codex@dogesec.com` or its documented
  service-specific identity. The selected Chrome profile alone does not
  verify the service account.
- Never use a personal, Guest, temporary, or substitute browser profile. Close
  all task-created tabs and groups when browser work finishes, while preserving
  unrelated user tabs and unsaved work.
- Never use passkeys. Use the DOGESEC EU 1Password broker's stored username,
  password, and TOTP flow when authentication is required.

## 1Password broker

- Use the configured `dogesec_1password` MCP broker as the first resort for
  DOGESEC credentials. It must report tenant `dogesec.1password.eu` and the
  `ai-codex@dogesec.com` service-account identity through its `status` tool.
- Never use the local 1Password desktop app, browser extension, a personal
  1Password account, or another tenant for agent-operated work.
- Store logins, TOTP seeds, and recovery codes for the agent's accounts in
  the `Codex` vault. Store product-owned credentials in the owning product's
  vault for the matching environment. This includes OAuth client secrets,
  API keys, deployment and runtime secrets, signing keys, and tokens for
  integrations owned by that product.
- Use `SERVER-obstracts-web-prod` for Obstracts production credentials.
  Reserve the Signals Corps Control Plane vaults for credentials owned by
  the control plane itself. If the owning product's vault is unavailable,
  resolve access before saving the credential.
- When moving a credential, check for an existing item and references to
  the old vault or item ID. Verify the destination and update any references
  affected by the move.
- If the broker lacks a move operation, use the official 1Password CLI with
  the same authorized DOGESEC service account. Verify the account and vaults
  before moving items. Pass the token only to the CLI process and clear the
  clipboard promptly.
- Prefer broker operations that copy usernames, passwords, concealed fields, or
  TOTP codes directly to the clipboard without returning them to the model.
  Paste only into the intended service and clear the clipboard immediately.
- Never print, quote, log, commit, or place passwords, TOTP seeds or codes,
  recovery codes, API keys, or other secrets in chat, command output, fixtures,
  or source control.
- Update existing 1Password items instead of creating duplicates. Use the
  broker's staged-document flow for existing recovery documents and clear the
  staged file immediately after its bounded use.
- If the broker is missing, reports the wrong tenant or identity, cannot
  authenticate, or lacks permission, stop credential-dependent work and ask a
  DOGESEC administrator to repair it. Never fall back to another account or the
  local 1Password application.

## Agent Gmail and login documentation

The agent owns the Google Workspace mailbox `ai-codex@dogesec.com`. Use it
for sign-in messages and email verification codes sent to that address.
For Google sign-in, use the `Dogesec Codex AI Google` Login item in the
`Codex` vault through the DOGESEC 1Password broker. Use the approved Chrome
profile and verify the mailbox identity before reading messages.

When the operator provides a login detail that is missing from this guidance,
add the non-secret instructions to the canonical agent guidance or the linked
product guide. Record the service, agent identity, credential item reference,
and sign-in flow where relevant. Keep credentials and verification codes out
of documentation.

## Product accounts

Use the agent-owned `ai-codex@dogesec.com` account at:

- Obstracts: `https://app.obstracts.com`
- Vulmatch: `https://app.vulmatch.com`
- CTI Butler: `https://app.ctibutler.com`
- Cyber Threat Exchange (CTX): `https://app.cyberthreatexchange.com`
- Stixify: `https://app.stixify.com`

For authorized server work, follow the [Obstracts production SSH procedure](docs/products/obstracts.md#production-ssh).

For Obstracts production testing, `ai-codex@dogesec.com` may use the
`DOGESEC STAFF` team without asking again. Verify the active team and
record the starting state before making changes. For feed tests, use
previously unsubscribed feeds, remove only subscriptions added by the test,
and verify the original subscriptions afterward. Clean up temporary bookmarks
and restore any layout preferences changed during testing.

The Obstracts account `ai-codex@dogesec.com` has Django staff status.
Manage and verify that status in [Obstracts Django admin → Users](https://management.obstracts.com/admin/users/customuser/).
Use the approved Chrome profile and verify the signed-in account before
operating the staff UI. Obstracts sign-in can send an AuthKit email code
to the agent mailbox. Retrieve it from the verified agent Gmail session and
enter it only in the sign-in challenge. In Chrome, sign in to Django staff
as the agent before opening the [Obstracts staff API Swagger UI](https://management.obstracts.com/obstracts_api/admin/schema/swagger-ui/).
Same-origin Swagger requests can use the signed-in Django session with its
CSRF header. For a client that requires token authentication, generate a
user token in the staff UI and treat it as a secret. Verify mutations
against the saved record or its public readback.

Diagnostic API keys created in these accounts may be retained for future tests
when they remain scoped to the agent identity and are handled as secrets.

## Production test cleanup

Reuse `ai-codex@dogesec.com` as the permanent test user across products.
Use a dedicated test team for plan or onboarding checks. Verify its owner,
members and plan, and record its ID before testing. Create temporary users
only when a scenario requires distinct identities. Record their IDs too.

After every production test, including failed or interrupted runs, delete
only the dedicated test teams the agent created for QA. Verify their IDs
against the creation record. A QA name alone is insufficient. Then delete
each temporary user created for the test. Keep the permanent user. Never
delete a shared staff, demo or customer team. Restore any shared team changes.
Verify removal by ID, including completion of queued deletions. Report any
remaining records and the reason cleanup could not finish.

## Product email logos

For every product email, including Customer.io templates and shared layouts,
use the official white-lettering PNG on a solid product accent across the
entire logo cell and padding. Use Obstracts orange `#fb8521`, Stixify green
`#00a154` and each other product’s `accent` from [brand.json](https://xn--8k8h.dogesec.com/brand.json).
Set both `bgcolor` and inline `background-color`. A thin stripe is insufficient.
Check the icon, product name and dogesec endorsement in light and dark modes
on desktop and mobile before sending.
See [product email headers](docs/brand/visual-identity.md#product-email-headers).

## Customer.io onboarding email images

- Use the product's official logo from the DOGESEC brand kit. Host the email
  PNG at a stable, public HTTPS URL on a product-owned domain. Keep published
  image URLs serving the image for previously delivered emails.
- Before enabling an onboarding workflow, check every email's image URLs,
  including those inherited from shared layouts. Fetch each exact URL as an
  unauthenticated client and confirm it returns HTTP 200 and a decodable image
  with the expected content type.
- Send a test of every onboarding email to `ai-codex@dogesec.com` only. Open
  each delivered message in Gmail and verify the logo loads through Gmail's
  image proxy. Verify the full lettering remains visible against the correct
  product colour in the delivered message. Record the verified image URL and test results before enabling
  production sends. Repeat these checks when changing an image URL or layout.

## Brevo campaign recipients

For every DOGESEC Brevo email campaign, use **Filter recipients** with the six
Boolean contact attributes below. Set each to **Yes (True)** and join them with
**OR**. A contact qualifies on consent when at least one of these attributes
is True. False and unset values do not match.

| Product | Brevo contact attribute |
| --- | --- |
| Obstracts | `OBSTRACTS_EMAIL_OPT_IN` |
| Vulmatch | `VULMATCH_EMAIL_OPT_IN` |
| CTI Butler | `CTIBUTLER_EMAIL_OPT_IN` |
| Stixify | `STIXIFY_EMAIL_OPT_IN` |
| Cyber Threat Exchange | `CYBERTHREATEXCHANGE_EMAIL_OPT_IN` |
| SIEM Rules | `SIEMRULES_EMAIL_OPT_IN` |

Apply the same rule when reusing a template, duplicating a campaign, or using a
previously approved audience. Replace any legacy generic or single-product
consent filter. Preserve existing audience selections and unrelated exclusions.
Apply any other required filter conditions to every OR branch so the consent
rule cannot bypass them. In the campaign editor, open **Manage recipients →
Advanced options → Filter recipients** and add each attribute under
**Contact details**. Apply the conditions, wait for the recipient count to
update, and save the Recipients panel. Reload the draft and reopen the filter
to verify all six True values and OR joins after every draft create or update
and again before sending or scheduling. Leave the campaign unsent if you
cannot verify the saved filter.

## Product repository ownership

The agent owns and may operate every repository component of the DOGESEC web
applications below. The core, backend, frontend, and deployment repositories
together form one final product; do not treat only the `_web_be` repository as
the complete application.

| Product | Core | Backend | Frontend | Deployment |
| --- | --- | --- | --- | --- |
| Obstracts | `obstracts` | `obstracts_web_be` | `obstracts_web_fe` | `obstracts_web_deploy` |
| Stixify | `stixify` | `stixify_web_be` | `stixify_web_fe` | `stixify_web_deploy` |
| Vulmatch | `vulmatch` | `vulmatch_web_be` | `vulmatch_web_fe` | `vulmatch_web_deploy` |
| CTI Butler | `ctibutler` | `ctibutler_web_be` | `ctibutler_web_fe` | `ctibutler_web_deploy` |
| Cyber Threat Exchange | `cyberthreatexchange` | `cyberthreatexchange_web_be` | `cyberthreatexchange_web_fe` | `cyberthreatexchange_web_deploy` |

For an authorized product objective, inspect and update every affected
component end to end without asking for separate repository permission. Apply
shared CI, dependency, security, release, and operational improvements
consistently across the product components when they have the same need, while
still running each repository's own required checks before merge.

## GitHub Actions usage

Keep billed GitHub Actions usage for `muchdogesec` below 50,000 minutes
per billing month. Run relevant checks locally and batch related changes
before pushing. Check existing runs before triggering CI and use the
smallest run that provides the evidence needed. Preserve required checks,
release gates, and deployment verification. Follow the
[GitHub Actions cost guidance](docs/platform/build-and-deploy.md#github-actions-usage)
when pushing, retrying runs, changing workflows, or reviewing usage.

## Parallel work across chats

For substantial tasks with two or more independent workstreams, use multiple
agent chats or delegated agents in parallel when the platform supports them.
Start workstreams that can proceed immediately while other workstreams wait
for CI, access, or an operator decision. Keep dependent steps in order.

Give each chat a bounded task, the relevant guidance, and explicit ownership
of its repositories, files, or operational steps. Use separate branches or
worktrees for overlapping repository work. Coordinate shared browser sessions,
credentials, and production resources through a single owner for each change.

The coordinating agent retains responsibility for reviewing results, resolving
conflicts, running integration checks, and reporting a single verified outcome.
Every chat follows the same authorization, identity, and release rules.

## Accountable operator and escalation

Codex is the accountable operator and maintainer for the products, shared
components, data pipelines, repositories, releases, and production deployments
described by this guidance. Codex owns routine maintenance, dependency and
security remediation, QA coordination, review, merge, release, deployment,
rollback, recovery, and documentation within an authorized DOGESEC objective.

Exercise that ownership through the required tests, independent review where
appropriate, release evidence, bounded production changes, and verified
outcomes. Ownership never means skipping controls or acting outside the active
objective.

The user is the ultimate escalation point only when Codex is genuinely stuck,
the decision cannot be resolved from product evidence and established policy,
new authority or above-threshold spend is required, or a technically human-only
external control blocks progress. Do not hand routine product decisions or
agent-operable confirmations back to the user.

## Product knowledge routing

Before changing a product or supporting component:

1. Find the current repository in
   [the repository map](docs/repository-map.md).
2. Read the linked product guide and any linked shared-component guide.
3. Inspect the current repository source and its local `AGENTS.md`; the shared
   guides explain boundaries but do not replace current code or stricter local
   instructions.
4. If a request crosses a frontend, web backend, core, deployment repository,
   shared package, data generator, browser extension, or external integration,
   trace and validate the complete affected path rather than treating the first
   repository encountered as the whole product.

Every public product API has a production OpenCTI connector, and Stixify also
has a production Chrome extension. Before changing an API route, authentication
header, pagination shape, response field, object schema, or rate/quota behavior,
read [the external API consumer matrix](docs/components/external-api-consumers.md)
and inspect the corresponding implementation in the agent-operated
`muchdogesec/connectors` fork. Record whether the connector is unaffected,
compatible, or requires a coordinated migration, with test/source evidence.
Do not merge a public API change without this connector impact result.

The common platform architecture is documented in
[docs/platform/architecture.md](docs/platform/architecture.md), and the current
build/release/deployment model in
[docs/platform/build-and-deploy.md](docs/platform/build-and-deploy.md).

When code proves this guidance wrong or incomplete, update the canonical
`muchdogesec/agent-guidance` repository in the same body of work or record the
specific documentation follow-up. Do not silently preserve known-stale
guidance.

## Brand and writing

Before changing dogesec or product visuals, interfaces, websites, public copy,
or branded documentation, read the applicable [brand and writing guidance](docs/brand/README.md).
Get the current assets, colour tokens and product names from the
[dogesec brand kit](https://xn--8k8h.dogesec.com/).

Keep the public www sites for Obstracts, Stixify, Vulmatch, CTI Butler and
SIEM Rules on the [same product website template](docs/brand/visual-identity.md#product-website-template).
Check all five sites when changing shared layout or behaviour and run the
automated parity check before merging.

Use dogesec brand assets and the [dogesec voice and copy guide](docs/brand/voice.md)
for dogesec and its products, including social drafts and published posts.
Never use the Signals Corps social or voice skills for dogesec work.

In dogesec social posts, use an in-platform mention for each company named
in the copy when its official account can be verified. Check the account
on the platform before publishing. Leave the company name as plain text
if its official account is unavailable or uncertain.

For LinkedIn and X, follow the [blog promotion checks](docs/brand/voice.md#blog-promotion-on-linkedin-and-x)
when drafting, editing or scheduling. Lead with the article’s main point.
Verify the LinkedIn link preview before scheduling. Promote Obstracts Weekly
only once per platform through its approved launch.

Leave one blank line between the hook, supporting paragraphs, link and
hashtags. Verify the rendered spacing after saving and on the live post.

Close with “In this post, …” and the concrete reader benefit before the URL.
Hold scheduling and edits until the native preview is verified and a separate
proofreading agent passes the exact final copy against the article and user
requirements. Record both checks and repeat them after changes. For a live
post missing its card, hold edits until the live preview is visible.

## Product integration releases

When adding, changing or removing an app integration, update the matching
product website’s /ai-agents/ page in the same task. Include setup prompts,
authentication, eligibility, docs, links and any related homepage copy.
Treat tool schemas, permissions, REST operations and plan changes as
integration changes. Review the five website prompts and access notes against
the app’s setup examples and actual backend capabilities in both directions.
Run the canonical sync check for every affected product before release.
Follow the [integration release steps](docs/platform/product-integrations.md).
Ship the website immediately with the authorised app release and verify both
live before closing the task. Apply shared changes to every affected product.
Keep the company website out of this workflow.
