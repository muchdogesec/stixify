# Product integration releases

Treat each product app and its public website as one release. For each affected
product, prepare both changes together. Review the app’s integration cards,
dialogs, plan restrictions, connector URLs and production configuration.
Check for changes outside the integrations directory, including new routes,
OAuth, team keys and API documentation.

1. Fetch the latest main branches of the frontend, backend and website. Use a clean
   website branch. From agent-guidance run the following for each product,
   replacing obstracts with the product slug. The default layout has sibling
   repositories. Set APP_ROOT and SITE_ROOT to their parent directories when
   using separate worktrees.

   ```sh
   export PRODUCT=obstracts
   python3 scripts/integrations/sync.py  # inspect drift first
   python3 scripts/integrations/sync.py --write
   python3 scripts/integrations/sync.py
   ```

   Omit PRODUCT to check all six. The script reads the frontend and backend origin/main.
   For pre-release testing set APP_REF to the candidate frontend commit SHA
   or BACKEND_REF to the candidate backend commit SHA with PRODUCT set.
   Unset both overrides and recheck merged main before release.

   Review scripts/integrations/examples/<product>.json against the app setup
   examples, backend handlers and actual access rules. Keep five distinct
   tasks with plain prompts, icons and accurate notes on permissions, plans
   and write effects. Map each MCP prompt to its required tools. SIEM Rules
   uses REST only until MCP ships. Check its endpoints manually. Reconcile
   tool inventory changes in check_tools.py after reviewing the implementation.
   Offline CI validates the catalogue. Full sync requires fetched app clones
   and checks tool names and source fingerprints, not prompt semantics.
   Change the shared template and browser test centrally and regenerate all
   six sites. Never edit generated files independently.
2. Inspect the diff. The source fingerprint flags changes for review. New
   formats, copy and authentication may require template or generator edits.
   Never accept a fingerprint alone without comparing the rendered page to
   the app. Keep key creation in the product app. Show MISP as a connector
   card only where supported, linking to the app’s integrations MISP section.
   Update navigation, homepage copy and website configuration as needed.
3. Build locally. Test mobile and desktop layouts, prompts, deep links and
   shared template parity. Run node .github/check-prompts.cjs in the site
   with Chrome and playwright-core as in CI. Open the matching website PR with the app PR.
4. As soon as the authorised app release ships, merge and deploy the matching
   website changes. Check production navigation, page content, copy controls
   and destination URLs. Record both releases and verification. Report a
   blocked release immediately and track it until resolved. Do not defer
   to a monthly review or deploy previews to production.

## Claude setup and website prompts

Edit examples only in scripts/integrations/examples/<product>.json. The first
task supplies “Try asking”. All five supply the website picker and the examples
in the MCP setup guide fetched by Claude. Preserve the frontend as the source
of the connection instruction. SIEM Rules has only the REST picker.

Before regenerating the website, run these commands from agent-guidance with
PRODUCT set and a clean backend worktree. Review the generated Markdown and
commit it in the backend before checking its candidate ref.

```sh
python3 scripts/integrations/prompt_sync.py --write-guides
# Review and commit the backend guide, then use that checkout's HEAD.
BACKEND_REF=HEAD python3 scripts/integrations/sync.py --write
BACKEND_REF=HEAD python3 scripts/integrations/sync.py
```

Review the catalogue, backend and www PRs together. Release the backend guide
and website together on approval. Run python3 scripts/integrations/prompt_sync.py
after deployment to compare both public surfaces with the catalogue. The daily
published prompt workflow repeats this check. Investigate failures before
changing the catalogue. Never run example actions during client setup.
