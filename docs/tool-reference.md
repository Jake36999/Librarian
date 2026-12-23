# Tool Reference

Generated from the tool registry. Edit the code, not this page.

Every action in the Librarian, from this page or an agent, is one of these tools. A tool is granted at a *tier*; a caller below that tier is refused by name.

## Consult

_reads: what a Reader (an agent working elsewhere) may call_

| Tool | Effect | What it is for | Use it when |
| --- | --- | --- | --- |
| `activity` | read | What was read and written across every session, since a cutoff | a weekly review, or catching up on cross-session work |
| `advance` | write | Move the thread to its next phase, or back to an earlier one | the envelope says the phase is complete, or a phase needs redoing |
| `agenda` | read | Every open, dated task across the vault - or one pursuit's - bucketed by when it falls | picking up where things left off, or a weekly review |
| `ask_user` | write | Ask the person something only they can answer | a phase needs a decision, a fixed constraint, or a disqualifier you do not know |
| `audit_projection` | read | The bounded view of this audited session the Manager plans from | deciding the next step in an audited session |
| `batch_status` | read | The approved batch: how many sources wait for the next run, and what the current or last run did to each, stage by stage | checking on processing, or before telling the person what is ready |
| `canvas_compile` | read | Compile a workflow drawn on an Obsidian canvas into its YAML, and validate it | a person drew a workflow (a `role: workflow` node and `role: step` nodes) and wants it checked or saved |
| `capabilities` | read | Every tool this caller may use, as short cards | you are deciding what to do next |
| `capability_candidates` | read | The curated outside servers a library can add, and which are already installed | an add_capability session's candidate phase |
| `check_notes` | read | Check every note against the vault's content model | after writing or editing notes |
| `check_quote` | read | Verify whether a quote exists inside an accepted source or conversion without needing a model read route | when checking a citation or performing a read-only cross-library verification |
| `claim_run_preflight` | read | Whether a challenged claim can be run now: Docker answering, or why not | before offering a person Run it on a challenge |
| `close_session` | write | Close the thread with its summary and what the library failed to answer | check out: briefs closed, work recorded |
| `commission_question` | read | Gather the commissioned run's ready sources into one question for the tier-0 overseer | the commissioned batch has finished and the overseer is ready to accept or defer sources |
| `community_disagreements` | read | List high-link community candidates worth a person's inspection. | a community map contains bridges or ambiguous central notes |
| `community_reports` | read | Read the last advisory community map. | you need a whole-library view after community_rebuild |
| `desk_show` | read | A pursuit's working set: pinned notes, then automatically-ranked recent ones, decaying with time | picking this pursuit back up, or before deciding what to read next |
| `desk_touch` | write | Record that a note was just used on this pursuit's desk - opened in the pane, or attached in a message - so it joins the automatically-recent ones | the person just opened or attached a note while working on this pursuit |
| `doctor` | read | What this install can and cannot do right now | before relying on an optional capability |
| `document_duplicates` | read | Documents that are the same file, the same bytes, the same text in another format, or about the same outside thing - each group with the layer that matched and why | after adopting a folder, or when the same page seems to exist twice |
| `duplicate_report` | read | Pairs of sources that may do the same job in different words, with the evidence for each | after a large intake, or when searches keep answering with near-identical sources |
| `engagement_list` | read | List persistent source-bound workbench engagements and audit states. | reviewing proposed, running, paused or closed execution work |
| `engagement_plan` | read | Plan a source-bound execution engagement at a pinned revision. | a catalogued repository may need inspection or execution |
| `evaluate` | read | Score retrieval on this vault's own questions and scenarios | after changing heuristics, adding many sources, or before a sweep |
| `extract_plan` | read | Plan bounded, revision-pinned repository capability extraction. | you need files and dependencies for a repository capability without executing code |
| `filters` | read | The axes a search can filter on and their permitted values | before passing `constraints` to search |
| `folder_overview` | read | The library's connected folders: each surveyed folder's card, its suggested and accepted purpose, and whether its documents can be queued as Sources | before surveying, deciding or queueing a folder |
| `folder_overview_page` | read | Read a bounded page of folder review cards | reviewing a large folder backlog |
| `get_note` | read | One note by name: its fields, sections and what links to it | a search result is worth reading in full |
| `index_status` | read | How big the index is and whether it is current | before trusting a search about coverage |
| `ingestion_ledger` | read | One surveyed folder's ingestion, reconciled: folders surveyed and accepted, documents queued, and sources staged, read and accepted, with what is unaccounted for and what waits next | checking an ingestion's progress without piecing it together call by call |
| `lens_drop` | write | Stop using an adopted lens in this thread | a lens no longer fits the work, or the person asks |
| `lens_list` | read | Accepted lenses: reasoning stances drawn from sources | you want a way of looking at a problem that a source teaches |
| `lens_packs` | read | Lens packs - a plugin's or domain pack's hand-written lenses - and whether each is accepted, changed since, or invalid | setting a vault up for a discipline, or after a plugin added a pack |
| `lens_show` | read | One accepted lens in full, with the passage it was drawn from | adopting a lens |
| `lens_suggest` | read | Accepted lenses worth taking up for this material and task, each with why | before assessing a source, designing, debugging or learning something, when a way of looking at it that a source teaches could help; then ask_user whether to adopt one |
| `library_profile` | read | The domain profile this library was created with, and where each thing it suggests stands here: lens packs, outside servers, workflows | setting a library up, or asked what it was set up for |
| `list_claim_runs` | read | Challenged claims that carry a failing input, and what running them showed | a review challenged a claim about code, or before relying on such a claim |
| `list_commissions` | read | List this library's commission status and scope without revealing capability tokens | checking whether an overseen run is active or handed over |
| `list_files` | read | List what is in a vault folder or an attached content root (by full folder path): sub-folders and files, with sizes | you need to know what files exist in Inbox/, another vault folder, or an attached external root directory |
| `list_sessions` | read | Open, parked and closed research threads | picking a thread back up |
| `list_workflows` | read | The workflows and pipelines this vault can run: the standard set and its own | choosing automated work to run |
| `log_use` | write | Record that a source was used, and for what | you opened or relied on a source |
| `macro_plan` | read | Show the audited steps and checkpoints of a macro. Macros: evidence_to_claim_check, inspect_map_source, intake_to_stage, review_staged_candidate, search_and_judge, source_pages_to_claim_check. | you want a compact repeatable research path before running it |
| `macro_status` | read | Where an approved macro run stands, by its checkpoint: completed, paused, or waiting on a person because a step's outcome is unknown. | before answering for a macro step whose outcome is unknown, including after a reconnect |
| `model_catalog_status` | read | Standard model catalogues this install ships, and how much of each this vault already holds | picking a chat model with none profiled yet, or after a new provider's catalogue is added |
| `open_session` | write | Start a thread: apply (lightweight 3-phase check_in->find->check_out for using existing library sources, writing notes in Notes/ with write_note/edit_note, adding tasks with task_add, or Reader work), explore/add_project/suggest (multi-source research with briefs and offerings), start_pursuit (project/course setup), or learn (Coach-stance studying with the person) | you need to write notes/tasks in the vault, apply existing sources to a task, or do multi-search research toward a purpose |
| `park_session` | write | Pause this thread so it can be resumed later | stopping for now |
| `process_manifest` | read | A workflow or pipeline's manifest: its components, every action it can take with each action's tier, effect and the state it can change, and a roll-up; with a parent's mandate, whether the process is suitable for it | before composing a process into a parent, or approving what a run may do |
| `project_map` | read | The project's components and relations from its last scan | working in a project: which module does what, and what depends on what |
| `provenance_check` | read | Check the numbers a note states about a repository (files, test files, modules, endpoints...) against the source's own survey evidence | before trusting a note's figures, or after a re-survey |
| `queue_list` | read | What waits in the intake queue, and captures that failed, with who asked and why | before intake_run, or to find a failed capture to retry |
| `queue_source` | write | Log a reference for intake later, with why it matters (the same as ingest with defer=true, for a reader) | you came across something worth cataloguing but are busy with other work |
| `ranking_compare` | read | Compare Current and Candidate rankings side by side for one query. | a person wants to inspect the practical difference before selecting a policy |
| `ranking_status` | read | Show local retrieval-ranking evidence, candidates and active policy. | checking whether personal search feedback supports an experiment |
| `read_evidence` | read | Read one evidence record's captured text | you need the source's own words, to quote or check them |
| `read_file` | read | Read a file in the vault that is not a note - a document in Inbox/, a PDF, a slide deck - without ingesting it | you need to know what a file says (e.g. to find the modules a lab sheet names) before deciding whether to ingest it |
| `read_project` | read | Read the project's own files, read-only | mapping a project for a suggestion (1A) |
| `read_result` | read | Read one bounded chunk of an oversized result by its handle or durable reference | a tool returned an oversized_result and its preview was not enough, or a helper or an earlier conversation cited a reference |
| `read_source_file` | read | Read one file of a catalogued repository, at the version the library read it | a search result's 'Inside:' names a file you need to see, or a note's claim needs checking against the code |
| `read_source_section` | read | Read a located, bounded set of original-page sections from a cached full conversion | after catalogue and graph lookup |
| `read_url` | read | Read a web page's text without keeping it, to judge a search result before ingesting it | a web_search result looks promising but its snippet is not enough to decide |
| `record_application` | vault_write | Record what was applied, where, what it replaced, and what the library should learn | checking out of an apply session |
| `record_assumptions` | write | Say what you are assuming before you commit, and how each assumption was settled | the envelope asks for it: before an answer, a proposal or a plan |
| `repair_remedies` | read | List the catalogued remedies, their trigger classes, bounds and compensations | checking whether an open ticket has an accepted mapped remedy |
| `request_budget` | write | Ask the person for more calls for this phase, with a one-click answer | the phase's budget is spent with its work unfinished |
| `request_envelope` | read | Ask the person once for every write a process will make, so its run is not stopped by a permission prompt at each step | before running a workflow or pipeline (or a known set of tools) in Ask mode |
| `resume_session` | write | Reopen a parked or closed thread with its plan, briefs and decisions | coming back to earlier work, or discussing what a thread produced |
| `rules` | read | The rules this system enforces, with their codes | a refusal named a rule you want to understand |
| `run_list` | read | The workflow and pipeline runs in this vault, newest first, with status | you need a run's id to check on it (run_status) or resume it (run_resume) |
| `run_pipeline` | write | Run a pipeline: workflows in sequence, routed by declared conditions or by a model choosing among fixed options | a multi-stage job should run, possibly in the background |
| `run_resume` | write | Continue a paused run, optionally with a person's route choices | a run paused at a routing step |
| `run_sprint` | write | Run an accepted sprint through the process runner | a planned multi-stage objective should run |
| `run_status` | read | Where a workflow or pipeline run is: finished, paused, failed or running | checking on a run |
| `run_workflow` | write | Run a workflow: a standard set of actions, with no model | a known sequence of actions should happen |
| `sandbox_read` | read | Read a text file a sandbox run left on its landing pad | after sandbox_run, to see what it wrote |
| `scout_rank` | read | Candidates in order, with every signal that placed them | choosing what to ingest next |
| `search` | read | Find sources, concepts, applications or passages, with the reason each came back and a coverage verdict | you need to know what the library holds on something |
| `search_feedback` | write | Record what happened to a search result: opened, taken, dismissed or irrelevant | a result was opened, used, or judged not to fit |
| `search_work` | read | Search what waits in staging, the research threads, or what was used and written in them | you remember seeing something but not where: a staged source, a session that asked about it, a note it wrote |
| `session_status` | read | Where this thread is: phase, plan, briefs, candidates, questions | you have lost track of the walk |
| `set_effort` | read | Choose how much effort this request needs, up to the person's setting | at the start of a request: 1-3 for one link, file or quick answer; the most for a survey across many sources |
| `show_workflow` | read | One workflow or pipeline: its YAML and its validation | before running it |
| `source_verification_plan` | read | Prepare two tier-2 tasks or one tier-1 task to compare a located conversion section with original PDF pages | after a paper graph section supplies its original SHA, page range and corpus revision |
| `staging_list` | read | What waits in staging: counts, and a page of items | reviewing the airlock |
| `staging_preview` | read | What accepting a staged item would write, with the person's own edits | a person edited a staged item's Bottom Line, what it solves or fields |
| `staging_show` | read | One staged item in full, with its evidence and any review | deciding an item |
| `tickets` | read | Open tickets: failures and misalignments, each with its class, owner, review date and history; past its review date a ticket shows under its next owner | before repairing, or to see what is owed and by whom |
| `topics_list` | read | The accepted topics with their source counts, how many sources are Unfiled, and the topics proposed for a person to accept | before filing, or to see whether the library needs topics |
| `understanding_due` | read | Concepts with a review task that is due today or overdue | starting a learn session's spaced review, if the Spaced Repetition plugin is not installed |
| `update_plan` | write | Record the thread's framing and progress: project, question, map, ingested, nothing_found, no_application, notes | a phase asks you to record something |
| `v1_import_plan` | read | Preview a one-way V1 migration without writing either library. | you are deciding whether to bring catalogued Resource Library records into this library |
| `v1_import_status` | read | Show the source fingerprint, staged records and recent V1 migration history. | resuming or auditing a guided V1 import |
| `validate_workflow` | read | Check a workflow or pipeline definition without saving it | drafting a new definition |
| `vault_status` | read | What this vault holds, by shape and source kind | you do not yet know what the library covers |
| `verify_project_evidence` | read | Recheck a saved project evidence locator against the current source | another session needs to verify the project page cited by an offering |
| `verify_source_pages` | read | Read 1–8 located pages of the original PDF to check a claim | after catalogue → graph → conversion section |
| `web_search` | read | Search the open web (or scholarly works, or an encyclopedia) for sources the library does not hold yet | the vault holds nothing, or too little, on what is needed: course pages, product documentation, tutorials, papers, reference articles |
| `work_contract` | read | Read the versioned work specification and supported execution profiles | constructing a development or research assignment |
| `work_events` | read | Read durable work updates after a cursor | collecting progress without rereading complete logs |
| `work_get` | read | Read one work ticket, its version, next action and evidence references | checking progress before a decision |
| `work_list` | read | List this library's work tickets | finding queued, blocked or completed assignments |

## Contribute

_writes inside the library's rules: what the librarian's own work calls_

| Tool | Effect | What it is for | Use it when |
| --- | --- | --- | --- |
| `add_candidate` | write | Put a catalogued note, project file or exact paper/code graph citation forward | you know evidence a round did not surface |
| `admit_contract` | write | Ask the Core to admit this round's contract | the proposal is settled and the round needs its bounded contract |
| `archive_note` | vault_write | Move a note out of the way into Archive/, keeping it (nothing is deleted) | a note of yours is obsolete or was written in error |
| `audit_targets` | write | Audit the contract's protected targets against their snapshot | auditing a contract that changed the vault, before its verifiers count |
| `canvas_draw_workflow` | write | Draw a saved workflow onto an Obsidian canvas | a person wants to see or edit a workflow as a canvas |
| `capability_install` | write | Install a proposed outside server - only once the person says yes | an add_capability session's install phase |
| `capability_propose` | write | Propose one exact, pinned definition for an outside server | an add_capability session's propose phase, after the candidate was assessed |
| `checkpoint` | write | Close a round: what was learned, the field's own vocabulary, 2-4 open sub-threads and the next named targets | after every research_round |
| `clerk_next` | read | The next waiting clerk task: one question, one text, one answer shape | you are the clerk agent, and only then |
| `clerk_submit` | write | Submit the clerk agent's answer to one waiting task | you are the clerk agent and have answered the task from its text alone |
| `close_brief` | write | Close a brief with its coverage verdict and what was decided about it | a need is settled |
| `cohort_freeze` | write | Freeze the top candidates into a cohort and write it to a visible note | before a sweep: the cohort is the reviewable unit |
| `commission_answer` | vault_write | Apply the tier-0 overseer's one consolidated answer to a commissioned ingestion | the overseer reviewed the current commissioned question |
| `community_rebuild` | write | Build an advisory whole-library community map from indexed links. | you need to see clusters and central notes across a mature library |
| `compare_project_components` | write | Compare two explicitly selected project-map components | assessing a specific source component against a selected target project |
| `compare_repository_to_project` | write | Compare a native repository extraction plan with one selected project component | assessing a catalogued repository capability against an explicit target project |
| `concept_candidates` | write | Scan recorded term usages and stage a concept candidate for each term seen across several sources | building the glossary; re-running never restages a decided term |
| `create_project` | vault_write | Create the Project note a thread works toward - a pursuit (course, job, project, research or learning) with its own goal, milestones and focus | framing a new project |
| `decide` | write | Decide a candidate: keep (with the role it would play), context (kept as background only: it does not answer the need), reject or defer, and why. `source` may be a list: one call decides several with the same disposition and reason, e.g. rejecting a run of off-topic hits. A candidate belongs to the brief whose round found it first; name `brief` to keep it for another brief | the Judge phase |
| `deep_read` | write | Read a staged source's whole text chunk by chunk: its claims and limits with the pages they came from, its terms, and any reasoning stance it teaches (staged as a lens) | a staged document, paper or page is worth more than its opening window; before accepting it |
| `deep_read_note` | write | Deep-read a source that is already accepted: its whole text, staged as a revision of its note | an accepted source was only skimmed at intake, or its text is worth reading in full now |
| `delegate` | read | Hand independent questions to helper agents that research them at the same time - each reads the library and the web, and reports back | a request splits into separate questions (one per topic, source or module) that can be looked into at once |
| `desk_pin` | write | Pin a note to a pursuit's desk - a pin never decays out of the working set | a note is central to this pursuit and should always be there |
| `desk_unpin` | write | Unpin a note from a pursuit's desk - it still shows while it decays | a note is no longer central to this pursuit |
| `dik_rebuild` | write | Rebuild the Data and Information records of sources accepted before they existed, and stage the note sections they support | older sources lack Components / Chapters, or their evidence was re-surveyed |
| `dispatch_plan` | read | Run a lead-compiled task DAG with snapshot packets and verified citations | bounded code investigation; outputs remain advisory |
| `draft_offering` | write | Draft an offering with a summary and evidenced claims. Each claims item must be {text, source, quote}; source is the exact catalogued note name, or a paper graph's cite_as ('<graph-label>/doc:N'), or an exact code graph entity handle ('<graph-label>/entity:<id>'), and quote is verified against its source. In multi-brief sessions name brief= so the offering uses only that brief's synthesis. Do not use evidence_quote. | the Synthesise phase, after record_synthesis |
| `draft_workflow_from_trace` | write | Draft a reusable workflow from successful reads in this session | reusing a source-review or co-work procedure |
| `edit_note` | vault_write | Add to or replace one section of a note in Notes/ or Projects/, or set its frontmatter fields (aliases, related, status...) | a note of yours, or a project's working note, needs a section added or changed |
| `engagement_propose` | write | Record a proposed source-bound workbench engagement. | an agent has inspected a source and a person may later choose to execute it |
| `folder_accept_policy` | write | Accept a surveyed root's unambiguous, non-sensitive folder cards as suggested, and apply their groups | promotion mode is agent and a surveyed root's cards wait for a decision |
| `folder_draft` | write | Have the Clerk draft one folder card's description and sensitivity review from its inventory | a folder card has no description yet |
| `folder_draft_pending` | write | Have the Clerk draft every waiting folder card under a surveyed root that has no draft yet: its description and its sensitivity check | after a survey, so that policy acceptance can decide the cards (an undrafted card is held as 'sensitivity not yet checked'); the ingest-folder pipeline's draft step |
| `folder_queue_accepted` | write | Queue the documents of every accepted reference folder under a surveyed root | after a root's folders are accepted, so accepting a folder can lead straight on to intake |
| `folder_queue_sources` | write | Queue an accepted reference folder's documents for intake as Sources | a third-party, research-docs or own-docs folder is accepted and its documents should become Sources |
| `folder_survey` | write | Survey a folder the person connected or routed you to: inventory its subfolders into folder cards with suggested purposes, reading metadata only | a person asked for a folder to be brought into the library |
| `freshness_check` | write | Ask the host again what each catalogued repository is now - gone, moved, archived, relicensed, pushed - and report where a note has gone stale | periodically, or before relying on a repository the library caught long ago |
| `gitignore_ensure` | vault_write | Make sure the vault's .gitignore holds these patterns | before committing, so derived files and secrets stay out of history |
| `index` | write | Bring the search index up to date with the notes | notes were edited outside the librarian, or search says the index is stale |
| `ingest` | write | Fetch a source (GitHub repo, arXiv id, DOI, dataset or web page, or a file in Inbox/), record what came back as evidence, check what was really read, describe it and stage it | you have found something worth cataloguing |
| `ingestion_begin` | write | Approve a surveyed folder's staged sources into the batch and start it, as the person; for any other caller, hold that decision on the person's agenda | the ingest-folder pipeline's last decision, once its documents are captured |
| `intake_run` | write | Capture what is waiting in the queue | the queue has items |
| `macro_run` | vault_write | Run an audited multi-step macro through normal policy gates. Macros: evidence_to_claim_check, inspect_map_source, intake_to_stage, review_staged_candidate, search_and_judge, source_pages_to_claim_check. | a known path such as inspect_map_source or intake_to_stage fits |
| `model_expectation_propose` | write | Propose a strict declarative expectation from an evidenced staged model card | a model source has been captured and its route contract is ready for human review |
| `note_move` | vault_write | Rename a note, move it to a different folder, or both - updating every \[\[link\]\] to it across the vault so nothing breaks | a note's name no longer fits, or it belongs in a different folder |
| `ocr_pdf` | write | Read a PDF's pages that have no text layer (a scan) with the library's OCR model, into one markdown text | a PDF was flagged needs_ocr |
| `open_brief` | write | State one question, its constraints and corpus, and whether it needs a cross-project comparison | the Need phase |
| `pdf_to_markdown` | write | Clean a PDF's mechanically-extracted text into readable markdown, written as generated library work under .librarian/conversions/ | a PDF's raw extraction is full of broken line-wraps, running headers/footers and page numbers, and a clean copy would help both the person and the model read it |
| `project_edit` | write | Change one file in an allowed project folder: replace one exact snippet, or create a new file - shown as a diff first with dry_run | a proposed change has been agreed and the person allowed edits in that folder |
| `project_restore` | write | Undo a project edit: put back the previous text of a file from the backup an applied project_edit returned - shown as a diff first with dry_run | an edit turned out wrong and should be reverted |
| `project_scan` | write | Map the project's components and how they relate, into its librarian-app/ | starting work on a project, or after it has changed |
| `promote_offering` | vault_write | Move a staged offering into the vault, as the vault's promotion setting allows | the offering is drafted |
| `queue_remove` | write | Take references out of the intake queue, with the reason | a queued or failed reference is no longer wanted |
| `queue_retry` | write | Put failed captures back in the intake queue | a capture failed for a reason that has since been fixed (network, a moved file) |
| `ranking_benchmark` | write | Benchmark one retrieval-ranking candidate offline against held-out vault questions. | a candidate exists and the person wants evidence before selecting it |
| `ranking_candidate_generate` | write | Generate a bounded local ranking candidate from existing feedback. | enough normalised local search feedback has accumulated |
| `record_project_rung` | write | Record a durable, provenance-bound GA-08 native ladder rung (purpose, impact/counterfactual, or synthesis) | after reading project_map and read_project pages for a selected component |
| `record_synthesis` | write | Record the synthesis for one named brief over only what survived Judge for it | the Synthesise phase, before any offering |
| `record_trace` | write | Record another tool's research process (a Deep Research trace) as evidence and as a replayable trace | the person brings a report from another tool |
| `reduce_round` | write | Reduce this round's results to requirement statuses | every planned predicate has a result and the round is ending |
| `refile_source` | vault_write | File catalogued sources under an accepted topic, and rewrite the topic indexes this changes | a topic_propose refile suggestion, or a source filed under the wrong topic |
| `reflection_draft` | write | Draft a short reflection from a week's own gathered tasks, activity and desk | a weekly review, once agenda/activity/desk_show have been gathered |
| `repair_install_remedy` | write | Save a remedy workflow into the vault; acceptance stays gated on the Owner | proposing or installing a vault remedy workflow |
| `repair_ticket` | write | Run a bounded, Owner-approved (or commissioned) remedy for an open ticket with separate Oracle pre/post verification before closure | repairing a mapped ticket such as R5 mapped_shortfall findability |
| `request_raw_source_access` | write | Ask a person for one raw source read by this session and bound route | a tier-1 or tier-2 task needs raw access instead of the located section route |
| `research_round` | write | Run one research round: the queries, against the catalogue first | the Search phase; the queries come from the last checkpoint, not the original wording |
| `review_due_open` | write | Open a parked learn session for each concept whose review is due | review tasks have piled up and the Spaced Repetition plugin is not installed |
| `role_requalify` | write | Qualify replacement candidates for a role whose model cannot do the live work, under a USD ceiling | remedy R6: a role's model failed in the work's reply format or time |
| `sandbox_run` | write | Run a Python or shell script you wrote, in an air-gapped container | a question is settled by running code - a calculation, parsing a file, checking what a snippet does - and the person allows it |
| `save_workflow` | write | Save a workflow or pipeline into this vault | a definition validates and should be kept |
| `scout_discover` | write | Search GitHub with the domain register's seed queries for candidates | the vault is thin somewhere and you want what nobody has named yet |
| `scout_expand` | write | Read catalogued curated lists (container: true) into candidates | the vault holds awesome-lists or other curated indexes |
| `source_review_request` | write | Reserve an uncertain source acceptance judgment for the user | the agent is unsure what to conclude about a source |
| `stage_artifact` | write | Stage a draft (a synthesis, an interpretation) for the person | the contract's work produced text a person must judge |
| `staging_decide` | vault_write | Accept, approve, reject or defer staged items, one or a batch | an item has been reviewed |
| `staging_flag` | write | Mark a staged item sensitive (or clear the mark, as a person) | an item is dual-use: offensive security, surveillance |
| `staging_review` | write | Assisted review: an unframed Bottom Line draft from the evidence alone, a sensitivity check, and (given a need) a framed fit judgement with its quote shown in context | before deciding a source |
| `sweep` | write | Ingest the next members of the current cohort, unattended, into staging | retrieval has passed its eval and the last cohort was read |
| `task_add` | vault_write | Add a dated task (a Markdown checkbox) to a note's section - Milestones by default | a pursuit needs a plan, or a next step needs a date |
| `task_done` | vault_write | Check off an open task on a note, matched by its text | a milestone or task is finished |
| `ticket_note` | write | Record what was tried or found on an open ticket, or hand it to its next owner | after a repair attempt, a finding, or when the ticket belongs to someone else |
| `topic_propose` | write | Propose topics from the sources the library holds, staged for a person to accept, with examples, coverage and alias suggestions | many sources are Unfiled, or the topic list no longer fits the library |
| `understanding_record` | vault_write | Record what the person understands about a concept, in their own words | a learn session's practice or consolidate phase |
| `update_project` | vault_write | Change a Project note after it was created: its stage, goal, summary, horizon, disqualifiers or fixed constraints | a pursuit's stage or goal has changed, or it was created with too little |
| `vault_commit` | vault_write | Commit every change in the vault | after a batch of work |
| `vault_push` | vault_write | Push the vault's commits to its remote | after committing, to back the vault up |
| `verify_access` | write | Check whether a dataset's recorded access points still answer, and record when | before relying on a dataset's files or API - a `data` result shows each access point with when it was last checked |
| `verify_grain` | write | Run the planned Tier A check for one predicate | auditing a contract: each planned predicate needs its result |
| `views_refresh` | vault_write | Rewrite the generated topic indexes and the Master Index from the notes | after notes were edited or refiled outside the librarian, or the indexes look stale |
| `work_approve` | write | Approve an exact work proposal and queue its autonomous execution | the owner or commissioned agent reviewed the pinned plan |
| `work_cancel` | write | Request cancellation and retain partial evidence | stopping a ticket under its existing mandate |
| `work_create` | write | Create a durable work assignment without starting paid work | development or research needs an owned specification |
| `work_prepare` | write | Assemble source-bound context and obtain a bounded Lead proposal | a draft has a planning mandate and budget |
| `work_resume` | write | Resume approved work after resolving its named blocker | authority and evidence remain valid after a pause |
| `work_update` | write | Revise work and invalidate its previous approval | the specification or permitted outcome changes |
| `write_note` | vault_write | Write one of your own notes for the person - a study plan, a reading list, a guide to what you found - in Notes/ or Projects/<project>/ | the person asks for a note, plan, list or guide to be saved in the library |

## Curate

_the person's own controls: never a model's call_

| Tool | Effect | What it is for | Use it when |
| --- | --- | --- | --- |
| `accept_artifact` | write | Accept a staged artifact as meeting a requirement | the person has read the exact draft and judges it meets the requirement |
| `accept_workflow` | write | Accept a saved workflow or pipeline so it may run unattended | you have read it |
| `answer` | write | Record the person's answer to a question the session asked | the person has answered |
| `batch_cancel` | write | Stop the running batch after its current stage | a person wants processing to stop |
| `branch_session` | write | Fork a new thread from a message here, leaving this one as it is | exploring a different reply to the same point without losing this thread - never the model's own call, only the person's |
| `clear_session_taint` | write | Person review of the exact source set before clearing session publication taint |  |
| `cohort_reviewed` | write | Mark a cohort as read by a person | you have read the cohort note |
| `embed_index` | write | Embed the library's text with the chosen embedding model (slot 6) | a person has chosen an embedding model and seen what embedding will take |
| `engagement_close` | write | Close an engagement with its application and outcome, or force-close it with a reason. | the person has used or decided not to use a workbench result |
| `engagement_start` | vault_write | Start a person-approved source-bound execution engagement. | a person reviewed the pinned source, command, image and isolation warning |
| `extend_budget` | write | Give the current phase more calls | a person sees the phase's budget spent with its work unfinished |
| `extract_materialize` | write | Fetch bounded source excerpts at a pinned surveyed revision. | a person reviewed an extract plan and needs the attributed code material |
| `folder_accept` | write | Accept one folder card with its purpose, authorship and graph, and apply its group | the person decides a folder in Folders |
| `folder_approve_batch` | write | Approve 1-100 waiting folder cards for the next batch | the person approves folder cards in Folders |
| `grant_commission` | vault_write | Grant a tier-0 overseer one bounded process run in this library | the person has reviewed the exact process, inputs, decisions and limits |
| `lens_adopt` | write | Adopt an accepted lens for this thread: its instruction joins the model's system prompt until dropped | the person has chosen a lens to reason with |
| `lens_pack_accept` | write | Accept a lens pack's exact text: its lenses join the lens store | the person has read a pack and wants its lenses available |
| `macro_resolve` | vault_write | A person's answer for a macro step whose outcome is unknown: record it as applied, or send it again. | a person has checked whether an interrupted macro step took effect |
| `model_catalog_adopt` | vault_write | Adopt a standard model catalogue: its models join this vault as accepted sources, already-reviewed evidence and all | a provider's catalogue is ready and the person wants its models available without profiling each one by hand |
| `process_approved` | write | Begin the approved batch: read and review every source approved for ingestion, then return each for acceptance | a person clicks 'Click here to begin' in Staging |
| `ranking_restore` | write | Restore the previous manually selected retrieval-ranking policy. | a candidate's live local results should be rolled back |
| `ranking_select` | write | Select a locally benchmarked retrieval-ranking candidate. | a person reviewed its offline benchmark and comparison |
| `reflection_accept` | vault_write | Append a reflection to a pursuit's own Reflections section | a person has read a drafted (or their own) reflection and wants it kept |
| `reject_artifact` | write | Send a staged artifact back | the person judges a draft does not meet the requirement |
| `request_evidence` | write | Ask for evidence a requirement must have | the person wants something located or checked before accepting |
| `revoke_commission` | vault_write | Revoke a tier-0 commission immediately | the person withdraws an earlier grant |
| `rewind_session` | write | Discard a message and everything after it, in this thread | a message (or its reply) turned out wrong and the thread should continue from before it - never the model's own call, only the person's |
| `role_assign` | write | Assign a qualified model to one work role on its own passing evidence; never the Lead | remedy R6 found a candidate whose probes passed |
| `run_claim_input` | write | Run a challenged claim's failing input: one function call, in a sandbox | a person pressed Run it on a challenge that carries a failing input |
| `sandbox_run_file` | write | Run a script file from the library, in the air-gapped sandbox | a person pressed Run this script in the document pane |
| `set_requirement` | write | Set or revise a requirement of an audited session | the person states what the audited work must achieve, or changes it |
| `set_structured_output` | write | Choose whether a work role's reply is requested as a JSON object: required, preferred or off | a role keeps failing on fenced or prose replies, or a model refuses JSON mode |
| `source_label` | write | Change a source's authorship label, for example claim a file as the person's own | the person says who made a file: it moves the label, the paper's graph and its link |
| `task_route` | vault_write | Triage one overdue task: reschedule it, drop it, or keep it as is | a weekly review's overdue list - decided by the person, never the model |
| `ticket_close` | write | Close a ticket with its resolution | the person has seen the repair or decided the ticket |
| `v1_import_stage` | vault_write | Stage selected safe V1 categories for ordinary review. | a person reviewed a V1 import plan and wants an explicit batch staged |
| `withdraw_reference` | write | Withdraw a durable result reference from retrieval | a person no longer wants a cited oversized read reopened by any conversation or helper |
| `work_reconcile` | write | Make a damaged, rewound or copied work ledger writable again; quarantine its damaged tail and withdraw unprovable approvals | work_list reports an integrity problem and every work change is refused |
| `work_reconciliation_evidence` | write | Record person-supplied evidence for settling a blocked Work attempt | an unsettled attempt has a provider receipt or known delivery outcome |
