"""Vectors: an optional fourth ranking, cached by content hash.

Off by default. The M0 embeddings spike decides which model, if any, earns
its place (a vector side weaker than lexical pulls fusion *down*), so the
setting is explicit:

    [search]
    vectors = "model2vec:minishlab/potion-base-8M"

**Cost follows the change.** A vector is stored against the chunk's content
hash and the model name. A note re-indexed with unchanged sections re-embeds
nothing; a moved or renamed note keeps its vectors; only new text is embedded.
`sync()` finds exactly the hashes with no vector for this model.

**Deterministic and on the read path.** An embedding model is allowed where a
generative model is not (`READS_NEVER_CALL_A_GENERATIVE_MODEL`): it maps text
to numbers and cannot invent a result.

**Brute force.** Cosine over every chunk is milliseconds up to ~100k chunks;
an approximate index is added only when a measurement asks for one.

Encoders:
- `model2vec:<id>`: static embeddings, pure numpy (the default candidate);
- `fastembed:<id>`: ONNX models, higher quality, heavier;
- `api:<provider>:<id>`: a hosted OpenAI-compatible `/embeddings` model (slot 6, R17);
- `hash:<dim>`: hashed bag of words, needs no download. For tests and as a
  plumbing check only; it is not a semantic model.

**Slot 6 (R17, 2026-09-30).** The model is the library's choice, `[services] embeddings`
(`model2vec:<id>`, or `<provider>:<id>` for a hosted one); the older `[search] vectors` is
still read when that is empty. A hosted model costs money per token, so nothing is embedded
with it until a person starts it (`embed_index`); after that, new text is embedded as it
arrives. Vectors join the ranking only for the intents in `[search] vector_intents`, which a
person sets after `evaluate(compare_vectors=true)` shows where they help.
"""
from __future__ import annotations

import hashlib
import json
import re
import secrets
import urllib.error
import urllib.request
import zlib
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any, Callable, Sequence

from .index import Index
from .service_adapters import ServiceContractError, embedding_input, embedding_namespace
from . import service_routes
from .providers import ProviderError

LOCAL_KINDS = ("model2vec", "fastembed", "hash")
API_BATCH = 64

BATCH = 256
TOKEN = re.compile(r"[a-z0-9][a-z0-9_\-]+")
HOSTED_WORKSPACE_SCOPE = ("NOT EXISTS (SELECT 1 FROM chunk blocked JOIN note bn ON bn.path=blocked.path "
                          "WHERE blocked.hash=c.hash AND bn.shape='workspace_document')")
_PERSON_REEMBED_ID: ContextVar[str] = ContextVar("resource_librarian_person_reembed_id", default="")


@contextmanager
def person_authorized_reembedding():
    """Mark one existing person-started `embed_index` operation as a new paid attempt.

    This does not override an open or unknown reservation. It only permits a new attempt
    after the caller explicitly starts a re-embed whose prior attempt was already charged.
    """
    token = _PERSON_REEMBED_ID.set(secrets.token_hex(12))
    try:
        yield
    finally:
        _PERSON_REEMBED_ID.reset(token)


class EncoderUnavailable(RuntimeError):
    pass


class EmbeddingOutcomeUncertain(EncoderUnavailable):
    """A hosted embedding dispatch may be charged and must not be retried blindly."""

    code = "embedding_outcome_uncertain"

    def __init__(self, reservation_id: str, transition: str = "dispatch") -> None:
        self.reservation_id = str(reservation_id or "")
        self.transition = str(transition or "dispatch")
        self.effect_uncertain = True
        self.retryable = False
        super().__init__(
            f"embedding {self.transition} is unconfirmed"
            + (f" for reservation {self.reservation_id}" if self.reservation_id else "")
            + "; reconcile before retrying"
        )


def load_encoder(spec: str, *, vault=None) -> tuple[str, Callable[[list[str]], Any]]:
    """`kind:model` -> (model name as stored, encode function)."""
    kind, _, model = spec.partition(":")
    try:
        import numpy as np
    except ImportError as exc:
        raise EncoderUnavailable("numpy is not installed") from exc
    if kind == "hash":
        dim = int(model or 256)

        def encode(texts: list[str]):
            out = np.zeros((len(texts), dim), dtype="float32")
            for row, text in enumerate(texts):
                for token in TOKEN.findall(text.lower()):
                    out[row, zlib.crc32(token.encode()) % dim] += 1.0
            return out
        return f"hash:{dim}", encode
    if kind == "model2vec":
        try:
            from model2vec import StaticModel
            loaded = StaticModel.from_pretrained(model)
        except Exception as exc:                            # noqa: BLE001
            raise EncoderUnavailable(f"model2vec {model}: {type(exc).__name__}: {exc}") from exc
        return spec, lambda texts: np.asarray(loaded.encode(list(texts)), dtype="float32")
    if kind == "fastembed":
        try:
            from fastembed import TextEmbedding
            loaded = TextEmbedding(model_name=model)
        except Exception as exc:                            # noqa: BLE001
            raise EncoderUnavailable(f"fastembed {model}: {type(exc).__name__}: {exc}") from exc
        return spec, lambda texts: np.asarray(list(loaded.embed(list(texts))), dtype="float32")
    if kind == "api":
        # Preserve this public helper for callers outside VectorSearch, while
        # still applying the reviewed *document* representation.  The search
        # path below uses load_embedding_encoders() to obtain its distinct
        # query encoder as well.
        _, document_encode, _, _ = load_embedding_encoders(spec, vault=vault)
        return spec, document_encode
    raise EncoderUnavailable(f"unknown encoder {spec!r}; use model2vec:, fastembed:, api: "
                             f"or hash:")


def _api_encoder(provider: str, model: str, *, representation_kind: str = "", route=None, vault=None) \
        -> Callable[[list[str]], list[list[float]]]:
    """A hosted OpenAI-compatible /embeddings endpoint. The key is read at call time."""
    from .providers import PRESETS, _key
    if not model or (route is None and (provider not in PRESETS or PRESETS[provider].get("protocol") != "openai")):
        raise EncoderUnavailable(f"{provider!r} is not an OpenAI-compatible embeddings provider")
    from .adapters.openai_chat import embeddings_url
    url = embeddings_url(route.base_url if route else PRESETS[provider]["base_url"])
    key_env = route.key_env if route else PRESETS[provider]["key_env"]

    def post(texts: list[str]) -> list[list[float]]:
        expected_dimension = 0
        rendered: list[str] = []
        for text in texts:
            try:
                value, contract = embedding_input(
                    provider, model, text, kind=representation_kind or "document")
            except ServiceContractError as exc:
                raise EncoderUnavailable(f"{provider}:{model}: {exc}") from exc
            rendered.append(value)
            if contract.expectation and contract.expectation.dimension:
                expected_dimension = contract.expectation.dimension
        out: list[list[float]] = []
        for start in range(0, len(rendered), API_BATCH):
            batch_inputs = rendered[start:start + API_BATCH]
            from . import usage_log

            reservation: dict[str, Any] | None = None
            has_ceiling = (
                vault is not None
                and isinstance(vault.setting("budget", "ceiling_usd"), (int, float))
                and not isinstance(vault.setting("budget", "ceiling_usd"), bool)
            )
            if has_ceiling:
                chars = sum(len(t) for t in batch_inputs)
                # The price comes from the reviewed service pack, not a fixed
                # rate card: a model with no current price is refused under a ceiling.
                from .service_adapters import binding as service_binding, estimate_media_cost
                try:
                    est = estimate_media_cost(service_binding("embeddings", provider, model),
                                              {"input_chars": chars})
                except ServiceContractError as exc:
                    raise EncoderUnavailable(
                        f"{provider}:{model}: no current price, so the library's budget ceiling "
                        f"cannot hold ({exc})") from exc
                try:
                    identity_scope = {
                        "provider": provider,
                        "model": model,
                        "representation": representation_kind or "document",
                        "host": getattr(route, "host_id", "") if route else "",
                        "endpoint": getattr(route, "endpoint_fingerprint", "") if route else "",
                    }
                    is_document = (representation_kind or "document") == "document"
                    stable_ref = ("embedding:" + hashlib.sha256(json.dumps(
                        {**identity_scope, "batch": batch_inputs},
                        ensure_ascii=False, separators=(",", ":"),
                    ).encode("utf-8")).hexdigest()) if is_document else ""
                    item_refs = tuple(
                        "embedding-item:" + hashlib.sha256(json.dumps(
                            {**identity_scope, "input": value},
                            ensure_ascii=False, separators=(",", ":"),
                        ).encode("utf-8")).hexdigest()
                        for value in batch_inputs
                    ) if is_document else ()
                    person_reembed_id = _PERSON_REEMBED_ID.get() if is_document else ""
                    attempt_ref = (f"{stable_ref}:person:{person_reembed_id}"
                                   if person_reembed_id and stable_ref else stable_ref)
                    aliases = ((*item_refs, stable_ref) if person_reembed_id and stable_ref
                               else item_refs)
                    reservation = usage_log.reserve_budget(
                        vault,
                        estimate_usd=est,
                        role="embeddings",
                        task="embed",
                        model=model,
                        host=getattr(route, "host_id", "") if route else "",
                        ref=attempt_ref,
                        ref_aliases=aliases,
                        allow_confirmed_no_charge_retry=is_document,
                        allow_authorized_charged_retry=bool(person_reembed_id),
                    )
                except usage_log.ReservationAlreadyExists as exc:
                    # Keep the source-call correspondence beside the rendered
                    # provider input. Prefixes and other adapter transformations
                    # must never be reverse-engineered by the vector owner.
                    requested = {value.casefold() for value in (*item_refs, stable_ref) if value}
                    matched = {str(value).casefold() for value in getattr(exc, "matched_refs", ())}
                    if stable_ref and stable_ref.casefold() in matched:
                        blocked_offsets = list(range(len(batch_inputs)))
                    else:
                        blocked_offsets = [
                            offset for offset, item_ref in enumerate(item_refs)
                            if item_ref.casefold() in matched
                        ]
                    if not blocked_offsets and requested:
                        blocked_offsets = list(range(len(batch_inputs)))
                    blocked_indices = tuple(start + offset for offset in blocked_offsets)
                    exc.blocked_input_indices = blocked_indices
                    exc.blocked_inputs = tuple(texts[index] for index in blocked_indices)
                    raise
                except usage_log.BudgetCeilingError as exc:
                    raise EncoderUnavailable(str(exc)) from exc

            try:
                key = _key(key_env)
            except ProviderError as exc:
                if reservation is not None and vault is not None:
                    usage_log.release_budget(vault, reservation["id"], why="credentials")
                raise EncoderUnavailable(f"{provider}:{model}: {exc}") from exc

            body: dict[str, Any] = {"model": model, "input": batch_inputs}
            # DeepInfra's documented OpenAI-compatible embedding examples
            # request ordinary JSON float arrays.  Do not send this optional
            # field to an arbitrary compatible/local server unless it has the
            # exact reviewed DeepInfra service contract.
            if provider == "deepinfra" and expected_dimension:
                body["encoding_format"] = "float"
            request = urllib.request.Request(
                url, method="POST", data=json.dumps(body).encode(),
                headers={"Content-Type": "application/json",
                         **({"Authorization": f"Bearer {key}"} if key else {})})
            dispatched = False
            try:
                def send_request():
                    nonlocal dispatched
                    dispatched = True
                    with urllib.request.urlopen(request, timeout=120) as response:
                        return json.loads(response.read())
                operation = (lambda: service_routes.run(vault, route, send_request)
                             if route and vault else send_request())
                data = (usage_log.run_budget_dispatch(vault, reservation["id"], operation)
                        if reservation is not None and vault is not None else operation())
                response_rows = data.get("data") if isinstance(data, dict) else None
                if not isinstance(response_rows, list):
                    raise ValueError("embedding response did not contain indexed data")
                indexes = [row.get("index") if isinstance(row, dict) else None
                           for row in response_rows]
                if (any(type(index) is not int for index in indexes)
                        or sorted(indexes) != list(range(len(batch_inputs)))):
                    raise ValueError("embedding response indexes were missing, duplicated or out of range")
                batch = [row["embedding"] for row in sorted(
                    response_rows, key=lambda row: row["index"])]
            except usage_log.DispatchAlreadyClaimed:
                # The caller that rejected this existing claim does not own its
                # reservation and must not run the ordinary failure cleanup below.
                raise
            except BaseException as exc:
                claim_not_acquired = usage_log.dispatch_claim_not_acquired(exc)
                if (claim_not_acquired
                        and not isinstance(exc, usage_log.DispatchAlreadyClaimed)
                        and reservation is not None):
                    raise EmbeddingOutcomeUncertain(reservation["id"], "dispatch_claim") from exc
                if (reservation is not None and vault is not None and not claim_not_acquired):
                    try:
                        if not dispatched:
                            usage_log.release_budget(vault, reservation["id"], why=f"{type(exc).__name__}")
                        else:
                            usage_log.settle_budget(vault, reservation["id"], outcome="unknown")
                    except BaseException as financial_error:
                        if isinstance(exc, Exception):
                            raise financial_error from exc
                        exc.add_note(f"Budget transition also failed: {type(financial_error).__name__}")
                        raise exc
                if dispatched and isinstance(exc, Exception):
                    raise EmbeddingOutcomeUncertain(
                        reservation["id"] if reservation is not None else "", "dispatch") from exc
                if not isinstance(exc, Exception):
                    raise
                if isinstance(exc, (KeyError, TypeError, ValueError, urllib.error.URLError,
                                    TimeoutError, ProviderError)):
                    raise EncoderUnavailable(f"{provider}:{model}: {exc}") from exc
                raise
            if vault is not None:
                emb_usage = data.get("usage") if isinstance(data, dict) and isinstance(data.get("usage"), dict) else {}
                raw_cost = emb_usage.get("estimated_cost_usd", emb_usage.get("estimated_cost"))
                try:
                    cost_usd = (usage_log._finite_nonneg(raw_cost, "embedding actual cost")
                                if isinstance(raw_cost, (int, float)) and not isinstance(raw_cost, bool)
                                else None)
                except (OverflowError, ValueError):
                    cost_usd = None
                tokens_in = emb_usage.get("prompt_tokens", emb_usage.get("total_tokens"))
                rid_hdr = str(data.get("request_id") or "") if isinstance(data, dict) else ""
                usage_log.record_call(
                    vault,
                    role="embeddings",
                    task="embed",
                    model=model,
                    host=getattr(route, "host_id", "") if route else "",
                    tokens_in=tokens_in if isinstance(tokens_in, int) else None,
                    usd=cost_usd,
                    outcome="ok" if cost_usd is not None else "unknown",
                    request_id=rid_hdr,
                    reservation=reservation,
                    cost_unit="input_tokens",
                    cost_quantity=tokens_in if isinstance(tokens_in, int) else None,
                )
                if reservation is not None:
                    settlement_outcome = "charged" if cost_usd is not None else "unknown"
                    try:
                        usage_log.settle_budget(
                            vault,
                            reservation["id"],
                            actual_usd=cost_usd,
                            outcome=settlement_outcome,
                            request_id=rid_hdr,
                            accounted_actual=cost_usd is not None,
                        )
                    except Exception as exc:
                        raise EmbeddingOutcomeUncertain(reservation["id"], "settle") from exc
                    if cost_usd is None:
                        raise EmbeddingOutcomeUncertain(reservation["id"], "settle")
            if expected_dimension and any(len(vector) != expected_dimension for vector in batch):
                raise EncoderUnavailable(
                    f"{provider}:{model}: returned an embedding dimension other than the "
                    f"reviewed {expected_dimension}; refresh the service contract or model route")
            out += batch
        return out
    return post


def _api_parts(spec: str) -> tuple[str, str] | None:
    """Return (provider, model) for an API encoder spec without resolving it."""
    kind, _, rest = spec.partition(":")
    if kind != "api":
        return None
    provider, separator, model = rest.partition(":")
    if not separator or not provider or not model:
        raise EncoderUnavailable(f"invalid hosted encoder {spec!r}; use api:<provider>:<model>")
    return provider, model


def load_embedding_encoders(
        spec: str, *, vault=None,
) -> tuple[str, Callable[[list[str]], Any], Callable[[list[str]], Any], dict[str, Any]]:
    """Resolve separate document/query encoders and an evidence summary.

    The returned first value is a *representation namespace*, not a UI model
    label.  VectorSearch keeps the configured label visible while using this
    namespace to invalidate stale vectors safely.  Local encoders have no
    separately reviewed representation at present and therefore share an
    encoder and their original namespace.
    """
    route = None
    if vault is not None and service_routes.RoleRouteStore(vault).exists():
        try:
            route = service_routes.resolve(vault, "embeddings", validate=True)
            if route is None or spec_for(vault) != spec:
                raise service_routes.ServiceRouteError("embedding assignment changed; select and start it again")
        except service_routes.ServiceRouteError as exc:
            raise EncoderUnavailable(str(exc)) from exc
    parts = _api_parts(spec)
    if parts is None:
        model, encode = load_encoder(spec)
        if route is not None:
            original_encode = encode
            def encode(texts):
                try:
                    return service_routes.run(vault, route, lambda: original_encode(texts))
                except (service_routes.ServiceRouteError, ProviderError) as exc:
                    raise EncoderUnavailable(str(exc)) from exc
        return model, encode, encode, {}
    provider, model = parts
    if route is not None:
        provider = route.contract_provider
    try:
        namespace, contract = embedding_namespace(spec, provider, model)
        if route is not None and route.host_id != "preset-" + route.provider:
            namespace += "@" + route.endpoint_fingerprint
    except ServiceContractError as exc:
        raise EncoderUnavailable(f"{provider}:{model}: {exc}") from exc
    try:
        import numpy as np
    except ImportError as exc:
        raise EncoderUnavailable("numpy is not installed") from exc
    document_post = _api_encoder(provider, model, representation_kind="document", route=route, vault=vault)
    query_post = _api_encoder(provider, model, representation_kind="query", route=route, vault=vault)
    return (namespace,
            lambda texts: np.asarray(document_post(list(texts)), dtype="float32"),
            lambda texts: np.asarray(query_post(list(texts)), dtype="float32"),
            contract.summary())


def adapter_summary(spec: str, *, vault=None) -> dict[str, Any]:
    """A passive, non-secret expectation summary suitable for a service tile."""
    parts = _api_parts(spec)
    if parts is None:
        return {}
    provider, model = parts
    try:
        route = service_routes.resolve(vault, "embeddings") if vault is not None else None
        if route is not None:
            provider = route.contract_provider
        namespace, contract = embedding_namespace(spec, provider, model)
        if route is not None and route.host_id != "preset-" + route.provider:
            namespace += "@" + route.endpoint_fingerprint
    except ServiceContractError:
        return {}
    summary = contract.summary()
    summary["representation_namespace"] = namespace
    summary["representation_changed"] = namespace != spec
    return summary


def storage_model(spec: str) -> str:
    """Return the historical database model key without loading an encoder.

    Settings/status rendering must stay passive: loading a local encoder just
    to count vectors can be slow or trigger a model download.  Keep this in
    one place with :meth:`VectorSearch.from_spec` so a status count cannot
    accidentally look at a different model key.
    """
    kind, _, rest = spec.partition(":")
    if kind == "hash":
        try:
            return f"hash:{int(rest or 256)}"
        except ValueError:
            return spec
    return spec


def representation_current(index: Index, spec: str) -> bool:
    """Whether stored hosted vectors use the current adapter representation.

    This is intentionally pure metadata lookup.  It prevents the service tile
    from claiming a completed index after a reviewed query/document prefix
    changed, while keeping the explicit cost-bearing ``sync`` action under
    the person's control.
    """
    parts = _api_parts(spec)
    if parts is None:
        return True
    provider, model = parts
    try:
        route = service_routes.resolve(index.vault, "embeddings") \
            if service_routes.RoleRouteStore(index.vault).exists() else None
        if route is not None:
            provider = route.contract_provider
        namespace, _contract = embedding_namespace(spec, provider, model)
        if route is not None and route.host_id != "preset-" + route.provider:
            namespace += "@" + route.endpoint_fingerprint
    except (ServiceContractError, service_routes.ServiceRouteError):
        return False
    if namespace == spec:
        return True
    row = index.conn.execute("SELECT value FROM meta WHERE key = ?",
                             (f"embedding-representation:{storage_model(spec)}",)).fetchone()
    return bool(row and row[0] == namespace)


def spec_for(vault) -> str:
    """The encoder in use: slot 6's choice, else the older [search] vectors setting."""
    if service_routes.RoleRouteStore(vault).exists():
        route = service_routes.resolve(vault, "embeddings")
        if route is None:
            return ""
        return f"{route.provider}:{route.model}" if route.local else f"api:{route.provider}:{route.model}"
    chosen = str(vault.setting("services", "embeddings") or "").strip()
    if chosen:
        kind, _, rest = chosen.partition(":")
        return chosen if kind in LOCAL_KINDS or kind == "api" else f"api:{kind}:{rest}"
    return str(vault.setting("search", "vectors") or "").strip()


def estimate(index: Index, model: str, price_per_1m: float | None = None) -> dict[str, Any]:
    """What embedding the library with `model` would take: the chunks with no vector for it,
    roughly how many tokens, and (for a hosted model whose price is known) the cost."""
    row = index.conn.execute(
        "SELECT COUNT(DISTINCT c.hash) AS n, COALESCE(SUM(LENGTH(c.text)), 0) AS chars "
        "FROM chunk c LEFT JOIN embedding e ON e.hash = c.hash AND e.model = ? "
        "WHERE e.hash IS NULL AND c.role != 'document' AND (?=0 OR " + HOSTED_WORKSPACE_SCOPE + ")",
        (model, int(model.startswith('api:')))).fetchone()
    tokens = int(row["chars"] / 4)
    return {"chunks": int(row["n"]), "tokens_est": tokens,
            **({"cost_est_usd": round(tokens / 1e6 * price_per_1m, 4)}
               if price_per_1m is not None else {})}


def sync_source_via(vault, name: str, index_call: Callable) -> str:
    """Update one promoted source, never holding SQLite over encoder IO.

    Explicit embed_index still owns full-vault rebuilds. A new catalogue entry
    must not silently start a hosted representation the person never enabled.
    Only copied chunk data and vector bytes cross this callback boundary.
    """
    spec = spec_for(vault)
    if not spec:
        return "off"
    from .coordination import fingerprint
    controls = {path: fingerprint(path) for path in (
        vault.config_path, vault.librarian / "agents" / "routes.json")}
    model = storage_model(spec)
    hosted = _api_parts(spec) is not None
    namespace = adapter_summary(spec, vault=vault).get("representation_namespace") if hosted else model
    if not namespace:
        raise EncoderUnavailable("embedding representation is unavailable")
    representation = namespace if namespace != model else ""
    key = f"embedding-representation:{model}"

    def pending(engine):
        conn = engine.index.conn
        marker = conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
        current = not representation or bool(marker and marker[0] == representation)
        count = conn.execute("SELECT COUNT(*) FROM embedding WHERE model = ?", (model,)).fetchone()[0]
        if hosted and (not current or not count):
            return {"deferred": "hosted vectors await explicit start in Settings -> Connections"}
        rows = conn.execute(
            "SELECT c.hash, MIN(c.heading) AS heading, MIN(c.text) AS text FROM chunk c "
            "LEFT JOIN embedding e ON e.hash = c.hash AND e.model = ? "
            "WHERE c.note = ? AND (? = 0 OR e.hash IS NULL) AND (?=0 OR " + HOSTED_WORKSPACE_SCOPE + ") GROUP BY c.hash",
            (model, name, int(current), int(hosted))).fetchall()
        return {"model": model, "namespace": namespace,
                "rows": [dict(row) for row in rows]}

    plan = index_call(pending)
    if "unavailable" in plan or "deferred" in plan:
        return plan.get("unavailable") or plan["deferred"]
    if not plan["rows"]:
        return "0 chunk(s) embedded"
    namespace, encode, _, _ = load_embedding_encoders(spec, vault=vault)
    if namespace != plan["namespace"]:
        raise EncoderUnavailable("embedding representation changed; retry explicitly")
    import numpy as np
    dimension = 0
    for start in range(0, len(plan["rows"]), BATCH):
        batch = plan["rows"][start:start + BATCH]
        values = np.asarray(encode([f"{row['heading']}\n{row['text']}" for row in batch]), dtype="float32")
        if values.ndim != 2 or values.shape[0] != len(batch) or values.shape[1] < 1 \
                or not np.isfinite(values).all() or (dimension and dimension != values.shape[1]):
            raise EncoderUnavailable("embedding response has invalid count, dimensions or non-finite values")
        dimension = int(values.shape[1])
        values = values / (np.linalg.norm(values, axis=1, keepdims=True) + 1e-9)
        encoded = [(row["hash"], plan["model"], dimension, value.tobytes())
                   for row, value in zip(batch, values)]
        def commit(engine):
            if any(fingerprint(path) != stamp for path, stamp in controls.items()) \
                    or spec_for(vault) != spec or (hosted and
                    adapter_summary(spec, vault=vault).get("representation_namespace") != namespace):
                raise EncoderUnavailable("embedding assignment changed; stale results were not stored")
            conn = engine.index.conn
            with conn:  # A failed batch must not leak an open partial transaction.
                if representation:
                    marker = conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
                    if not marker or marker[0] != representation:
                        conn.execute("DELETE FROM embedding WHERE model = ?", (model,))
                        conn.execute("INSERT OR REPLACE INTO meta(key, value) VALUES (?, ?)", (key, representation))
                # Removed/edited chunks need not retain a late derived vector.
                existing = {row[0] for row in conn.execute("SELECT hash FROM chunk WHERE note = ?", (name,))}
                conn.executemany(
                    "INSERT OR REPLACE INTO embedding(hash, model, dim, vector) VALUES (?, ?, ?, ?)",
                    [row for row in encoded if row[0] in existing])
        index_call(commit)
    return f"{len(plan['rows'])} chunk(s) embedded"


class VectorSearch:
    def __init__(self, index: Index, model: str, encode: Callable[[list[str]], Any] | None,
                 unavailable: str = "", *, query_encode: Callable[[list[str]], Any] | None = None,
                 representation_namespace: str = "", adapter: dict[str, Any] | None = None):
        self.index = index
        # `model` remains the configured/display name.  Existing callers use
        # it in ranking explanations and direct SQL checks, so exposing the
        # representation digest here would leak an implementation detail into
        # the current UX.  The durable meta marker below provides the same
        # re-index guarantee without mixing old and new vectors.
        self.model = model
        self.encode = encode
        self.query_encode = query_encode or encode
        self.unavailable = unavailable
        self.representation_namespace = representation_namespace
        self.adapter = dict(adapter or {})
        self._matrix: Any = None
        self._owners: list[str] = []
        self._shapes: list[str] = []
        self._signature: tuple = ()
        # A hosted model embeds nothing until a person has started it once (R17)
        self.hosted = model.startswith("api:")

    def embedded(self) -> int:
        if not self._representation_current():
            return 0
        return int(self.index.conn.execute("SELECT COUNT(*) FROM embedding WHERE model = ?",
                                           (self.model,)).fetchone()[0])

    @classmethod
    def from_spec(cls, index: Index, spec: str) -> "VectorSearch":
        try:
            namespace, document_encode, query_encode, adapter = load_embedding_encoders(spec, vault=index.vault)
            # `load_encoder("hash:")` historically normalizes its display
            # name to `hash:256`; preserve that ABI for local kinds.  Hosted
            # configuration is kept exactly as selected in the service tile.
            display_model = storage_model(spec) if _api_parts(spec) is None else spec
            return cls(index, display_model, document_encode, query_encode=query_encode,
                       representation_namespace=namespace if namespace != display_model else "",
                       adapter=adapter)
        except EncoderUnavailable as exc:
            return cls(index, spec, None, f"vectors unavailable ({exc}); search is lexical only")

    def _representation_key(self) -> str:
        return f"embedding-representation:{self.model}"

    def _representation_current(self) -> bool:
        """Whether existing vectors have this model-card representation.

        A changed prefix must not accidentally appear as a completed index.
        We intentionally leave old derived vectors alone until a person starts
        a hosted re-embed; this makes the cost-bearing transition explicit.
        """
        if not self.representation_namespace:
            return True
        row = self.index.conn.execute("SELECT value FROM meta WHERE key = ?",
                                      (self._representation_key(),)).fetchone()
        return bool(row and row[0] == self.representation_namespace)

    def _prepare_representation(self) -> None:
        """Make this namespace exclusive before writing vectors."""
        if not self.representation_namespace or self._representation_current():
            return
        conn = self.index.conn
        conn.execute("DELETE FROM embedding WHERE model = ?", (self.model,))
        conn.execute("INSERT OR REPLACE INTO meta(key, value) VALUES (?, ?)",
                     (self._representation_key(), self.representation_namespace))
        conn.commit()

    # -- writes ---------------------------------------------------------------
    def sync(self) -> int:
        """Embed every chunk whose content has no vector for this model."""
        if self.encode is None:
            return 0
        import numpy as np
        conn = self.index.conn
        self._prepare_representation()
        blocked: Any = None
        total_rows = 0
        last_hash = ""
        # The hosted encoder has its own 64-item financial reservation boundary.
        # Persist each call before making the next request so a later failure
        # cannot discard earlier paid results or retain the whole corpus in RAM.
        batch_size = min(BATCH, API_BATCH) if self.hosted else BATCH
        existing_dimensions = {int(row[0]) for row in conn.execute(
            "SELECT DISTINCT dim FROM embedding WHERE model = ?", (self.model,))}
        if len(existing_dimensions) > 1:
            raise EncoderUnavailable("stored embedding vectors have inconsistent dimensions")
        dimension = next(iter(existing_dimensions), 0)

        def encode_and_persist(rows):
            nonlocal blocked, dimension
            inputs = [f"{row['heading']}\n{row['text']}" for row in rows]
            try:
                vectors = np.asarray(self.encode(inputs), dtype="float32")
            except Exception as exc:
                from .usage_log import ReservationAlreadyExists
                if not isinstance(exc, ReservationAlreadyExists):
                    raise
                blocked = blocked or exc
                raw_indices = getattr(exc, "blocked_input_indices", None)
                if raw_indices is not None:
                    try:
                        blocked_indices = {int(index) for index in raw_indices}
                    except (TypeError, ValueError):
                        blocked_indices = set(range(len(rows)))
                    if any(index < 0 or index >= len(rows) for index in blocked_indices):
                        blocked_indices = set(range(len(rows)))
                else:
                    blocked_inputs = set(getattr(exc, "blocked_inputs", ()) or ())
                    blocked_indices = {index for index, value in enumerate(inputs)
                                       if value in blocked_inputs}
                if not blocked_indices:
                    blocked_indices = set(range(len(rows)))
                available = [row for index, row in enumerate(rows)
                             if index not in blocked_indices]
                if available:
                    encode_and_persist(available)
                return
            if vectors.ndim != 2 or vectors.shape[0] != len(rows) or vectors.shape[1] < 1 \
                    or not np.isfinite(vectors).all():
                raise EncoderUnavailable("embedding response has invalid count, dimensions or non-finite values")
            if dimension and dimension != vectors.shape[1]:
                raise EncoderUnavailable("embedding response has inconsistent vector dimensions")
            dimension = int(vectors.shape[1])
            norms = np.linalg.norm(vectors, axis=1, keepdims=True)
            if not np.isfinite(norms).all():
                raise EncoderUnavailable("embedding response has invalid vector norms")
            normalized = vectors / np.maximum(norms, 1e-9)
            try:
                conn.executemany(
                    "INSERT OR REPLACE INTO embedding(hash, model, dim, vector) VALUES (?, ?, ?, ?)",
                    [(row["hash"], self.model, dimension, vector.tobytes())
                     for row, vector in zip(rows, normalized)])
                conn.commit()
            except BaseException:
                conn.rollback()
                raise

        while True:
            batch = conn.execute(
                "SELECT c.hash, MIN(c.heading) AS heading, MIN(c.text) AS text FROM chunk c "
                "LEFT JOIN embedding e ON e.hash = c.hash AND e.model = ? "
                "WHERE e.hash IS NULL AND (?=0 OR " + HOSTED_WORKSPACE_SCOPE + ") "
                "AND c.hash > ? GROUP BY c.hash ORDER BY c.hash LIMIT ?",
                (self.model, int(self.hosted), last_hash, batch_size)).fetchall()
            if not batch:
                break
            last_hash = str(batch[-1]["hash"])
            total_rows += len(batch)
            encode_and_persist(batch)
        if blocked is not None:
            raise blocked
        return total_rows

    def prune(self) -> int:
        """Drop vectors no chunk uses any more (maintenance, not the write path)."""
        cursor = self.index.conn.execute(
            "DELETE FROM embedding WHERE model = ? AND hash NOT IN (SELECT hash FROM chunk)",
            (self.model,))
        self.index.conn.commit()
        return cursor.rowcount

    # -- reads ----------------------------------------------------------------
    def _load(self) -> None:
        import numpy as np
        conn = self.index.conn
        signature = tuple(conn.execute(
            "SELECT COUNT(*), MAX(id) FROM chunk").fetchone()) + tuple(conn.execute(
            "SELECT COUNT(*) FROM embedding WHERE model = ?", (self.model,)).fetchone())
        if signature == self._signature and self._matrix is not None:
            return
        rows = conn.execute(
            "SELECT c.note AS note, n.shape AS shape, e.vector AS vector, e.dim AS dim "
            "FROM chunk c JOIN note n ON n.path = c.path "
            "JOIN embedding e ON e.hash = c.hash AND e.model = ? "
            "WHERE c.role != 'document' AND (?=0 OR " + HOSTED_WORKSPACE_SCOPE + ")",
            (self.model, int(self.hosted))).fetchall()
        self._owners = [r["note"] for r in rows]
        self._shapes = [r["shape"] for r in rows]
        self._matrix = (np.vstack([np.frombuffer(r["vector"], dtype="float32") for r in rows])
                        if rows else np.zeros((0, 1), dtype="float32"))
        self._signature = signature

    def search(self, query: str, shapes: Sequence[str] = ("source",),
               limit: int = 80) -> tuple[list[str], str]:
        """Notes by their best chunk's cosine to the query. Returns (names, why
        not): a non-empty second value means vectors did not contribute."""
        if self.hosted and 'workspace_document' in shapes:
            return [], 'Workspace documents use lexical or local vectors; hosted embeddings do not receive their source content'
        if self.encode is None:
            return [], self.unavailable
        import numpy as np
        if self.hosted and not self.embedded():
            return [], (f"{self.model} is chosen but the library is not embedded yet: a person "
                        f"starts that in Settings -> Connections (slot 6); search is lexical")
        from .usage_log import (ReservationAlreadyExists, ReservationDurabilityUncertain,
                                ReservationTransitionConflict)
        try:
            self.sync()
        except EmbeddingOutcomeUncertain:
            # This is a paid-operation outcome, not ordinary encoder unavailability.
            # Preserve it through retrieval instead of returning lexical-only success.
            raise
        except (ReservationAlreadyExists, ReservationDurabilityUncertain,
                ReservationTransitionConflict):
            raise
        except Exception as exc:                            # noqa: BLE001 - a key, a network
            return [], f"vectors unavailable ({str(exc)[:160]}); search is lexical only"
        self._load()
        if not self._owners:
            return [], "no vectors are stored yet"
        q = np.asarray(self.query_encode([query]), dtype="float32")[0]
        q = q / (np.linalg.norm(q) + 1e-9)
        sims = self._matrix @ q
        allowed = set(shapes)
        best: dict[str, float] = {}
        for i in np.argsort(-sims)[: limit * 8]:
            if self._shapes[i] not in allowed:
                continue
            name = self._owners[i]
            if name not in best:
                best[name] = float(sims[i])
                if len(best) >= limit:
                    break
        return list(best), ""
