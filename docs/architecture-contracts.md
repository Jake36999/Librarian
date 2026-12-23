# Architecture contracts

Five contracts that cut across the code. They are additive and test-protected. There is no shared scheduler and
no orchestration rewrite: each dispatch owner keeps its own loop and ledger, and agrees on
the record it writes.

| # | Contract | Status | Where | Tests |
|---|---|---|---|---|
| 1 | Build identity | Implemented | `build_identity.py`; `/api/meta` `build_info` (with `tool_import_errors`); `librarian --version`, `librarian identity`; MCP instructions `Build: ...`; `scripts/write_build_info.py` records `dirty` | `test_build_identity.py` |
| 2 | Capability-offer trace | Implemented (bounded) | `BundleSelection.offer_trace()`; persisted per call as `offer` in the usage ledger (`usage_log._bounded_offer`, at most 80 names); each tool call's `callable`/`result` state (`ok`, `error`, `refused` with its code) in `offer-results-*.jsonl` beside the ledger, joined back in order as `results`; `GET /api/diagnostics/offer?session=&limit=` | `test_invocation_receipts.py`, `test_external_bundles.py`, `test_loop.py` |
| 3 | Unified invocation receipt | Implemented | `usage_log.invocation_receipt()` (receipt, session, attempt and parent task ids, route fingerprint, reservation, cancellation, delivery certainty, cost units, estimated/actual USD, bounded error envelope, review outcome); written into its own ledger row by each owner: invocation runtime, work service, direct callers (embed, STT), media router, review router, TTS. `session_totals` and `budget_details` read all three ledgers | `test_invocation_receipts.py`, `test_spend_integrity.py` |
| 4 | Context manifest | Implemented for source reads | `work_context.page_fields`: `offset`, `next_offset`, `total_chars`, `truncated`, `omission`, `revision`, `original_sha256`, `dirty` on `read_project`, `read_source_file` and work-ticket contexts; contexts carry `dirty_state` | `test_read_project_boundary.py`, `test_work_context_provenance.py`, `test_work_dirty_base.py` |
| 5 | Plugin handshake | Implemented for Geo-Grapher | `plugin_contract.py`; `GeoService._probe_contract`; Geo `GET /api/contract`, `geographer contract` | `test_geo_service.py`, `test_plugin_contract_and_grants.py`; Geo `tests/test_plugin_contract.py` |

## Known limits

- **Offer trace:** call states are recorded for calls made from a compact offer inside a
  session; a call that opens the session has none to attach to. A state whose tool name does
  not match the next called name is left out, not guessed.
- **Review outcome:** a receipt says whether a review call returned a reply
  (`returned`/`no_verdict`). Claim verdicts stay with the Core-private offering receipt.
- **Receipt session attribution:** media and TTS rows count toward a session only when the
  caller passes one; the app's own TTS chunks do not carry a session.
- **STT:** two entry points (`stt.py` for capture, `review_router` for review) write to two
  ledgers. They share one price source, the service pack.
- **Untagged historic spend:** media and TTS rows written before library tags existed count
  against every library's ceiling; status reports them as `shared_untagged_usd`. An
  attribution record was not built.
- **Exact tokenizer counts:** estimates use `token_estimate.py` (3 characters per token,
  25% tool-schema headroom) everywhere; provider tokenizers are not used.
- **OS-level tool sandboxing:** only import-path isolation is proven.
- **Studio extension:** the Core can check a manifest for `studio` libraries with the same
  `plugin_contract.py` range check Geo-Grapher uses (`test_plugin_contract_and_grants.py`).
  It does not yet probe an installed Studio.
