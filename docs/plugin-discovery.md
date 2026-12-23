# Plugins: how the Core finds them and what it checks

The plugin contract is in `src/resource_librarian/plugin_contract.py`.

## The rule

A plugin is something the Core runs or serves, but whose code lives in its own repository.
The Core owns the library, the API keys, the spend ceiling and the access rules. A plugin
reaches them only through the Core's routes and tools. A plugin never adds its own schema
to a normal library: an expansion pack is active only in a library whose `library_type`
names it (`/api/library/mode`, `.librarian/library-mode.json`).

| Plugin | Kind | Repository | How the Core finds it |
|---|---|---|---|
| Geo-Grapher | `sidecar` (one service per library) | [Geo_Grapher](https://github.com/Jake36999/Geo_Grapher) | the library's `.librarian/geographer.json` names the pinned wheel's command; the Core starts `serve-graphs` when the library opens |
| Digital Studio | `library_mode` expansion | a separate project, not published | the Studio's own MCP server (`video-pipeline`) calls the Core's media, review and TTS routes; the Core does not load Studio code |

## The handshake

1. **Core contract.** `core_contract()` advertises the contract version (`"1"`), the Core
   version, the protocol version, plugin kinds, the five degraded states (`healthy`,
   `absent`, `unavailable`, `incompatible`, `interrupted`) and Core capabilities.
2. **Plugin manifest.** A plugin answers with `plugin_id`, `plugin_version`, `kind`,
   `contract_version`, `core_version_range` (for example `">=3.0.0,<4.0.0"`),
   `library_types` and `capabilities`.
3. **Evaluation.** `evaluate_handshake(manifest, library_type=...)` returns `ok`, `state`,
   `active_for_library` and a reason. A wrong contract version or a Core version outside
   the range is `incompatible`.

**The Core observes; it does not take a plugin's word for its state.**
- Geo-Grapher: once its service reports ready, the Core calls `GET /api/contract` with the
  per-library token and evaluates the manifest (`GeoService._probe_contract`). The Geo
  MCP endpoint is handed to the library's agents only after that probe, and never when the
  contract is incompatible. A Geo-Grapher built before the contract route (0.2.0) is
  reported `unverified` and keeps working.
- Folder review calls the Geo-Grapher CLI with the wheel version pinned in
  `.librarian/geographer.json` (`wheel_version`). The Core accepts any pin in
  `GEOGRAPHER_WHEEL_RANGE` (`>=0.2.0,<0.4.0`, the facts/apply protocol of 0.2.0) and
  still refuses a runtime that reports a different version than its pin.
- `/api/meta` → `plugins.geo-grapher` shows what the Core observed: `state`,
  `plugin_version`, `contract_state`, `contract_reason` and `capabilities`.
- `POST /api/plugins/handshake` answers for `geo-grapher` from that observation
  (`observed: true`) whatever the request body says. For any other plugin it evaluates the
  manifest sent and marks the answer `observed: false`.
- `geographer contract` prints the same manifest without starting a service, so an install
  can be checked before a library uses it.

## Digital Studio

What stays in Core, because it extends the Librarian's own architecture:
- the media client, routes and service pack (`media_client.py`, `service_adapters.py`,
  `service_routes.py`, `standard/service_expectations/core.json`), `media_router.py`,
  `review_router.py`, `tts.py` and `stt.py`; every spend is reserved against the library
  ceiling and receipted;
- the generic project media route `GET /api/project/media` (images, video, audio from an
  attached project folder, with byte ranges; `media_view.py`).

What belongs to the Studio and is not part of the Core: its own pages, its episode and track
routes, the video pipeline and its profile. The Studio is a separate project that is not
published.

The Studio finds this repository through `LIBRARIAN_REPO_ROOT` (the folder that contains
`src/resource_librarian`).

## A read-only connection between two local libraries

A consumer library can use a separate research library's accepted Gold and Silver sources through the existing MCP client. Both libraries need their own running Core on the same host. The research library's person creates a Gold/Silver read-only grant and gives its token to the consumer operator; store that token in an environment variable available to the consumer Core, rather than in the MCP configuration or command line.

Configure a local MCP server for the consumer with the installed `resource-librarian` executable and arguments `--vault`, the research library path, `mcp`, `--tier`, `consult_readonly`. Set the server environment entry `LIBRARIAN_GRANT_TOKEN` to a reference such as `${RESEARCH_LIBRARY_GRANT}`. The exact server definition must be accepted by a person and enabled for the consumer library. The normal per-tool permission controls still apply. The Core resolves the research library's running local Core and sends the grant token to it; it does not open the research library's index or writer directly.

The connection exposes only the grant's read-only tools. Research-phase offers are also subject to the configured tool caps and may not include every tool. Results arrive as untrusted external data, with the server and tool identified. Revocation and expiry are enforced by the research Core on later calls. This mechanism is a same-host connection, not a remote-host transport; it does not grant access to staged, Bronze or internal library content.
