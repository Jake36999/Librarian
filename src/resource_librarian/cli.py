"""The command line: Core management commands plus one subcommand per registered tool.

Tool subcommands are generated from the registry, so the CLI can never offer
less than the MCP server or the chat (V1's research pass left the MCP surface
because the CLI reached further). Output is JSON by default, because the CLI is
as much an agent's surface as a person's; `--text` gives a readable summary for
the commands that have one.

The explicit local spend-recovery command is a person-only management surface.
It is defined separately from the registry and never enters the MCP tool set.
"""
from __future__ import annotations

import argparse
import json
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

from . import tools  # noqa: F401  (registers the tools)
from .coordination import LeaseHeldError, VaultCoordinator, VaultWriter
from .index import IndexService
from . import connection, process_identity
from .checkpoints import CheckpointStore
from .init import init
from .registry import REGISTRY, TIERS, Context, _json_type
from .rules import Refusal
from .vault import Vault


def _vault_or_none(path: str | None) -> Vault | None:
    try:
        return Vault.find(path)
    except Refusal:
        return None


def _call_active_core(vault: Vault, tool: str, arguments: dict[str, Any],
                      session: str | None = None) -> tuple[bool, dict[str, Any]]:
    """Route a CLI action through the active Core when it published one.

    The vault lease contains diagnostic information only, so it cannot safely
    be used as a connection channel.  The per-user connection record is
    owner-protected and still gets the normal loopback/token checks here.  A
    record that exists but cannot be contacted is deliberately *not* a reason
    to fall back to a direct writer: doing that would reintroduce the exact
    two-writer race the coordinator prevents.
    """
    record = connection.load(vault.root)
    if record is None:
        return False, {}
    pid = int(record.get("pid") or 0)
    if not process_identity.is_alive(pid, record.get("process_start")):
        # Only remove the exact record we just found; a new Core cannot lose
        # its discovery data in the tiny race between this check and cleanup.
        connection.remove(vault.root, pid=pid, token=str(record.get("token") or ""))
        return False, {}
    url = str(record.get("url") or "").rstrip("/")
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme != "http" or parsed.hostname not in ("127.0.0.1", "::1", "localhost"):
        return True, {"error": "active_core_unavailable",
                      "detail": "the protected active-Core record is not a loopback URL; refusing to proxy"}
    endpoint = url + "/api/tool/" + urllib.parse.quote(tool, safe="")
    payload = json.dumps({"arguments": arguments, "session": session or ""}).encode("utf-8")
    request = urllib.request.Request(endpoint, data=payload, method="POST",
                                     headers={"Content-Type": "application/json",
                                              "X-Librarian-Token": str(record.get("token") or ""),
                                              "Origin": url})
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            data = json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        try:
            data = json.loads(exc.read().decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            data = {"error": "active_core_error", "detail": str(exc)}
    except (OSError, ValueError) as exc:
        data = {"error": "active_core_unavailable",
                "detail": f"could not reach the recorded active Core: {exc}"}
    return True, data if isinstance(data, dict) else {"result": data}


def _call_active_core_recovery(vault: Vault, body: dict[str, Any]) -> tuple[bool, dict[str, Any]]:
    """Use the protected owner-only admin route when the library's Core is already serving."""
    record = connection.load(vault.root)
    if record is None:
        return False, {}
    pid = int(record.get("pid") or 0)
    token = str(record.get("token") or "")
    if not process_identity.is_alive(pid, record.get("process_start")):
        connection.remove(vault.root, pid=pid, token=token)
        return False, {}
    url = str(record.get("url") or "").rstrip("/")
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme != "http" or parsed.hostname not in ("127.0.0.1", "::1", "localhost"):
        return True, {"error": "active_core_unavailable", "detail": "refusing a non-loopback Core record"}
    request = urllib.request.Request(
        url + "/api/admin/spend-recovery", data=json.dumps(body).encode("utf-8"), method="POST",
        headers={"Content-Type": "application/json", "X-Librarian-Token": token, "Origin": url},
    )
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            data = json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        try:
            data = json.loads(exc.read().decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            data = {"error": "active_core_error", "detail": str(exc)}
    except (OSError, ValueError) as exc:
        data = {"error": "active_core_unavailable", "detail": f"could not reach active Core: {exc}"}
    return True, data if isinstance(data, dict) else {"result": data}


def _add_tool_parsers(sub: argparse._SubParsersAction) -> None:
    for spec in sorted(REGISTRY.for_tier("curate"), key=lambda s: s.name):
        p = sub.add_parser(spec.name, help=spec.card.purpose,
                           description=spec.description())
        hints = spec.hints()
        for param in spec.parameters():
            schema = _json_type(hints.get(param.name, str))
            required = param.default is param.empty
            flag = f"--{param.name.replace('_', '-')}"
            if isinstance(schema.get("anyOf"), list):
                p.add_argument(flag, dest=param.name, type=_union_cli_value(schema), required=required)
            elif schema["type"] == "boolean":
                p.add_argument(flag, dest=param.name, action="store_true")
            elif schema["type"] == "array":
                p.add_argument(flag, dest=param.name, nargs="*", required=required)
            elif schema["type"] == "object":
                p.add_argument(flag, dest=param.name, type=json.loads, required=required,
                               help="JSON object")
            else:
                p.add_argument(flag, dest=param.name, required=required,
                               choices=schema.get("enum"))
        p.set_defaults(tool=spec.name)


def _union_cli_value(schema: dict[str, Any]):
    """Parse JSON-shaped union arguments without forcing plain strings into JSON."""
    allowed = {str(item.get("type")) for item in schema.get("anyOf", []) if isinstance(item, dict)}
    def parse(value: str):
        try:
            parsed = json.loads(value)
        except (TypeError, ValueError):
            return value
        actual = ("null" if parsed is None else "object" if isinstance(parsed, dict) else
                  "array" if isinstance(parsed, list) else "boolean" if isinstance(parsed, bool) else
                  "integer" if isinstance(parsed, int) else "number" if isinstance(parsed, float) else
                  "string")
        return parsed if actual in allowed else value
    return parse


class _VersionAction(argparse.Action):
    """``--version``: the build identity line, computed only when asked (it may run git)."""

    def __init__(self, option_strings, dest=argparse.SUPPRESS, default=argparse.SUPPRESS, help=None):
        super().__init__(option_strings=option_strings, dest=dest, default=default, nargs=0, help=help)

    def __call__(self, parser, namespace, values, option_string=None):
        from .build_identity import describe
        print(describe())                       # stdout, as argparse's own version action
        parser.exit()


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="resource-librarian",
        description="Librarian: a research library for a vault of sources someone "
                    "has actually read.")
    parser.add_argument("--version", action=_VersionAction,
                        help="show the version, commit and tree this code was built from")
    parser.add_argument("--vault", help="the vault to use (default: the one containing "
                                        "the current directory)")
    parser.add_argument("--session", help="run the tool inside this session (its phase "
                                          "gates writes and its envelope comes back)")
    parser.add_argument("--tier", default="curate", choices=TIERS,
                        help="the tier to run tools at (default: curate, a person at "
                             "their own terminal)")
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("init", help="create a vault in a folder")
    p.add_argument("folder")
    p.add_argument("--name", default="")
    p.add_argument("--profile", default="",
                   help="specialise the new library for its domain: a standard profile "
                        "(software-systems, course, history) or a profile file")

    p = sub.add_parser("survey", help="survey a folder before creating, adopting or attaching "
                                      "a library there (reads only; changes nothing)")
    p.add_argument("folder")

    p = sub.add_parser("adopt", help="make a library of a folder that already holds documents: "
                                     "prints the plan; --fingerprint applies it")
    p.add_argument("folder")
    p.add_argument("--fingerprint", default="",
                   help="apply the plan only while the folder's survey fingerprint is this one")
    p.add_argument("--name", default="")
    p.add_argument("--exclude", action="append", default=[],
                   help="a folder (relative to the root) not to treat as documents")

    p = sub.add_parser("attach", help="attach a folder read-only to the library (--vault): "
                                      "prints the plan; --fingerprint applies it")
    p.add_argument("folder")
    p.add_argument("--fingerprint", default="")

    p = sub.add_parser("detach", help="detach a recorded read-only content root (--vault): "
                                     "prints the plan; --fingerprint applies it offline")
    p.add_argument("folder", help="exact path recorded in the content-root manifest")
    p.add_argument("--fingerprint", default="")

    p = sub.add_parser("folder-prune", help="preview unreviewed legacy folder-card quarantine")
    mode = p.add_mutually_exclusive_group()
    mode.add_argument("--fingerprint", help="apply the exact preview with Core stopped")
    mode.add_argument("--restore", metavar="JOURNAL", help="restore files from a folder-prune journal")

    p = sub.add_parser("geo-runtime", help="preview an installed Geo runtime for this library")
    p.add_argument("executable")
    p.add_argument("--python-module", action="store_true", help="use the executable's geographer module")
    p.add_argument("--fingerprint", help="apply the reviewed compatible runtime with Core stopped")

    p = sub.add_parser("mcp", help="serve the tools over MCP on stdio (needs the `mcp` extra)")
    p.add_argument("--tier", dest="mcp_tier", default="consult",
                   choices=(*TIERS, "consult_readonly"),
                   help="the tier every client of this server runs at (default: consult, "
                        "a Reader; consult_readonly enforces read-only grant scope; "
                        "the Cowork plugin launches at contribute)")
    p.add_argument("--grant-token", default="",
                   help="optional per-grant bearer token (or LIBRARIAN_GRANT_TOKEN) for Gold/Silver read-only access")

    p = sub.add_parser("app", help="serve the interface and its local API on 127.0.0.1")
    p.add_argument("--port", type=int, default=8323, help="0 picks a free port")
    p.add_argument("--open", action="store_true", help="open it in the browser")
    p.add_argument("--pick", action="store_true",
                   help="start at the library picker, whatever library is near (the "
                        "desktop shortcut's way in)")
    p.add_argument("--takeover", action="store_true",
                   help="explicitly replace stale diagnostic lease metadata after verifying its Core stopped")

    p = sub.add_parser("host", help="explicitly manage the per-user Librarian Host Core")
    p.add_argument("action", choices=("start", "status", "doctor", "restart", "stop", "quit"))
    p.add_argument("--vault", dest="host_vault", default="", help="vault for start/restart")
    p.add_argument("--open", action="store_true", help="open the Core after starting it")
    p.add_argument("--force", action="store_true",
                   help="explicitly Quit despite active Core work (never implied by closing a client)")

    pm = sub.add_parser("media", help="route DeepInfra video/music/TTS/video-processing calls through active Core")
    msub = pm.add_subparsers(dest="media_action", required=True)
    pm_list = msub.add_parser("models", help="list reviewed DeepInfra media contracts and spend headroom")
    pm_list.add_argument("--service", default="", help="filter by tts, music, video, or video_processing")
    pm_est = msub.add_parser("estimate", help="dry-run contract validation and cost estimate")
    pm_est.add_argument("--service", required=True)
    pm_est.add_argument("--model", required=True)
    pm_est.add_argument("--params", default="{}", type=json.loads, help="JSON object of model params")
    pm_est.add_argument("--files", default="{}", type=json.loads, help="JSON object of multipart file paths")
    pm_inv = msub.add_parser("invoke", help="execute one media generation call through Core")
    pm_inv.add_argument("--service", required=True)
    pm_inv.add_argument("--model", required=True)
    pm_inv.add_argument("--params", default="{}", type=json.loads, help="JSON object of model params")
    pm_inv.add_argument("--files", default="{}", type=json.loads, help="JSON object of multipart file paths")
    pm_inv.add_argument("--output-dir", required=True)
    pm_inv.add_argument("--filename-stem", default="")
    pm_inv.add_argument("--max-cost-usd", type=float, default=None)
    pm_inv.add_argument("--request-id", default="",
                        help="stable logical request ID to reuse when reconciling an uncertain call")

    recovery = sub.add_parser(
        "spend-recovery",
        help="person-only discovery and reconciliation of interrupted paid-operation reservations",
        description=("Person-only local financial administration. This command is not an agent or MCP tool. "
                     "Evidence and outcomes are recorded by the existing reservation owner."),
    )
    recovery_sub = recovery.add_subparsers(dest="recovery_action", required=True)
    recovery_sub.add_parser("list", help="list durable Core, TTS and media reservation identities")
    resolve = recovery_sub.add_parser("resolve", help="record an evidence-backed person outcome")
    resolve.add_argument("--owner", required=True, choices=("core", "tts", "media"))
    resolve.add_argument("--reservation-id", required=True)
    resolve.add_argument("--outcome", required=True, choices=("charged", "not_sent", "unknown"))
    resolve.add_argument("--cost-usd", type=float, default=None,
                         help="actual cost required for a charged outcome")
    resolve.add_argument("--evidence", required=True,
                         help="person's provider receipt or explicit observation; up to 4000 characters")

    sub.add_parser("identity", help="the build identity record (version, commit, tree, UI "
                                    "asset hashes, dirty flag) and any tool that failed to load")

    _add_tool_parsers(sub)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if tools.IMPORT_ERRORS:
        print("some tools failed to load and are unavailable: "
              + "; ".join(f"{name}: {err}" for name, err in sorted(tools.IMPORT_ERRORS.items())),
              file=sys.stderr)
    try:
        if args.command == "identity":
            from .build_identity import identity
            _emit({**identity(), "tool_import_errors": dict(tools.IMPORT_ERRORS)})
            return 0
        if args.command == "spend-recovery":
            from .financial_recovery import list_recoveries, resolve
            vault = Vault.find(args.vault)
            if args.tier != "curate":
                raise Refusal("PERSON_ONLY", "spend recovery requires the person's curate terminal context")
            ctx = Context(tier="curate", vault=vault,
                          extras={"caller": "cli", "caller_kind": "person",
                                  "authenticated_principal": "local-person"})
            request_body = ({"action": "list"} if args.recovery_action == "list" else {
                "action": "resolve", "owner": args.owner,
                "reservation_id": args.reservation_id, "outcome": args.outcome,
                "evidence": args.evidence, "cost_usd": args.cost_usd,
            })
            proxied, result = _call_active_core_recovery(vault, request_body)
            if proxied:
                _emit(result)
                return 1 if "error" in result else 0
            try:
                with VaultCoordinator(vault):
                    result = (list_recoveries(ctx) if args.recovery_action == "list" else
                              resolve(ctx, args.owner, args.reservation_id, args.outcome,
                                      args.evidence, args.cost_usd))
            except LeaseHeldError:
                _emit({"error": "vault_in_use",
                       "detail": "close the active Core before local spend recovery"})
                return 2
            except Exception as exc:  # preserve the reconciliation identity in a terminal result
                from . import media_router, tts, usage_log
                from .financial_recovery import FinancialRecoveryError
                if isinstance(exc, FinancialRecoveryError):
                    _emit({"error": "financial_recovery_invalid", "detail": str(exc)})
                elif isinstance(exc, usage_log.ReservationDurabilityUncertain):
                    _emit({"error": exc.code, "effect_uncertain": True,
                           "reservation_id": exc.reservation_id,
                           "transition": exc.transition, "retryable": False})
                elif isinstance(exc, usage_log.ReservationTransitionConflict):
                    _emit({"error": exc.code, "effect_uncertain": False,
                           "reservation_id": exc.reservation_id,
                           "transition": exc.transition,
                           "recorded_transition": exc.recorded_transition, "retryable": False})
                elif isinstance(exc, media_router.MediaOutcomeUncertain):
                    _emit({"error": exc.code, "effect_uncertain": exc.effect_uncertain,
                           "reservation_id": exc.reservation_id,
                           "transition": exc.transition, "retryable": False})
                elif isinstance(exc, media_router.MediaTransitionConflict):
                    _emit({"error": exc.code, "effect_uncertain": False,
                           "reservation_id": exc.reservation_id,
                           "transition": exc.transition,
                           "recorded_transition": exc.recorded_transition, "retryable": False})
                elif isinstance(exc, tts.TtsOutcomeUncertain):
                    _emit({"error": exc.code, "effect_uncertain": exc.effect_uncertain,
                           "reservation_id": exc.reservation_id,
                           "transition": exc.transition, "retryable": False})
                elif isinstance(exc, (OSError, ValueError, TypeError, KeyError,
                                      tts.TtsError, media_router.MediaRouterError)):
                    _emit({"error": "financial_recovery", "detail": str(exc)})
                else:
                    raise
                return 1
            _emit(result)
            return 0
        if args.command == "init":
            try:
                report = init(args.folder, args.name, args.profile)
            except ValueError as exc:                    # a profile that won't parse or load
                _emit({"error": "profile", "detail": str(exc)})
                return 1
            _emit(report.to_dict())
            return 0
        if args.command == "survey":
            from .deploy_survey import survey
            _emit(survey(args.folder).to_dict())
            return 0
        if args.command == "adopt":
            from . import content_roots
            if args.fingerprint:
                _emit(content_roots.apply_adopt(args.folder, args.fingerprint, name=args.name,
                                                excludes=args.exclude))
            else:
                _emit(content_roots.plan_adopt(args.folder, name=args.name,
                                               excludes=args.exclude))
            return 0
        if args.command == "attach":
            from . import content_roots
            vault = Vault.find(args.vault)
            _emit(content_roots.apply_attach(vault, args.folder, args.fingerprint)
                  if args.fingerprint else content_roots.plan_attach(vault, args.folder))
            return 0
        if args.command == "detach":
            from . import content_roots
            vault = Vault.find(args.vault)
            _emit(content_roots.apply_detach(vault, args.folder, args.fingerprint)
                  if args.fingerprint else content_roots.plan_detach(vault, args.folder))
            return 0
        if args.command == "folder-prune":
            from .folder_review import FolderReview
            vault = Vault.find(args.vault)
            review = FolderReview(vault)
            try:
                if args.fingerprint is None and args.restore is None:
                    _emit(review.prune_legacy_noise())
                else:
                    if args.fingerprint == "":
                        raise ValueError("folder-prune requires the preview fingerprint")
                    with VaultCoordinator(vault):
                        result = (review.restore_legacy_noise(args.restore) if args.restore is not None
                                  else review.prune_legacy_noise(dry_run=False, fingerprint=args.fingerprint))
                    _emit(result)
            except LeaseHeldError as exc:
                raise Refusal("VAULT_IN_USE", "stop the serving Core before applying folder-prune") from exc
            except (OSError, ValueError, TypeError, KeyError) as exc:
                _emit({"error": "folder_prune", "detail": str(exc)})
                return 2
            return 0
        if args.command == "geo-runtime":
            from . import geo_service
            vault = Vault.find(args.vault)
            options = {"python_module": args.python_module}
            try:
                result = (geo_service.plan_runtime(vault, args.executable, **options)
                          if args.fingerprint is None else
                          geo_service.apply_runtime(vault, args.executable, args.fingerprint, **options))
            except (OSError, ValueError) as exc:
                _emit({"error": "geo_runtime", "detail": str(exc)})
                return 2
            _emit(result)
            return 0
        if args.command == "mcp":
            try:
                from .mcp_server import serve
            except ImportError as exc:
                print(f"the MCP server needs the `mcp` extra: pip install "
                      f"'resource-librarian[mcp]' ({exc})", file=sys.stderr)
                return 1
            return serve(args.vault, args.mcp_tier, grant_token=args.grant_token)
        if args.command == "app":
            from .app import serve as serve_app
            if args.pick:
                from .library_picker import serve_picker
                return serve_picker(args.port, args.open)
            return serve_app(args.vault, args.port, open_browser=args.open, takeover=args.takeover)
        if args.command == "host":
            from .host import HostManager
            manager = HostManager()
            try:
                if args.action == "status":
                    _emit(manager.status())
                elif args.action == "doctor":
                    from . import doctor
                    state = manager.status()
                    _emit({"host": state, "doctor": [check.to_dict() for check in doctor.checks()]})
                elif args.action == "start":
                    _emit(manager.start(args.host_vault or args.vault or str(Path.cwd()), open_browser=args.open))
                elif args.action == "restart":
                    _emit(manager.restart(args.host_vault or args.vault, open_browser=args.open))
                else:  # stop/quit are both explicit lifecycle actions for this small companion
                    _emit(manager.stop(args.host_vault or args.vault or "", force=bool(args.force)))
                return 0
            except (RuntimeError, ValueError) as exc:
                _emit({"error": "host", "detail": str(exc)})
                return 1
        if args.command == "media":
            from . import media_client
            vault = Vault.find(args.vault)
            try:
                if args.media_action == "models":
                    _emit(media_client.list_models(vault.root, service=args.service))
                elif args.media_action == "estimate":
                    if not isinstance(args.params, dict) or not isinstance(args.files, dict):
                        _emit({"error": "invalid_args", "detail": "--params and --files must be JSON objects"})
                        return 1
                    _emit(media_client.estimate(vault.root, service=args.service, model=args.model,
                                                params=args.params, files=args.files or None))
                else:
                    if not isinstance(args.params, dict) or not isinstance(args.files, dict):
                        _emit({"error": "invalid_args", "detail": "--params and --files must be JSON objects"})
                        return 1
                    _emit(media_client.invoke(vault.root, service=args.service, model=args.model,
                                              params=args.params, files=args.files or None,
                                              output_dir=args.output_dir,
                                              filename_stem=args.filename_stem,
                                              max_cost_usd=args.max_cost_usd,
                                              request_id=args.request_id))
                return 0
            except media_client.MediaClientError as exc:
                result = {"error": exc.code, "detail": str(exc)}
                if exc.effect_uncertain is not None or exc.reservation_id:
                    result.update(reservation_id=exc.reservation_id,
                                  transition=exc.transition, retryable=exc.retryable)
                    if exc.effect_uncertain is not None:
                        result["effect_uncertain"] = exc.effect_uncertain
                    if exc.recorded_transition:
                        result["recorded_transition"] = exc.recorded_transition
                _emit(result)
                return 2 if exc.code == "CORE_REQUIRED" else 1
    except Refusal as refusal:
        _emit({"error": "refused", **refusal.to_dict()})
        return 2

    spec = REGISTRY.get(args.tool)
    arguments = {p.name: getattr(args, p.name) for p in spec.parameters()
                 if getattr(args, p.name, None) is not None}
    vault = _vault_or_none(args.vault)
    # A terminal command is an explicit person action.  This matters for the
    # deliberately person-only controls such as selecting a ranking policy or
    # starting a source workbench engagement; an agent/MCP call cannot claim
    # that authority merely by requesting the curate tier.
    ctx = Context(tier=args.tier, vault=vault, session=args.session,
                  extras={"caller": "cli", "caller_kind": "person"})
    if vault is not None:
        proxied, result = _call_active_core(vault, spec.name, arguments, args.session)
        if proxied:
            _emit(result)
            return 2 if result.get("error") == "refused" else (1 if "error" in result else 0)
    coordinator = None
    writer = None
    index_service = None
    if vault is not None:
        # A direct CLI invocation is a short-lived Core authority.  It takes
        # the same lease even for index-backed reads, so it never opens the
        # vault SQLite file beside an undiscoverable mutable Core.  If an
        # active Core published its protected connection record, the earlier
        # proxy path is used instead.
        coordinator = VaultCoordinator(vault)
        try:
            coordinator.acquire()
            index_service = IndexService(vault)
            ctx.extras["index_service"] = index_service
            ctx.extras["index_access"] = "core"
            ctx.extras["checkpoints"] = CheckpointStore(vault)
            if spec.effect != "read":
                writer = VaultWriter(vault)
                ctx.extras["vault_writer"] = writer
        except LeaseHeldError as exc:
            # A Core can exist while its discovery record is unavailable (for
            # example because a user profile ACL could not be protected).
            # Refuse rather than writing beside it.
            _emit({"error": "vault_in_use", "detail": str(exc),
                   "next": "use the active Core or stop it before a direct write"})
            return 2
        except Exception:
            # Setup failed before the normal call/finally below was entered.
            # Do not leave a diagnostic lease behind merely because SQLite or
            # a local config path could not initialise.
            coordinator.release()
            raise
    try:
        result = REGISTRY.call(spec.name, arguments, ctx)
    finally:
        if writer is not None:
            writer.close()
        if index_service is not None:
            index_service.close()
        if coordinator is not None:
            coordinator.release()
    _emit(result)
    return 2 if result.get("error") == "refused" else (1 if "error" in result else 0)


def _emit(payload: Any) -> None:
    json.dump(payload, sys.stdout, indent=1, ensure_ascii=False, default=str)
    sys.stdout.write("\n")


if __name__ == "__main__":                                  # pragma: no cover
    raise SystemExit(main())
