# What Librarian can do

This page says what works, what is only partly there, and what is left out. The
[tool reference](tool-reference.md) lists every tool by name.

| Status | Meaning |
|---|---|
| Works | Built, and covered by the automatic tests on Windows |
| Optional | Works when an extra package, model or program is installed |
| Partial | Part of it works; the missing part is named |
| Experimental | Works, but with little testing or no proof yet that it helps |

## Building a library

| Capability | Status | Notes |
|---|---|---|
| Capture a source from GitHub, arXiv, a DOI, a dataset page, a web page or a file | Works | What came back is stored unchanged as evidence before anything is drafted from it |
| Review before anything is added | Works | Items wait in Staging. Accepting is a person's decision unless you let the library's agents accept |
| Read a source in depth | Works, needs a model | Claims, limits and terms, with the pages they came from. A long PDF is read in parts |
| Turn a PDF into clean Markdown | Optional | Needs the `pdf` extra and a model. The original is never changed |
| Read scanned pages (OCR) | Optional | Needs the `pdf` extra and an OCR model |
| Connect folders you already have | Works | A read-only survey proposes what each folder is; you accept it. Files stay where they are and are never rewritten |
| Topics, concepts and generated indexes | Works | Models propose, a person accepts |
| Find duplicates, stale repositories and unsupported numbers | Works | Reports only: nothing is merged or deleted |
| Bring notes from the earlier Resource Library (V1) | Works | One way, previewed first. See [migration](migration.md) |

## Finding things

| Capability | Status | Notes |
|---|---|---|
| Search sources, passages, concepts and earlier work | Works | Says why each result came back and whether the coverage is good enough to trust |
| Search files in connected folders | Works | After you accept the folder |
| Search by meaning | Optional | Needs the `embed` extra or a hosted embedding model |
| Search the web and scholarly works | Works | Brave, Tavily, SearXNG or Wikipedia, and OpenAlex. A result is a lead, never evidence, until it is captured |
| Try a different ranking | Experimental | Built from your own feedback and tested offline. It is used only if you choose it |
| Map communities of linked notes | Experimental | Advice only. Its results have little test coverage |

## Working with it

| Capability | Status | Notes |
|---|---|---|
| Chat, with research threads in phases | Works, needs a model | Threads can be parked, resumed, branched and rewound |
| Helpers | Works, needs a model | A lead model can hand independent questions to helper models, which read but do not write |
| Work tickets for research and code | Works, needs models | Durable, with a budget and an approved plan. Code changes are made and tested in a separate Git worktree. See [work tickets](work-tickets.md) |
| Audited threads | Partial | Requirements are closed only by exact checks or by a person. There is no default review by a model |
| Workflows, pipelines and sprints | Works | Fixed sequences of tools, saved as YAML. One an agent wrote runs unattended only after a person accepts it |
| Draw a workflow on an Obsidian canvas | Works | The drawing compiles into the same YAML |
| Read a project, map its parts and edit single files | Works | Edits are limited to folders you allow, shown as a diff, and can be undone |
| Extract parts of a repository | Partial | Python, JavaScript and TypeScript files at a pinned revision. Nothing is run |
| Projects, goals, tasks, reviews and reflections | Works | Kept as ordinary Markdown tasks and notes |
| Lenses | Works | Reading stances taken from your sources, adopted per thread |

## Checking the answers

| Capability | Status | Notes |
|---|---|---|
| Check that a quote is in its source | Works | No model needed |
| Compare a claim with the original PDF pages | Works | Reports whether the words are there. Whether they support the claim stays a judgement |
| Review drafted claims with a separate model | Works, needs a model | The reviewer sees the quotes, not the author's reasoning |
| Run a claim's failing example in a container | Optional | Needs Docker |

## Ways in

| Client | Status | Notes |
|---|---|---|
| Browser app | Works | Served on `127.0.0.1` only |
| MCP server | Works | One process serves one library. See [connecting agents](connecting-agents.md) |
| Obsidian plugin | Works | Desktop only. Tested in a simulated Obsidian view |
| Cowork plugin | Works | Commands, skills and a clerk agent |
| Command line | Works | Every tool is a subcommand |
| Windows tray companion | Works | Installed by a release bundle |

## Limits, cost and safety

| Capability | Status | Notes |
|---|---|---|
| Permission levels, modes and per-tool settings | Works | Enforced by the Core, not by the prompt |
| Spending limits and a receipt for each paid call | Works | Based on listed prices. The provider's bill is the final word |
| Recover a paid call that was cut off | Works | It stays on the books until a person settles it with evidence |
| Keys kept out of the library | Works | Windows Credential Manager or Obsidian's secret storage |
| Read-only sharing between two libraries on one computer | Works | See [plugins](plugin-discovery.md) |
| Read aloud and speech recognition | Optional | Through DeepInfra's speech models |
| Speech, music and video models for plugins | Optional | Through DeepInfra, within the library's spending limit. The key stays in the Core |
| Images, video and audio from an attached folder | Partial | The Core serves them, with seeking. The app has no player for them yet |
| Code graphs and paper graphs | Optional | Through [Geo-Grapher](https://github.com/Jake36999/Geo_Grapher) |
| Containers for scripts and repository code | Optional | Docker is the only mode described as isolated. See the [workbench](workbench.md) |

## Not included

- **A signed installer.** The release scripts are here, but no signed bundle has been published.
- **Support for macOS or Linux.** The code is plain Python, but it is tested only on Windows.
- **A plugin marketplace,** or plugins that run arbitrary code inside the Core.
- **Automatic changes to ranking or models.** A person makes those choices.
- **Exact token counts.** Budgets use a cautious estimate instead of each provider's tokenizer.
- **Operating-system sandboxing** of ordinary tools. Only Docker runs are isolated.
