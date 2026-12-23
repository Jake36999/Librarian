# Connecting agents to a library

Use this page to give Claude Code, Codex, Cursor or any other MCP client access to a Librarian
library. An agent working on something else can then search what you have read, and record what it
used.

## How it connects

The MCP server (`resource-librarian mcp`) holds nothing itself. It forwards each call to the
**running Core** of one library, over a private address on your own computer. Two things must be
true:

1. **The server knows which library.** It looks in this order:
   - `--vault <folder>` on its command line;
   - the environment variable `LIBRARIAN_VAULT`;
   - the library that contains the folder it was started in.
2. **A Core is running for that library.** Open the library in the app, or run
   `librarian host start --vault <folder>`.

One server process serves one library. To use another, change its `--vault` and restart the client.

## The client entry

For Claude Code this goes in `~/.claude.json`. Other clients use the same fields:

```json
"mcpServers": {
  "librarian": {
    "command": "C:/path/to/librarian/.venv/Scripts/python.exe",
    "args": ["-m", "resource_librarian", "--vault", "D:/Research", "mcp", "--tier", "consult"]
  }
}
```

`--vault` comes before `mcp`, because it belongs to the whole command.

## What an agent may do

| `--tier` | Allows |
|---|---|
| `consult` (default) | Reading and searching, a thread for work on another project, and recording what was used |
| `contribute` | Also research in the library, staging and writes, in the phases that allow them |
| `consult_readonly` | Reading one library's reviewed sources from another library, with a grant token |
| `curate` | The person's own controls. Do not give this to an agent |

The library's own settings still apply: the Plan, Ask and Auto modes, single tools set to ask or
deny, and spending limits. In Ask mode a write waits for you in the Librarian window.

## A good first session

1. `open_session` with a purpose. Use `apply` when the agent is working on another project, and
   `explore` to research a question in the library.
2. `search` before opening notes one by one. Each result has a `verdict` that says whether the
   coverage can be trusted.
3. `get_note` for a note by name, and `read_source_section` for the relevant part of a long source.
4. `check_quote` before quoting.
5. `log_use` and `record_application` to record what was used, so the library learns what helped.

Every result carries the current phase, the remaining budget and the next step. A refusal names its
rule, and `rules` explains any rule by its code.

For longer work, use a [work ticket](work-tickets.md): the agent writes the assignment, a person
approves the exact plan, and the Core runs it within its budget.

## Helpers

During a thread, a lead model can hand independent questions to helper models with
`delegate(questions=[...], tier=1 or 2)`. Helpers have a fixed set of reading tools and report back;
they do not write. Each answer is limited to 4,000 characters. How many run at once depends on the
effort setting: 1 to 4 at tier 1, and 3 to 12 at tier 2.

## Starting and stopping

```powershell
librarian host status                       # every running Core, its library and address
librarian host start   --vault D:\Research  # reuses a running Core instead of starting another
librarian host restart --vault D:\Research  # after updating Librarian: a Core keeps the code it started with
librarian host stop    --vault D:\Research  # refused while work is in progress
```

## What the answers mean

| Answer | Meaning | What to do |
|---|---|---|
| `CORE_REQUIRED: no vault` | The server does not know which library to use | Set `--vault` and restart the client |
| `CORE_REQUIRED: no Librarian Core is running` | Nothing is serving that library | Open the library, or run `host start` |
| `{"attached": url}` when starting the app | The library was already running, so that Core was opened | Nothing |
| `vault_in_use` when starting the app | A running process holds the library but does not answer | Stop the process the message names, then start again |
| `stale_vault_lease` | A Core ended without releasing the library | Check with `host status` that no Core is listed for it, then start once with `LIBRARIAN_VAULT_TAKEOVER=1` set |
| `requires screened qualification for role '…'` | The model for that role has not passed its check | Run the check in Settings, or assign another model. See [model qualification](qualification.md) |

## Choosing a library

Use a real library, not a code repository. Opening a folder as a library adds `.librarian/`,
`About/` and `Indexes/` to it. To let agents read a repository, attach it to a library as a read-only
folder: `librarian --vault <library> attach <folder>` prints the plan first.
