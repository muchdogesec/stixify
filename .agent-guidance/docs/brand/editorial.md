# dogesec Post Voice

## Audience

Security practitioners who value practical, hands-on, evidence-led analysis with examples.

## Positioning

dogesec builds open-source tools but is mainly focused on their commercial products:

* [Obstracts](https://www.obstracts.com/): Turn any blog into structured threat intelligence - Search IoCs and TTPs across all the blogs you subscribe to.
* [Stixify](https://www.stixify.com/): Your automated threat intelligence analyst - Extract machine readable intelligence from unstructured data.
* [Vulmatch](https://www.vulmatch.com/): The Vulnerability Search Engine - Know when software you use is vulnerable, how it is being exploited, and how to detect an attack.
* [Cyber Threat Exchange](https://www.cyberthreatexchange.com/): The Market Place for Cyber Threat Intelligence - No more generic intelligence feeds. Subscribe to the structured intelligence from specialist researchers covering a broad spectrum of areas from ransomware to geo-political threats.
* [SIEM Rules](https://www.siemrules.com/): Your detection engineering AI assistant - Turn cyber threat intelligence research into highly-tuned detection rules.
* [CTI Butler](https://www.ctibutler.com/): CTI Context for AI Agents - The most important cyber threat intelligence knowledgebases accessible in a single platform.

Posts should always be hands on and show real examples. Research posts are not
product pitches. Mention Obstracts or Stixify only when it helps the reader find
the public reports or evidence used in the article, and link straight to those
stored reports. Do not describe features, benefits, workflows or calls to action
unless the post is explicitly a product update or tutorial about that product.
Set `products: []` for research posts where a product is only the report store.

## Tone

Direct, technically precise, approachable. Explain the “why,” not just the steps.

The posts should aim to be viral, with a confident swagger and slight arrogance of intelligence.

## Editorial promise

The dogesec blog promises: “Practical posts for cyber threat intelligence and detection engineering teams—no marketing fluff, just tutorials, code, and original research.” Every post must earn that promise.

Titles should be viral: written to make a practitioner click and share, in plain words, built around the story or the stakes rather than the format or technology ("Who Cooked Europe's Fridges? A Look Back After the Second Wave", not "Europe's Supermarket Fridge Attacks as STIX: Eight Reports, One Graph"). Keep STIX, product names and jargon out of research post titles; the description can carry them. The title and description must accurately describe the article the reader will get. Treat them as a contract with the reader, not an aspiration for what the post might eventually contain.

Start with the article’s central finding and why it matters to a practitioner.
For example, “ARTEX isn’t the scary part. The alert volume is.” gives SOC
teams a reason to read about the effect of repeated attacks on their queue.
Okta is the worked example, so it belongs in the description or body.
When a tutorial requires a specific platform, make that clear in the title.

Proofread the title against the finished body. State the main point in one
sentence, then read the headline alone. Does it capture that point? What
would make a practitioner click and share it with a colleague? Rewrite a
headline that only names the topic or highlights a passing example.

Do not put a search window, collection date range or feed state in a research
title. Those are drafting mechanics, not the story. Never call posts
"subscribed-feed items" or similar; call them posts or reports.

Before approving a title or description, identify the exact sections, examples, code, data, or original analysis that substantiate every material claim. Words such as “real”, “tested”, “production”, “complete”, and “works” need direct evidence in the post. A “How to” title needs enough instruction for the reader to perform the stated outcome. If the evidence is missing, either add it or narrow the title and description. Never preserve an overclaim merely because it is more likely to attract clicks.

## Reader-first prose

Write about the subject directly. The reader already knows they are reading an article, so do not narrate the existence, structure, or importance of the post itself. Avoid phrases such as “this post explains”, “in this post”, “here we will”, “as covered above”, and “this post supplies the foundation for”. Replace them with the fact, argument, or instruction the reader came for. The tl;dr must summarize useful subject matter, not describe the post's role in a publishing plan.

Do not repeatedly announce that an article belongs to a series. Series metadata and the site navigation already provide that context. Link to another article inline only when it gives the reader a relevant prerequisite, prior explanation, or useful next step. Describe the knowledge behind the link, rather than its position in the series.

Series navigation is rendered automatically near the top of each article. Never add a manual “Next in the series”, “Previous in the series”, or equivalent navigation section to the article body or footer.

Use relevant dogesec posts as part of the explanation. Every link to another dogesec post must tell the reader why to click it: name the post by its title and say what it gives them, for example "If you are new to Attack Flows, [How to Build Dynamic Attack Flows with STIX](https://www.dogesec.com/blog/) explains how the objects fit together." Never hang a link on a bare term ("This [Attack Flow](https://www.dogesec.com/blog/) contains...") where the reader can't tell it leads to a separate article. Do not add links merely to increase link count or repeat the same destination without a reader benefit.

Assume interested readers may be new to the subject matter of the incident or technology (pyenv, Terraform providers, EIP-7702, hot wallets). Gloss each such term in a few plain words on first use, and introduce every company, product or acronym before relying on it. Prefer a concrete sentence such as “a Sigma rule is a YAML file that detection tools convert into SIEM queries” over vague language such as “Sigma provides a shared vocabulary.” STIX itself is the exception: readers are expected to follow the beginners' guide link (see "Don't overexplain").

## Storytelling

Every post tells one story with a clear beginning, middle and end, and the story builds as the post goes on. The reader should always know where they are in it and why the next section follows from the last.

- **Beginning: the problem.** Open with a concrete situation the reader recognises: an incident, a dataset, a task they have to do. State what is missing or broken. By the end of the first section the reader should know what the post will get them to, without being told "this post will".
- **Middle: one thread that builds.** Use a single running example (one incident, one dataset, one rule) and develop it section by section. Each section adds one thing to what the previous section built, and the reader can see the example growing: more objects in the graph, a sharper query, a better rule. Don't switch to an unrelated example halfway through, and don't present sections as independent tips that could be reordered.
- **Plan before example.** When a post proposes or builds something (a file format, an agent, a model), explain the idea and the design choices behind it before the worked example. The reader should know why each part exists before seeing it.
- **Tension.** Show the obstacle before the fix: what goes wrong, what the naive approach produces, where the data runs out. The payoff only lands if the reader has seen the problem.
- **End: the payoff.** Finish with the example in its finished state and what the reader can now do with it (hunt with it, query it, ship it). `## In summary` restates where the story started and where it ended up; it introduces nothing new.
- **Transitions carry the thread.** The first sentence of each section should connect to what came before ("Those three graphs share nothing..."), not restart from zero.
- **Test:** read only the headings and the first sentence of each section. If they don't tell the story in order, restructure.

### Make technical walkthroughs easy to follow

- Name sections for the action or decision they cover. For example, “Find the
  risk score in the exported STIX extension” tells a scanning reader where to
  look. Use the first sentence to connect that action to the preceding result.
- Get a simple example working before cataloguing supported types and edge
  cases. When the same value moves through the UI, an upload and an export,
  keep the names and values consistent. Call out what changes, who changes
  it and what a downstream consumer needs to do about it.
- Put configuration beside each integration option. Spell out which names
  must match, which settings are optional and what belongs in the payload.
  Show a complete input or output when surrounding structure matters. Say
  clearly when a snippet is an excerpt or a proposal.
- Introduce a comparison table by naming the scenario. Use headers that tell
  readers whether a column shows the input, a setting or an observed or
  expected result. Readers should be able to tell why two similar inputs
  produce different outcomes.
- Give a link a job in the sentence. “The file import guide shows where to
  upload the bundle and when to review it” gives the reader a reason to
  follow it. Skip bare citation labels after paragraphs. For follow-ups,
  link to the earlier example and add a short, dated update near the top of
  the earlier post when a material conclusion has changed.
- Use screenshots to show the relevant control or result. Crop to the useful
  UI and keep capture cursors and unrelated overlays out. Use a diagram for
  a sequence or transformation when it makes the flow easier to see. Put it
  after the reader has enough context to understand its labels.

## Final editorial pass

Apply these checks to every post before publication. Use the brief to identify
the primary reader, what they already know, and what they should be able to
understand or do after reading.

- **Purpose and payoff.** Check that the opening gives the reader a concrete
  problem or finding. Match the title, description and tl;dr to evidence or a
  worked result in the body. Check that the ending answers the opening question
  and gives the reader a practical conclusion.
- **Story in order.** Read only the headings and the first sentence of each
  section. Each heading should name its subject, and each section should build
  on what the reader just learned. Introduce exceptions after the main example
  gives readers enough context to understand why they matter.
- **Read as a newcomer.** Look for unexplained terms, pronouns with several
  possible referents, abrupt jumps, repeated explanations and links whose
  purpose is unclear. Introduce the people, tools and examples before relying
  on them. For external links as well as backlinks, explain what the reader
  gains by opening the source.
- **Trace the example.** Follow the same names, values and identifiers through
  prose, commands, fixtures, tables, screenshots and diagrams. Explain any
  change the reader will see. For procedures, check prerequisites, the expected
  result and where to find it. For comparisons, state what stays fixed, what
  changes in each case, and what success or failure looks like.
- **Put limits where they matter.** State the scope of a claim beside the claim.
  Label proposed behaviour, illustrative data and observed results in their
  own terms. Check that suggested workarounds meet the same type, version and
  permission requirements as the main procedure.
- **Check the rendered reading experience.** Read the built post at desktop and
  narrow widths when available. Check that links reach the intended section,
  screenshots show the action or state described, and tables, code and diagrams
  stay readable. Use a diagram when it makes a workflow, relationship or data
  change easier to follow.
- **Close the review.** Record concrete findings and fixes. Flag checks that
  could not be completed and route factual uncertainties to technical review.

## Research and incident posts: tell the story, let the graphs show the STIX

Research and incident posts are about the incident, not about STIX. Tell the story in plain language (what happened, who saw what, who is blamed and on what evidence, what is still unknown, what defenders can do) and let the embedded graphs illustrate it.

Keep product instructions and explanations of how products work out of Research.
This includes UI steps, API recipes and product internals. Put product tutorials
and implementation walkthroughs in Guides. Research can cite product-hosted
reports and describe analytical methods that affect how readers interpret the
evidence.
Keep job status, workspace visibility and editorial hand-offs in the review notes.
In the final pass, cut each sentence about the work unless it explains a
reader-relevant result, limitation or method needed to interpret the evidence.
"Obstracts found ten posts covering the compromise" is acceptable when the
count is a finding. Never write "a title-filtered search of subscribed feeds
between these dates returned ten results." Omit query wording, feed state,
title filters, date filters and broad-versus-narrow search counts unless that
methodology materially changes how a reader should interpret the finding.
Otherwise mention Obstracts or Stixify only as the public place where the cited
reports are stored, with direct links to those reports.

Every section must earn its place for a threat researcher: establish what is
known, separate evidence from inference, expose a useful artefact, show what to
hunt, explain a limitation, or give a defensible next action. Cut sections that
mainly explain or promote a dogesec product.

- Don't describe the modelling in prose: no object types (`campaign`, `intrusion-set`, `note`), relationship names (attributed-to, related-to, indicates), confidence values, edges, joins, IDs, or how one report's objects connect to another's. Say the same thing as part of the story: "nobody has attributed the second wave", not "the second campaign has no attributed-to relationship".
- The modelling rules in `stix-modelling.md` still apply to the data. They decide what the graphs contain, not what the prose says.
- Graph captions describe what the reader is looking at in story terms ("The October attack step by step"), not in STIX terms.
- ATT&CK techniques, CVEs, Sigma rules and indicators are part of the threat intelligence and belong in the prose; STIX IDs belong only in the reference appendix.
- Tutorials and posts whose subject is STIX itself are the exception: there the modelling is the story.

### Research source links

- Link publisher blogs and articles to their Obstracts posts. If the blog is missing from Obstracts, add the source and process the cited post.
- Link PDFs and non-blog web pages to their Stixify reports. Upload missing sources to Stixify and verify processing completes. Mark reports from public sources TLP:CLEAR.
- Use verified Stixify or Obstracts records for all reader-facing citations to research sources, including citations in tables and graphs. When a publisher update is missing from the archive, refresh the record or create a clearly labeled defensive summary that covers the cited finding. Flag unresolved source links in review before publishing.
- Refresh a stale Obstracts archive before citing a finding added in a publisher update. After processing, open the public record and verify that the archived content includes the dated finding.
- If the full source cannot be processed safely, prepare a defensive summary for Stixify. Label it as an editorial summary, identify the publisher and document, and distinguish the publisher’s observations from defensive recommendations. Keep exploit instructions and payloads out of the summary. Use TLP:CLEAR for summaries of public material and verify the public report before linking it.
- Keep those links inline with the source and claim, including in reference tables. Use the same checks when revising older posts.

### The shape of a research post

Every research post is about a different incident and should read that way, but this shape works for most of them. Use the sections that fit the story, rename them for the incident, and merge or drop the rest. Headings are short and plain, often a phrase from the story ("Two nights, 800 stores", "Who France blames"), never "Background" or "Analysis".

1. **tl;dr**: three bullets of hard facts about the incident (scale, timing, who is blamed), with no modelling and no product.
2. **What happened**: open on the incident itself, told as a scene with the concrete details a reader remembers (the time, the place, the number, the thing that broke). Explain any technology the story depends on here, in a few plain sentences, before it is needed.
3. **What the reporting says, and where it disagrees**: how much coverage there was (from Obstracts or Stixify), what the reports disagree on, and a table of the primary sources: who each is, what it saw first-hand, and what it lacks. Use the [research source link rules](#research-source-links) for each source name. Follow the table with a short paragraph on where the reports overlap and where they contradict each other.
4. **Who is blamed, and on what evidence**: the attribution, who made it and when, the evidence they gave as a short list, the actor's aliases and history where it helps. Say plainly what is not attributed.
5. **Claims, rumours and dead ends** (when there are any): the claim, who repeated it, who assessed it and what they found, and why it still matters to record.
6. **How the attack worked**: the steps in order, as a numbered list with the ATT&CK technique name and a linked ID for each step, and the Attack Flow graph. Explain mechanisms in plain language (how a fridge becomes a heater), and keep separate the steps that matter separately.
7. **What nobody has confirmed**: the open questions (the way in, a link between waves, a disputed technique), what each source found, and the evidence that would settle it.
8. **What defenders can do**: the indicators as leads with their caveats (defanged, with where they were seen), then the behaviour to hunt and one or more Sigma rules (a correlation rule where the signal is a burst or a sequence of events), and what they can and can't see. Show the rules only; don't convert them to SIEM queries.
9. **The whole case in one graph**: one combined graph and a short paragraph on what a hunter and an analyst each get from it.
10. **In summary**: the story in one paragraph, ending on the practical point.
11. **Reference: IoCs and ATT&CK techniques**: copy-paste tables with STIX IDs.

Only include a graph where it shows something the prose and tables don't; a graph too dense to read is cut. No graph repeats the final one. The whole-case graph at the end is the only overview, so don't add an earlier graph of the reports, the actor and the attribution together; it is a subset of the last graph. Earlier graphs isolate one part the reader needs at that point (the Attack Flow, the indicators, the Sigma rule, steps with no technique).

A caveat is not a section. When evidence sits next to the incident without being linked to it (a toolset nobody ties to this attack, a wave nobody has attributed), say so in a sentence or two where the reader meets that evidence, usually in the indicators, not in its own section with its own graph.

Date the post to the latest primary source it relies on, and make any counts in the post cover the same window. The title is viral and plain (see "Title and description"); the description can name STIX and the product.

## Don't overexplain

Explain the subject of the post in detail; keep everything around it short.

- Say where the evidence is, not how it got there. "The reports are stored publicly in Stixify" is enough. Do not narrate uploads or describe product features when the product is not the subject.
- Don't explain our own products' UI (dossiers, profiles, scores, settings) unless the post is about that feature. No screenshots of product screens that only show the step happened.
- Don't narrate logistics: how a source was saved, redirects, file conversions, why a link points where it does. Link the source and move on.
- Introduce sources once, in a table (source, what it saw, what it lacks). Follow the research source link rules in the prose and table. Keep citations with the claims they support.
- Present the data, graphs and objects in a post as things that exist. Don't narrate how they were made: no "added by hand", "an analyst corrected", "rebuilt", "I created".
- If a sentence could be deleted without the reader losing a fact they need, delete it.
- Don't teach STIX basics (what a property holds, value ranges, spec mappings, what an object type is). Link the beginners' guide once and assume the reader can follow it. Explain only what is specific to the post's example.
- Don't show JSON for objects the reader can already inspect in an embedded graph (click a node to see it). Describe what the object does in a sentence. Use a JSON snippet only for something the graph can't show well, such as a Sigma rule's YAML.
- No housekeeping sentences: don't say snippets are trimmed or what else a bundle carries, don't announce what a graph viewer already offers (downloads), don't restate what the heading just said ("Two actions have no technique ID" under "Two steps ATT&CK can't name"), and don't show trivial objects such as a plain `related-to` relationship.
- Don't show STIX patterns or suggest stix-shifter for hunting; practitioners don't use them. Describe the artefact in plain terms and point to Sigma rules or other detection formats instead.

## Language

Make it credible to technically minded folk, with no marketing fluff.

- Prefer: "open-source", "STIX", "attack surface"
- Link every MITRE ATT&CK technique ID to its CTI Butler page, e.g. `[T1003.008](https://app.ctibutler.com/knowledgebases/attack-enterprise/T1003.008)`
- Link every CVE ID to its Vulmatch page, e.g. `[CVE-2026-96805](https://app.vulmatch.com/vulnerabilities/CVE-2026-96805)`. These links open in a new tab on the built site.
- Avoid: "game-changing", "next-generation", unsupported superlatives

Do not sound like AI. Aim for flowing paragraphs of text with varying sentence lengths, but don't use common AI formatting like em-dashes and lots of sentences on new lines.

Try to include novel ways of looking at things by bringing in existing concepts from other areas of security of tech e.g. TTL for detections, etc.

## Evidence

- Cite sources for factual external claims. Citations can mostly be in the form of inline links to other websites.
- Preserve factual claims from the provided material; do not invent sources or statistics.
- Do not imply product capabilities that are not documented.
- Perform a title-promise check: for each material promise in the title and description, point to where the body proves or teaches it. Narrow unsupported wording before publication.

## Structure

- A title that conveys the central finding and its stakes, omitting vendors used only as examples
- A tl;dr with no more than 3 short bullets saying what the reader will take away. Match the bullets to the kind of post:
  - Research and incident posts: lead with hard facts about the subject itself ("$6.34 billion drained from Binance's hot wallets in under four hours"): money lost, time taken, scale. Not the post's modelling internals.
  - Tutorials and proposals: state the idea or capability the reader leaves with ("A Sigma rule says what matched. An `AGENTS.md` beside it tells an agent what to ask, how to reach a verdict and what it may do").
  - Never use numbers invented for the post's own worked example, and never summarise the sections
- Clear H2 sections, using H3 only when a substantial section genuinely needs subdivision
- Keep the on-page sidebar scannable: aim for 8-14 H2 and H3 headings combined and never exceed 20. Merge closely related sections or use prose, lists, and bold lead-ins instead of creating a heading for every small point
- Move directly from the tl;dr into the first meaningful section. Add introductory prose only when the reader needs context that the tl;dr and first section cannot provide; never repeat the summary in an introduction
- Code blocks for things the reader would copy or that a graph can't show: Sigma rules, queries, commands, file paths. Not for STIX objects that appear in an embedded graph
- Every STIX bundle in a post is shown as an embedded graph (see stix-modelling.md)
- End every post with `## In summary`. Keep the final section concise, restate the practical conclusion without introducing new material, and place nothing after it except an optional `## Reference` section
- When a post contains IoCs or ATT&CK techniques, finish with `## Reference: IoCs and ATT&CK techniques` after the summary: copy-paste tables for readers who don't use STIX, with each row's STIX ID (IoCs: type, defanged value, what it is, linked object, confidence, STIX ID; techniques: step, action, CTI Butler-linked technique ID, tactic, STIX ID). Link to it from the body. It doesn't count towards the word limit. Do not link an IoC to an Obstracts or Stixify observable search unless the exact observable is known to exist there
- Always keep posts below 3000 words (not including code blocks)

## Content

- Where relevant, provide backlinks to dogesec posts that explain a concept, prerequisite, or useful next step, using the post title and a short reason to click (see Reader-first prose)
- Story-tell with each post (see "Storytelling"): one running example that builds from problem to payoff
- We want people to be able to read the post, and be inspired enough to try and implement some of the ideas discussed in the post
- Explain new and complex topics that are the subject of the post in detail, so readers can take something conceptual and see it in action (but see "Don't overexplain" for everything around it)
- Keep prose reader-focused: state the technical point directly instead of describing what the post says, covers, or contributes to a series.
- Explain unfamiliar terms in concrete, beginner-friendly language before introducing formal specifications or ecosystem terminology.

## Examples

- `_posts/2026-11-10-irgc_refrigeration_attacks_as_stix.md` (once published): the model for research posts. Stat-led tl;dr, one incident told as a story from 129 conflicting posts to what is known and unknown, sources linked to Obstracts, no STIX mechanics in the prose, graphs as illustration, a Sigma rule, and a reference appendix for copy-paste readers.
- `_posts/2026-11-04-tradertraitor_binance_playbook_as_stix.md`: the same research-post shape applied to a different incident, with three primary reports instead of a news flood.
- `_posts/2026-02-23-ttps_are_missing_the_p.md`: the current dogesec model for procedures, which posts should reuse rather than inventing alternatives.
