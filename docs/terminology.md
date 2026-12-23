# Terminology

The words this documentation and the code use, and what each one should not be confused with.

## Authority and execution

| Term | Meaning | Not the same as |
| --- | --- | --- |
| Library, or vault | A folder with `.librarian/config.toml` in it: your notes, sources, settings and threads. | A code repository. |
| Core | The one process that may change a library. It owns the writer, the index, the leases, the sessions and the permission rules. | The browser page, the Obsidian plugin, an MCP server or the command line, which are its clients. |
| Owner, or person | Whoever runs the library. Some decisions are reserved for them. | Any agent, however senior. |
| Registry tier | `consult`, `contribute` or `curate`: the most a caller may do. | A model's role, its quality, or its budget. |
| Role | What a model is assigned to do: Lead, Scribe, Clerk, research helper, Oracle or Doctor (stored as `repair`). Settings shows the Scribe as *Notes* and the Clerk as *Small tasks / reviewer*. | A service such as OCR, speech or embeddings, which has a model but no role in a conversation. |
| Assign (a model to a role) | Choose the route a role uses. It can always be changed. The stored record is called `RoleRouteBinding` in code. | A permanent commitment. |
| Agent tier | 0: an outside agent working for the person. 1: the Lead. 2: the Scribe and research helpers. 3: the Clerk. | A registry tier, or a source's trust tier (gold, silver, bronze). |
| Route | One host, one exact model, its protocol, and the evidence that it works. | A provider, or a model family. |

## Models: evidence and limits

| Term | Meaning | Not the same as |
| --- | --- | --- |
| Capability state | `supported`, `unsupported` or `unknown`. `unknown` means nobody has checked. | Qualification. |
| Qualification | `unavailable`, `experimental`, `screened`, `verified_local` or `verified_release`: what a route has shown it can do in one role. | How recent the evidence is. |
| Evidence freshness | `current`, `advisory_stale` or `hard_invalid`. A change of model, endpoint or protocol makes evidence invalid. A changed prompt makes it stale until checked again. | The level of qualification. |
| Work budget | Librarian's own ceiling on time, turns, tools, helpers, output and spending. | A provider's hidden reasoning setting. |
| Invocation plan | The resolved, secret-free description of one model call, fixed before it is sent. | Permission to choose a model or call a tool. |

## Durable work

| Term | Meaning | Not the same as |
| --- | --- | --- |
| Session, or thread | A piece of work with a purpose, phases and a log. It is `open`, `parked` or `closed`. A parked one can be resumed. | A provider's chat history. |
| Checkpoint | A visible decision that blocks only the action it is about, until it is answered or expires. | Advice in a prompt. |
| Work ticket | A durable assignment with acceptance criteria, sources and a budget, which runs after a person approves its exact plan. | A chat message. |
| Commission | A person's permission for one outside agent to carry one process through, within a limit. | General permission. |
| Execution outcome | How one attempt ended: completed, refused, failed, cancelled, interrupted, or waiting for a person. | Whether a conclusion is true. |
| Closure state | `open`, `partial`, `verified` or `human_judgment`. Only an exact check can give `verified`. | A closed session. |
| Audited session | A session whose requirements are closed only by exact checks or by a person. Its phases are manage, preflight, execute, audit and reduce. | A separate job system. |

## Building bigger processes from small steps

| Term | Meaning | Not the same as |
| --- | --- | --- |
| Action | One registered tool, used once to do one thing. | A step, which is one use of an action inside a process. |
| Workflow | A named sequence of actions, and of other workflows, without a loop. | A session. |
| Pipeline | A sequence of workflows and actions, with routes, parallel parts and spending gates. | A batch of items. |
| Sprint | A sequence of pipelines towards one goal, with its own budget. | A calendar period. |
| Process | Any action, workflow, pipeline or sprint. A process is built only from smaller kinds, or from its own kind without a loop. | A run, which is one execution of it. |
| Manifest | The generated description of a process: its parts, its actions in order, what each can touch, and a digest. | The YAML definition a person writes. |
| Side effects | What a step can touch: `none`, `local_read`, `external_read`, `local_write` or `external_write`. | A permission. |
| Acceptance criteria | Conditions on a step's own result. A result that misses one fails the step. | A test suite. |
| Compensation | A step's declared undo. It is shown when a later step fails, and never run automatically. | A rollback. |
| Mount | The accepted processes one agent tier may use. | That tier's other permissions. |
| Macro | An audited, fixed sequence that shows its plan first and stops at every gate. | A shortcut around permissions. |

## Review and repair

| Term | Meaning | Not the same as |
| --- | --- | --- |
| Oracle | The role that judges work against its specification or its sources. It never does or repairs the work. | The worker, or the Doctor. |
| Doctor | The role that repairs a failure with a remedy from a fixed list, then hands the result back to the Oracle. | A way to change the code or the rules. |
| Verdict | The Oracle's judgement, with its evidence. It can be challenged. | A fact. |
| Remedy | An accepted workflow for one kind of failure, with a stated scope. | A one-off fix. |
| Tier A check | An exact check: a quote's position, a schema, a file's fingerprint, arithmetic. | A model's opinion. |
| Tier B check | A model's review. It never upgrades an open requirement to `verified` on its own. | Acceptance by a person. |
| Human accepted | A person accepted one exact version of something. It is recorded with who and when. | Proof that a claim is true. |

## Material

| Term | Meaning | Not the same as |
| --- | --- | --- |
| Source | A note about something you brought in, with its evidence. | The original file. |
| Evidence | What was fetched, stored unchanged under an id computed from its content. | A summary. |
| Authorship | `owner_created`, `generated` or `third_party`: who made it. | Whether it may be read, or how far it is trusted. |
| Offering | A finished guide, report or template, promoted from a draft. | A draft in Staging. |
| Lens | A way of reading a kind of material, grounded in a sentence from a source. | A prompt template. |
