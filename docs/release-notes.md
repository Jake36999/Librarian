# Release notes

## Since 3.0.2

These changes are in the source. The version number is still 3.0.2.

**Answers and evidence**
- What a tool returns to a model is always valid JSON within the size limit. When something is cut,
  the model is told and can read the rest.
- When a long conversation is shortened, the evidence a decision rests on is kept, and the model is
  told what was dropped.
- A long quote is refused when its words are only in a different source from the one beside it.
- The Core records what each tool call actually delivered to the model, so a wrong answer can be
  traced.

**Decisions and recovery**
- A stopped action says why it stopped and who can continue it. A declined offering is not asked
  about again.
- Moving a note to the archive, and running a workflow, recover safely if the app stops part way.
- A paid call that was cut off stays on the books until a person settles it with evidence
  (`librarian spend-recovery`).
- Staged items say what approving and accepting will each do.

**Interface**
- Search results stay with the search that asked for them.

**Install**
- Three parsing packages for JavaScript and TypeScript are now required. Run `Setup.bat` or
  `pip install` again after updating.

## 3.0.2 (18 December 2026)

- Folder cards that a survey has retired no longer hold up the clean-up of old folder cards. They
  count as kept history, with the reason shown.

## 3.0.1 (18 December 2026)

- Accepting a folder checks only the folders its decision affects. Before, one changed or missing
  folder anywhere could block every decision.
- A survey recognises a folder that is also reachable under another path, such as a junction. It
  refreshes the existing cards instead of filing a second set.

## 3.0.0 (17 December 2026)

The first version 3. Its main parts:

- **Work tickets:** durable research and coding assignments with a budget, an approved plan, tests
  and a separate reviewer.
- **More roles:** an Oracle that judges drafted claims independently, and a Doctor that repairs held
  or failed work.
- **Services:** OCR, read aloud, speech recognition and embeddings each have their own model
  setting, listed prices and spending limit.
- **Folders:** connect folders you already have, review what each one is, and search them where they
  are.
- **Checks:** `check_quote`, comparison with the original PDF pages, and one shape of receipt for
  every paid call.
- **Plugins:** a contract and version check between the Core and Geo-Grapher, with one Geo-Grapher
  instance per library.
- **Sharing:** read-only grants, so one library can use another's reviewed sources on the same
  computer.
- **Build identity:** the app, the command line and the MCP server all say exactly which build they
  run.

None of these releases was signed.
