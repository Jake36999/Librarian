# Who may open the search index

Each library has one search index, a SQLite file. While a Core is running, only that Core opens it.
This keeps two programs from writing it at once.

## Clients

The browser app, the Obsidian plugin, the MCP server and the command line ask the Core. Inside the
Core, one worker owns the database connection:

- Code that needs the index receives the library's `IndexService` and passes it a short function to
  run. It gets back plain copied data, never a connection, cursor or row.
- `tools.library.index_service_for` checks that the service belongs to the right library. A missing
  service, one from another library, or a mix of running and offline use is refused with
  `CORE_REQUIRED`.
- A closed service stays closed. Nothing quietly opens a second connection to carry on.

`tests/test_sqlite_ownership.py` fails if new code opens the database anywhere else.

The desk and the lens store are separate small databases, with their own rules.

## Offline use

A script that works on a library with no Core running must say so. A missing service is not taken as
permission:

```python
communities.rebuild(vault, index_service=core.index_service)
extract.plan(vault, "catalogued-repository", index_service=core.index_service)

# Only when no Core is running for this library:
communities.rebuild(vault, offline=True)
extract.plan(vault, "catalogued-repository", offline=True)
```

The command line looks for a running Core first. If there is none, it takes the library's lease
before opening the index itself.

This is a rule for Librarian's own code and supported entry points. It cannot stop an unrelated
program from opening the file, so do not run your own scripts on the index while a Core is running.

## Notes on Windows

Windows refuses to replace a file that another program has open. Librarian takes a short lock on a
file while reading or replacing it, so its own threads do not get in each other's way. A program
outside Librarian can still hold a note open. The write then fails with a clear message, and the note
is left as it was.
