# Librarian

A research library on your own computer that you, and the AI agents you work with, can search,
question and build on.

You give Librarian sources: papers, repositories, books, web pages, PDFs. It keeps one structured
note per source in a folder of plain Markdown, indexes them, and lets you work with them in a chat
window, in Obsidian, from the command line, or from any agent that speaks the Model Context
Protocol (MCP). You choose the language models. Nothing enters the library until it has been
reviewed, and drafted claims carry the quotes they rest on.

**Status:** version 3.0.2 with later fixes ([release notes](docs/release-notes.md)). It is built and
tested on Windows with Python 3.11, 3.12 and 3.13. There is no signed installer yet, so install it
from this source.

---

## What it does

- **Libraries** hold your sources as notes: one note per source, with the evidence it was written
  from, plus concepts, projects and finished pieces.
- **Search** finds sources, passages and earlier work by words, by facts such as licence or
  language, and by meaning once you choose an embedding model. Each result says why it came back.
- **Chat** answers from the library. A question that needs more than one search opens a *thread*
  with phases (frame, search, judge, synthesise, check out), so a model can write only what the
  current phase allows.
- **Intake** brings in GitHub repositories, arXiv papers, DOIs, web pages, datasets and your own
  files, and records what came back as evidence.
- **Staging** is where everything waits for review. Accept, reject or defer each item.
- **Checks** compare a quote or page reference with the original text, and a separate reviewer
  model can judge drafted claims against their sources.
- **Work tickets** give an agent a durable, budgeted research or coding assignment. You approve the
  exact plan before it runs.
- **Projects**: attach a folder read-only, search the files in it where they are, and map how its
  parts relate.
- **Spending limits**: each paid model call is reserved against your limit before it is sent.

[Capabilities](docs/capabilities.md) lists what works, what is partial and what is left out.

---

## Install

### Windows: Setup.bat

Double-click **`Setup.bat`** in this folder. It sets up this copy in one go:

- a Python environment of its own (`.venv` here), so this copy runs its own code;
- Librarian, with the MCP server, PDF text and semantic search;
- a check that it starts;
- a desktop shortcut, **Librarian**, that opens the library picker.

It is safe to run again. Options pass through:

```bat
Setup.bat -Extras "mcp,pdf,embed,dev"    REM also the test suite
Setup.bat -NoShortcut                    REM no desktop shortcut
Setup.bat -BuildUI                       REM rebuild the interface from ui\src (needs Node.js)
```

### By hand

```bash
pip install -e ".[mcp,pdf,embed]"   # agents over MCP, PDF text, search by meaning
pip install -e ".[dev]"             # also what the test suite needs
```

The code is plain Python, but only Windows is tested.

---

## Open a library

The desktop shortcut opens the **library picker**. From it you can:

- open a library you have opened before;
- **create a library**, by name and place, optionally with a starting profile (software systems, a
  course, history);
- **open a folder as a library**. A folder inside a library opens that library. Any other folder
  becomes a library only if you agree, and only what is missing is added: nothing already in it
  changes;
- forget a library from the list. The folder itself is left alone.

`Librarian.bat --pick` opens the same page. The same steps from a terminal:

```bash
resource-librarian init ~/MyResearch --profile software-systems
resource-librarian --vault ~/MyResearch app --open
resource-librarian app --pick --open
```

`librarian` and `resource-librarian` are the same command.

On Windows, `scripts/new-vault.ps1` does this from inside a project's folder: it opens or creates a
library for the subject and registers the project in it:

```powershell
C:\path\to\librarian\scripts\new-vault.ps1 -Domain Software -Profile software-systems
C:\path\to\librarian\scripts\new-vault.ps1    # or a one-off library at .\.librarian-app
```

### Keep a library running

One process, the **Core**, serves each library. Closing the browser tab does not stop it.

```powershell
librarian host start --vault D:\Research --open
librarian host status
librarian host restart --vault D:\Research
librarian host stop
```

The [operator guide](docs/operator-guide.md) covers health checks, keys, updates and recovery.

---

## Ways to use it

### The app

A page served on `127.0.0.1` with **Chat**, **Staging**, **Search** and **Settings**. The interface
ships ready-built; its source is in `ui/` (TypeScript, no framework).

### Agents over MCP

Claude Code, Codex, Cursor and other MCP clients can use a library's tools:

```bash
resource-librarian --vault ~/MyResearch mcp                    # search, read, record what was used
resource-librarian --vault ~/MyResearch mcp --tier contribute  # also research threads and staged writes
```

The MCP server never opens the library itself. It forwards each call to the library's running Core,
so the same permissions and spending limits apply as in the app. Start the library first.
[Connecting agents](docs/connecting-agents.md) has the client entry, the permission levels and what
each refusal means.

### Obsidian

`obsidian/` is a desktop plugin that opens Librarian inside your vault. The notes are ordinary
Markdown, so you can edit them directly. If you are editing a note that Librarian also wants to
change, it stops and shows a conflict instead of overwriting your work.
See [obsidian/README.md](obsidian/README.md).

### Claude Cowork and Claude Code

`plugin/` adds commands such as `/research` and `/resume`, and a `clerk` agent for small description
tasks. See [plugin/README.md](plugin/README.md).

### The command line

Every tool is also a subcommand. Output is JSON by default.

```bash
resource-librarian --vault ~/MyResearch search --query "parse SQL lineage"
resource-librarian --vault ~/MyResearch get_note --name "apache - airflow"
resource-librarian --vault ~/MyResearch ingest --ref "https://github.com/owner/name"
resource-librarian --vault ~/MyResearch doctor   # what this install can and cannot do
```

---

## Models and keys

Librarian does not include a model. Add at least one provider under **Settings → Providers & keys**:

| Provider | Key variable |
|---|---|
| [DeepInfra](https://deepinfra.com) | `DEEPINFRA_API_KEY` |
| [OpenAI](https://platform.openai.com) | `OPENAI_API_KEY` |
| [Anthropic](https://anthropic.com) | `ANTHROPIC_API_KEY` |
| A local server, such as [LM Studio](https://lmstudio.ai) | none |
| Any other OpenAI-compatible server | your choice |

Keys are kept in Windows Credential Manager, or in Obsidian's secret storage when Obsidian starts
the Core. They are never written into a library.

Then assign a model to each role you want to use, under **Settings → Models & services**:

| Role | What it does |
|---|---|
| Lead | Runs the chat and research threads |
| Scribe (*Notes* in Settings) | Writes notes and drafts |
| Clerk (*Small tasks / reviewer* in Settings) | Many small, bounded tasks |
| Oracle | Judges drafted claims independently |
| Doctor | Repairs held or failed work |
| Reading, speech and search services | OCR, read aloud, speech recognition, embeddings |

Assignments can be changed at any time. Some roles need a model that has passed a short check
first; [model qualification](docs/qualification.md) explains the levels.

A list of 102 models offered by DeepInfra, with their prices and limits as read in September 2026,
ships with the package. Prices change, so check the provider before relying on them:

```bash
resource-librarian --vault ~/MyResearch model_catalog_adopt --provider deepinfra
```

### Web search

`web_search` uses the first of these that is set up:

| Backend | Setting |
|---|---|
| [Brave Search](https://brave.com/search/api/) | `BRAVE_API_KEY` |
| [Tavily](https://tavily.com) | `TAVILY_API_KEY` |
| [SearXNG](https://searxng.github.io/), run by you | `searxng_url` under `[search]` in the library's config |
| Wikipedia | none needed |

Scholarly search uses [OpenAlex](https://openalex.org) and needs no key. More tools can be added as
MCP servers under **Settings → Tools & integrations**.

---

## Permissions

Tools are grouped by the most a caller may do:

- **consult**: read, search, and record what was used;
- **contribute**: also research threads, staging and writes inside the library's rules;
- **curate**: the person's own controls, never given to a model.

The app adds a mode on top: **Plan** (reads only, the model proposes), **Ask** (every write waits for
you) and **Auto** (writes inside the current phase and the library's settings). You can also set any
single tool to allow, ask or deny.

---

## Lenses

A lens is a way of reading a kind of material, taken from a source you have read: the stance, the
sentence that grounds it, when it applies, and questions to ask. Reading a source in depth proposes
lenses, and you accept, edit or discard them. An accepted lens can be adopted in a thread, where it
guides the model until you drop it.

Four packs of ready-made lenses ship with Librarian: assessing sources, choosing tools, planning
tests and reading historical sources. Each joins a library only when you accept it.

---

## What a library looks like

A library is any folder with `.librarian/config.toml` in it.

```
MyResearch/
├── Sources/        one note per accepted source, by kind
├── Concepts/       ideas, and the sources that use them
├── Projects/       what you are working towards
├── Offerings/      finished guides and reports
├── Applications/   what was used, where, and how it went
├── Indexes/        the master index and one page per topic
├── Inbox/          drop files here
├── About/          this library's rules and reference pages
├── .evidence/      what was fetched, kept unchanged
└── .librarian/     settings, threads and staging
```

---

## Optional parts

- **[Geo-Grapher](https://github.com/Jake36999/Geo_Grapher)** builds graphs of code and papers. When
  it is installed, Librarian runs one instance per library and offers its search and architecture
  tools. See [plugins](docs/plugin-discovery.md).
- **Docker** runs scripts and pinned repository code in containers without network access. See the
  [workbench](docs/workbench.md).

---

## Documentation

Start at the [documentation index](docs/README.md).

## Tests

```bash
pip install -e ".[dev]"
pytest                   # about 4,400 tests
pytest -m slow -s        # larger checks on synthetic libraries of 1,000 and 5,000 sources
```

The interface has its own browser checks: `npm ci`, `npm run build` and `npm run smoke` in `ui/`.

## Licence

[MIT](LICENSE).
