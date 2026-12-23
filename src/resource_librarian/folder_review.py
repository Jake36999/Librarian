"""Folder decisions in the existing staging airlock; source trees are never written."""
from __future__ import annotations

import contextlib
import base64
import binascii
import hashlib
import json
import re
import os
import subprocess
import threading
from pathlib import Path

from . import content_roots, deploy_survey
from .coordination import atomic_write_text, resolved
from .credentials import credential_path, generated_path
from .staging import StagingStore
from .file_access import scan_json_witnesses
from .vault import now_iso

PURPOSES = ('own-current', 'own-legacy', 'own-docs', 'research-docs', 'third-party',
            'data', 'logs/transcripts', 'exclude')
READ_ONLY = {'research-docs', 'third-party', 'data'}



# A change a re-survey can track keeps the folder's decision and raises a yellow flag; any other
# change asks for a review again: a changed
# content needs one, a moved file only shows a yellow flag.
TRACKED_CHANGES = ('unchanged', 'moved', 'removed')


# Sensitivity values that are not a hold. `prepare_card` stamps every real card
# 'not examined' (the Clerk has not run), which the first version treated as a hold, so the
# prune matched nothing on a real library (FND-40, measured 2026-12-09: 0 of 12,864).
# 'review_required' and any value not listed here stay held.
NOT_A_HOLD = (None, '', 'normal', 'not examined')


def _is_preserved_card(card: dict | None) -> bool:
    """Keep folder cards that carry any person decision, history, split, a drafted description,
    a non-staged status or a sensitivity hold."""
    if not isinstance(card, dict):
        return False
    if card.get('status') != 'staged':
        return True
    if card.get('decision') or card.get('previous_decision') or card.get('split_from'):
        return True
    if card.get('history'):
        return True
    desc = card.get('description')
    if not (isinstance(desc, dict) and desc.get('state') == 'awaiting_model_draft'
            and not str(desc.get('text') or '').strip()
            and desc.get('authorship') in (None, 'generated')):
        return True
    raw_sens = card.get('sensitivity')
    sens = raw_sens.get('sensitivity') if isinstance(raw_sens, dict) else raw_sens
    return sens not in NOT_A_HOLD


def _retired_by_survey(card: dict | None) -> bool:
    """A card a survey set aside: its folder is gone, left out, or carried by its twin card.

    Nobody can decide it (accept reads the folder), so the legacy cleanup keeps it as history
    instead of waiting on it forever (2026-12-18, D:: seven such cards blocked 12,588 moves).
    Cards retired before the marker existed carry only the survey's stale_reason.
    """
    return bool(isinstance(card, dict) and card.get('status') == 'deferred' and (
        card.get('retired_by_survey') or str(card.get('stale_reason') or '') in (
            'folder no longer present',) or str(card.get('stale_reason') or '').startswith(
            ('the survey now leaves this folder out', 'the same folder is '))))


def _is_legacy_noise_card(card: dict | None) -> bool:
    """Identify legacy inherited or auto-excluded noise cards safe to retire when unreviewed."""
    if not isinstance(card, dict):
        return False
    part = card.get('partition') or {}
    part_key = str(part.get('key') or '') if isinstance(part, dict) else ''
    return bool(
        card.get('inherited') is True
        or card.get('suggested_purpose') == 'exclude'
        or part_key.startswith('exclude:')
    )


def _change_files(rows, rel, skip):
    """{path: (size, mtime_ns)} of the files at or below `rel`, leaving out `skip` subtrees."""
    out = {}
    for row in rows or []:
        name, size = row[0], row[1]
        if name.endswith('/') or size < 0:
            continue
        if rel != '.' and name != rel and not name.startswith(rel + '/'):
            continue
        if any(name.startswith(s + '/') for s in skip):
            continue
        out[name] = (size, row[2] if len(row) > 2 else 0)
    return out


def classify_change(old_rows, new_rows, *, rel='.', skip=()):
    """What changed in one folder between two surveys, by path, size and modification time.

    A file that vanished and one that appeared with the same size and modification time are one
    file that moved (a same-drive move or rename keeps both). `content` means a file was added
    or edited, so the decision needs a review; `moved` and `removed` are tracked; `unchanged`
    means only folders, or decided subfolders listed in `skip`, changed."""
    if old_rows is None:
        return dict(kind='content', reason='no earlier inventory to compare', moved=[], removed=[],
                    added=[], edited=[])
    old, new = _change_files(old_rows, rel, skip), _change_files(new_rows, rel, skip)
    edited = sorted(path for path in old.keys() & new.keys() if old[path] != new[path])
    pools = {}
    for path in sorted(old.keys() - new.keys()):
        pools.setdefault(old[path], []).append(path)
    moved, added = [], []
    for path in sorted(new.keys() - old.keys()):
        pool = pools.get(new[path]) or []
        if not pool:
            added.append(path)
            continue
        name = path.rsplit('/', 1)[-1]
        source = next((q for q in pool if q.rsplit('/', 1)[-1] == name), pool[0])
        pool.remove(source)
        moved.append([source, path])
    removed = sorted(q for pool in pools.values() for q in pool)
    kind = 'content' if edited or added else 'moved' if moved else 'removed' if removed else 'unchanged'
    return dict(kind=kind, moved=moved, removed=removed, added=added, edited=edited)


def change_record(change, *, flag, previous_fingerprint):
    """The card's record of a change; lists are capped so a large move never bloats a card."""
    record = dict(kind=change['kind'], flag=flag, at=now_iso(), previous_fingerprint=previous_fingerprint)
    for key in ('moved', 'removed', 'added', 'edited'):
        record[key] = change.get(key, [])[:50]
        record[key + '_count'] = len(change.get(key, []))
    if change.get('reason'):
        record['reason'] = change['reason']
    if 'had_own_files' in change:
        record['had_own_files'] = change['had_own_files']
    return record


def previous_rows(vault, card):
    """The survey rows the card was last prepared from, or None when they cannot be trusted."""
    from .evidence import EvidenceStore
    if not card:
        return None
    ref = ((card.get('evidence') or [{}])[0] or {}).get('id')
    if not ref:
        return None
    store = EvidenceStore(vault)
    try:
        record = store.get(ref)
    except (OSError, ValueError, TypeError, KeyError):
        return None
    if record is None or not store.intact(record):
        return None
    return (record.payload or {}).get('entries')


def follow_moves(vault, root, moved):
    """Point staged sources and the folder-sources ledger at files that moved, so nothing is
    read again or orphaned. Each moved item keeps a yellow flag and a history entry."""
    if not moved:
        return 0
    root = Path(root)
    pairs = {os.path.normcase((root / a).resolve().as_posix()): (root / b).resolve().as_posix()
             for a, b in moved}
    store = StagingStore(vault)
    followed = 0
    for item in store.items('source'):
        before = str(item.get('file') or '')
        target = pairs.get(os.path.normcase(Path(before).resolve().as_posix())) if before else None
        if not target:
            continue
        item['file'] = target
        if isinstance(item.get('fields'), dict) and item['fields'].get('file'):
            item['fields']['file'] = target
        at = now_iso()
        item['change'] = dict(kind='moved', flag='yellow', at=at, moved_from=before, moved_to=target)
        item.setdefault('history', []).append(dict(at=at, event='moved', moved_from=before,
                                                   moved_to=target, by='folder survey'))
        store.save(item)
        followed += 1
    path = vault.librarian / 'folder-sources.json'
    if path.is_file():
        ledger = json.loads(path.read_text(encoding='utf-8'))
        renamed = {pairs.get(os.path.normcase(key), key): value for key, value in ledger.items()}
        if renamed != ledger:
            atomic_write_text(path, json.dumps(renamed, indent=1))
    return followed


def withheld(card):
    """A folder no decision covers yet: not accepted or decided, and either proposed on its own
    (not inherited) or flagged for a person's review. Its files stay out of every graph build,
    index and folder-source walk until it is decided (2026-11-17: accepting a parent walked
    straight into held third-party repositories)."""
    if card.get('kind') != 'folder' or card.get('status') == 'accepted' or card.get('decision'):
        return False
    if (card.get('sensitivity') or {}).get('sensitivity') == 'review_required':
        return True
    return not card.get('inherited') and card.get('path') not in (None, '', '.')


def withheld_paths(cards, decisions):
    """Absolute folders to keep out of the graph build for `decisions`."""
    roots = {c['source_root'] for c in decisions}
    chosen = {(c['source_root'], c['path']) for c in decisions}
    return sorted({str((Path(c['source_root']) / c['path']).resolve()) for c in cards
                   if c.get('source_root') in roots and (c['source_root'], c.get('path')) not in chosen
                   and withheld(c)})


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(',', ':')).encode()).hexdigest()


def _real_root(path) -> str:
    """One spelling for a folder reached through a junction, link or different case."""
    try:
        return os.path.normcase(os.path.realpath(str(path)))
    except (OSError, ValueError):
        return os.path.normcase(str(path))


def _decided(card) -> bool:
    return bool(card and (card.get('status') == 'accepted' or card.get('decision')))


def configuration(vault):
    path = vault.librarian / 'geographer.json'
    return json.loads(path.read_text(encoding='utf-8')) if path.is_file() else {'enabled': False}


def catalog_path(vault) -> Path:
    """Resolve the library's Geo-Grapher SQLite catalog path.

    Reads optional ``catalog_path`` (or legacy ``catalog``) from
    ``.librarian/geographer.json`` so large graph stores can live on another
    volume (for example ``E:\\graphs\\<library>\\catalog.sqlite``).
    """
    cfg = configuration(vault)
    raw = str(cfg.get('catalog_path') or cfg.get('catalog') or '').strip()
    if raw:
        candidate = Path(raw)
        if not candidate.is_absolute():
            candidate = vault.root / candidate
        return candidate.resolve()
    return vault.librarian / 'geographer' / 'catalog.sqlite'



DATA_EXTENSIONS = {'.json', '.jsonl', '.csv', '.tsv', '.npy', '.npz', '.h5', '.hdf5', '.parquet', '.pkl',
                   '.pickle', '.mat', '.dat', '.bin', '.pcap', '.pcapng', '.sqlite', '.db', '.arrow', '.feather'}
MEDIA_EXTENSIONS = {'.png', '.jpg', '.jpeg', '.gif', '.webp', '.bmp', '.tif', '.tiff', '.svg', '.mp4', '.mov',
                    '.avi', '.mkv', '.webm', '.mp3', '.wav', '.flac', '.blend', '.blend1'}
LOG_EXTENSIONS = {'.log', '.out', '.err'}


def _content_signal(counts):
    """A folder the name rules left as inherited own code, but whose files say otherwise.

    Metadata only (extensions); a suggestion with its reason, never a decision.
    """
    total = sum(counts.values())
    if total < 3:
        return None
    for extensions, purpose, label in ((DATA_EXTENSIONS, 'data', 'data files'),
                                       (MEDIA_EXTENSIONS, 'exclude', 'media files (catalogued as objects, not graphed)'),
                                       (LOG_EXTENSIONS, 'logs/transcripts', 'log files')):
        share = sum(n for ext, n in counts.items() if ext in extensions) / total
        if share >= 0.7:
            return purpose, f'content signal: {round(share * 100)}% {label} by extension'
    return None



def native_folder_plan(found):
    """Suggest purposes from the shared inventory without opening source bodies."""
    from collections import Counter, defaultdict
    from pathlib import PurePosixPath

    excluded = {row['path']: row['why'] for row in found.exclusion_candidates}
    own = defaultdict(Counter)
    own_bytes = defaultdict(int)
    children = defaultdict(list)
    folders = {'.'}
    readme_folders = set()
    for name, size, _ in found.entries:
        rel = name.rstrip('/')
        if size < 0 or credential_path(rel) or generated_path(rel):
            continue
        path = PurePosixPath(rel)
        if rel in excluded or any(str(parent) in excluded for parent in path.parents):
            continue
        if name.endswith('/'):
            folders.add(rel)
            continue
        base = str(path.parent)
        if path.name.casefold() == 'readme' or path.stem.casefold() == 'readme':
            readme_folders.add(base)
        own[base][path.suffix.lower() or '(no extension)'] += 1
        own_bytes[base] += size
        folders.add(base)

    def category(ext):
        if ext == '.pdf':
            return 'research-docs'
        if ext in {'.md', '.markdown', '.rst', '.txt', '.docx'}:
            return 'own-docs'
        if ext in DATA_EXTENSIONS:
            return 'data'
        if ext in LOG_EXTENSIONS:
            return 'logs/transcripts'
        if ext in {'.py', '.ts', '.tsx', '.js', '.jsx', '.json', '.toml', '.yaml', '.yml'}:
            return 'own-current'
        return ''

    counts, sizes, purposes, proposals = {}, {}, {}, {}
    for folder in sorted(folders, key=lambda path: (len(PurePosixPath(path).parts), path), reverse=True):
        inherited = children[folder]
        counts[folder] = own[folder].copy()
        sizes[folder] = own_bytes[folder]
        kinds = {category(ext) for ext in own[folder]}
        for child in inherited:
            counts[folder].update(counts[child])
            sizes[folder] += sizes[child]
            kinds.update(purposes[child])
        purposes[folder] = kinds
        conflict = len(kinds - {''}) > 1
        ambiguous = not kinds or '' in kinds or (
            PurePosixPath(folder).name.casefold() in {'archive', 'old', 'misc'}
            and folder not in readme_folders)
        purpose = next(iter(kinds)) if len(kinds) == 1 and '' not in kinds else 'own-current'
        if folder != '.':
            children[str(PurePosixPath(folder).parent)].append(folder)
        if folder == '.' or conflict or ambiguous:
            reasons = (['mixed category inventory requires a person decision'] if conflict else
                       ['folder purpose needs clarification'] if ambiguous else
                       ['uniform inventory by file extension'])
            proposals[folder] = dict(key=folder, subtrees=[folder], file_counts=dict(counts[folder]),
                                     bytes=sizes[folder], conflict=conflict, ambiguous=ambiguous,
                                     auto_classified_children=sorted(c for c in inherited if c not in proposals),
                                     suggestion=dict(purpose=purpose, reasons=reasons))
    return dict(shared_survey_fingerprint=found.fingerprint,
                partitions=[proposals[key] for key in sorted(proposals)],
                excluded=[dict(rel=rel, reason=reason) for rel, reason in sorted(excluded.items())])


def production_drafting(vault):
    """The owner's recorded approval for real (qualified) Clerk folder checks in this library.

    Set as `[folders] production_drafting = true`. The route itself still passes the Core's
    profile and qualification gate; this only lifts the scripted-only restriction.
    """
    return vault.setting('folders', 'production_drafting') is True


GRAPH_SUFFIX = {'own-current': '', 'own-legacy': '-legacy', 'own-docs': '-docs', 'data': '-data',
                'logs/transcripts': '-logs'}


THIRD_PARTY_SCOPES = ('library', 'project')


def suggested_graph(library, project, purpose, third_party='library', modality=None):
    """<library>-<project>[-docs|-legacy|-data|-logs]. Third-party material is shared per library
    by default; `third_party='project'` (`[folders] third_party_graph = "project"`) keeps each
    project's vendored code and papers in that project's own graphs, so a library holding several
    projects never mixes them.

    Third-party folders keep Geo-Grapher's observed modality in the label (2026-11-17): a graph
    holds one stratum, and one library's doc-modality repositories could not join the code graph
    a person's override had created (GROUP_STRATUM_CONFLICT). Code keeps `-third-party`; docs go
    to `-third-party-docs`; papers share `-third-party-papers` with research documents."""
    if third_party not in THIRD_PARTY_SCOPES:
        raise ValueError(f'FOLDER_GRAPH: third_party_graph is one of {list(THIRD_PARTY_SCOPES)}')
    scope = f'{library}-{project}' if third_party == 'project' else library
    if purpose == 'third-party':
        return f'{scope}-third-party' + {'doc': '-docs', 'paper': '-papers'}.get(modality or 'code', '')
    if purpose == 'research-docs':
        return f'{scope}-third-party-papers'
    return f'{library}-{project}{GRAPH_SUFFIX.get(purpose, "")}'


def observed_modality(partition):
    """Geo-Grapher's observed modality for a partition (code, doc or paper), or None."""
    value = ((partition or {}).get('stratum') or {}).get('modality')
    return value if value in ('code', 'doc', 'paper') else None


def third_party_scope(vault):
    return str(vault.setting('folders', 'third_party_graph') or 'library')

class Subtrees:
    """The survey rows at or below each folder, indexed once, in survey order.

    `rows(rel)` equals `[r for r in entries if rel == '.' or r[0].rstrip('/') == rel or
    r[0].startswith(rel + '/')]`, so fingerprints are unchanged; building it costs files x depth
    instead of folders x files per scan (2026-11-16: Librarian_V2's tmp, 31,000 files)."""

    def __init__(self, entries):
        self.entries = list(entries)
        self.under = {}
        for i, row in enumerate(self.entries):
            parts = row[0].rstrip('/').split('/')
            for depth in range(1, len(parts) + 1):
                self.under.setdefault('/'.join(parts[:depth]), []).append(i)

    def rows(self, rel):
        if rel == '.':
            return list(self.entries)
        return [self.entries[i] for i in self.under.get(rel, [])]


def inventory(found):
    return dict(version='folder-inventory-v1', root=found.canonical_root,
                fingerprint=found.fingerprint, entries=found.entries, partial=found.partial,
                unreadable=found.unreadable, credential_refusals=found.credential_refusals)


LONG_OPERATIONS = frozenset({'apply-folder-review', 'import-library-paper'})


# Geo-Grapher wheels whose facts/apply protocol this Core speaks. 0.3.x adds the plugin
# contract manifest (AM-03 contract 5) and the multi-root picker; the CLI protocol is 0.2.0's.
GEOGRAPHER_WHEEL_RANGE = '>=0.2.0,<0.4.0'


def cli(config, operation, payload):
    from .plugin_contract import version_matches_range
    command = config.get('command')
    if (not config.get('enabled') or not isinstance(command, list) or not command
            or not all(isinstance(s, str) and s for s in command)
            or not version_matches_range(str(config.get('wheel_version') or ''), GEOGRAPHER_WHEEL_RANGE)):
        raise ValueError('GEOGRAPHER_CONFIGURATION: enable a pinned installed-wheel command '
                         f'(wheel_version {GEOGRAPHER_WHEEL_RANGE})')
    # Graph building scales with the project (one has ~8,000 files); planning does not.
    timeout = 14400 if operation[:1] and operation[0] in LONG_OPERATIONS else 120
    try:
        done = subprocess.run([*command, *operation], input=json.dumps(payload).encode('utf-8'),
                              capture_output=True, timeout=timeout)
    except (FileNotFoundError, PermissionError):
        raise ValueError('GEOGRAPHER_UNAVAILABLE: Geo-Grapher executable was not found '
                         '(check Settings -> Tools & integrations)') from None
    except subprocess.TimeoutExpired:
        raise ValueError(f'GEOGRAPHER_TIMEOUT: {operation[0]} exceeded {timeout}s; the graph build was '
                         'stopped and nothing was accepted') from None
    if done.returncode:
        # Do not reflect raw subprocess output (it may contain source data) into the UI;
        # keep it in the owner-only local log the message points to.
        log_dir = Path(config.get('log_dir') or Path.home() / '.config' / 'resource-librarian' / 'logs')
        try:
            log_dir.mkdir(parents=True, exist_ok=True)
            with open(log_dir / 'geographer-cli.log', 'a', encoding='utf-8') as out:
                out.write(f"--- {now_iso()} {' '.join(operation[:1])} exit {done.returncode}{chr(10)}"
                          f"{done.stderr.decode('utf-8', 'replace')[-8000:]}{chr(10)}")
        except OSError:
            pass
        # Geo-Grapher's own refusal code (an identifier such as DISK_RESERVE) is safe to show and
        # says why; the text around it stays in the log (2026-11-26: a full disk read as a bare
        # GEOGRAPHER_CALL_FAILED).
        lines = [line for line in done.stderr.decode('utf-8', 'replace').splitlines() if line.strip()]
        code = re.match(r'^\w*(?:Error|Exception): ([A-Z][A-Z0-9_]{2,})(?::|$)', lines[-1].strip()) if lines else None
        said = f'Geo-Grapher refused with {code.group(1)}; ' if code else ''
        raise ValueError(f'GEOGRAPHER_CALL_FAILED: {said}inspect the local diagnostic log '
                         '(.config/resource-librarian/logs/geographer-cli.log)')
    result = json.loads(done.stdout)
    if not isinstance(result, dict) or result.get('geographer_version') != config['wheel_version']:
        raise ValueError('GEOGRAPHER_VERSION_MISMATCH: install the pinned wheel')
    if operation and operation[0] in LONG_OPERATIONS:
        from .geo_receipts import validate_publication
        validate_publication(operation[0], result, payload)
    return result


def _target_groups_for(pairs, selected):
    """Distinct graph labels touched by `pairs` of `(old_card, new_card)`.

    Includes each newly assigned non-exclude graph, any prior graph a re-decided card moved
    from or excluded itself out of, and any previously-accepted non-excluded ancestor graph
    that covered a non-withheld child now leaving it.
    """
    decided_ids = {new['id'] for _, new in pairs}
    raw = []
    for old, new in pairs:
        decision = new.get('decision') or {}
        if decision.get('purpose') != 'exclude' and decision.get('graph'):
            raw.append(decision['graph'])
        prev = (old or {}).get('decision') or (old or {}).get('previous_decision') or {}
        if prev.get('purpose') != 'exclude' and prev.get('graph'):
            raw.append(prev['graph'])
        if old is not None and (not withheld(old) or old.get('split_from')):
            rel = new['path']
            for anc in selected:
                if anc['id'] in decided_ids or anc['source_root'] != new['source_root']:
                    continue
                anc_dec = anc.get('decision') or {}
                if anc_dec.get('purpose') == 'exclude' or not anc_dec.get('graph'):
                    continue
                if anc['path'] == '.' or (rel != '.' and rel.startswith(anc['path'] + '/')):
                    raw.append(anc_dec['graph'])
    return list(dict.fromkeys(str(g).strip() for g in raw if isinstance(g, str) and str(g).strip()))


class FolderReview:
    def __init__(self, vault, *, planner=None, applier=None, surveyor=None, commit=None):
        """`surveyor(root)` walks a source root and `commit(fn)` runs one write. A Core passes a
        commit that hands each write to its single writer, so the long walk and graph build of an
        acceptance run beside it instead of blocking every other write for minutes or hours
        (2026-11-17). By default both run here, as before."""
        self.vault = vault; self.store = StagingStore(vault)
        self.config = configuration(vault); self.planner = planner; self.applier = applier
        self.surveyor = surveyor or (lambda root: deploy_survey.survey(str(root), geographer={'enabled': False}))
        self.commit = commit or (lambda fn: fn())

    def _apply(self, request):
        if self.applier:
            return self.applier(request)
        if not self.config.get('enabled'):
            return {'status': 'geo_not_configured', 'graphs': []}
        cat = catalog_path(self.vault)
        cat.parent.mkdir(parents=True, exist_ok=True)
        return cli(self.config, ['apply-folder-review', '--catalog', str(cat)], request)

    def list(self, *, include_provenance=True):
        folder = self.store.folder('folder')
        rows = [self.store.load_kind('folder', path.stem) for path in sorted(folder.glob('*.json'))] if folder.is_dir() else []
        if not include_provenance:
            return rows
        return self._decorate_cards(rows)

    def _decorate_cards(self, rows):
        """Apply the same authorship and description checks to full and paged reads."""
        from .access import PURPOSE_AUTHORSHIP
        for card in rows:
            decision = card.get('pending_decision') or card.get('decision') or {}
            authorship = decision.get('authorship') or PURPOSE_AUTHORSHIP.get(decision.get('purpose'))
            card.update(authorship=authorship, authorship_resolution='declared' if authorship else
                        'excluded' if decision.get('purpose') == 'exclude' else 'unclassified')
            desc = card.setdefault('description', dict(state='awaiting_model_draft', text='', draft=True))
            desc.setdefault('authorship', 'generated')
            from . import provenance
            # No prose, no claims to check: reading each card's evidence first made the overview of
            # 15,543 undrafted cards take over ten minutes.
            claims = provenance.check_sections(self.vault, {'Description': card['description']['text']},
                {'evidence': [e['id'] for e in card.get('evidence', [])]}) if card['description']['text'].strip() else []
            if any(r['outcome'] == 'contradicted' for r in claims):
                card['description'] = dict(state='provenance_refused', text='', draft=True,
                    authorship='generated', provenance=claims)
        return rows

    def _folder_population(self):
        """Fingerprint the on-disk population and per-file change metadata.

        The snapshot is scoped to this vault. Counts are computed separately from
        the existing staging summary cache; the fingerprint is not authority to
        accept or edit any card.
        """
        folder = self.store.folder('folder')
        entries = scan_json_witnesses(folder, strict_regular=True) if folder.is_dir() else []
        payload = [os.path.normcase(str(folder.resolve())), entries]
        token = hashlib.sha256(json.dumps(payload, separators=(',', ':'), ensure_ascii=False).encode('utf8')).hexdigest()
        return token, entries

    def page(self, *, limit=50, cursor='', status='waiting'):
        """Read one population-bound page without returning the entire backlog.

        The summary cache supplies complete counts. Every returned card is loaded
        and provenance-checked just as in the full overview. A changed population
        rejects continuation rather than mixing two lists.
        """
        if type(limit) is not int or not 1 <= limit <= 100:
            raise ValueError('FOLDER_PAGE_CURSOR: limit must be between 1 and 100')
        if not isinstance(status, str) or status not in {'waiting', 'accepted', 'all'}:
            raise ValueError('FOLDER_PAGE_CURSOR: invalid status filter')
        if not isinstance(cursor, str) or len(cursor) > 2048:
            raise ValueError('FOLDER_PAGE_CURSOR: invalid continuation')
        population, entries = self._folder_population()
        after = ''
        if cursor:
            try:
                raw = base64.urlsafe_b64decode(cursor.encode('ascii'))
                item = json.loads(raw.decode('utf8'))
                if not isinstance(item, dict) or set(item) != {'v', 'population', 'status', 'limit', 'after'}:
                    raise ValueError('cursor shape')
                if item['v'] != 1 or item['status'] != status or item['limit'] != limit or not isinstance(item['after'], str):
                    raise ValueError('cursor parameters')
                if item['population'] != population:
                    raise ValueError('FOLDER_PAGE_STALE: folder cards changed; restart the listing')
                after = item['after']
            except (binascii.Error, UnicodeError, TypeError, KeyError, ValueError) as exc:
                if str(exc).startswith('FOLDER_PAGE_STALE:'):
                    raise
                raise ValueError('FOLDER_PAGE_CURSOR: invalid continuation') from exc
        observed = {name: (mtime, size, change, inode) for name, size, mtime, change, inode in entries}
        summaries = self.store.summaries('folder', observed=observed)
        names = {name[:-5] for name, *_ in entries}
        if len(summaries) != len(names) or any(row.get('id') not in names or row.get('kind') != 'folder' for row in summaries):
            raise ValueError('FOLDER_PAGE_INVALID: staged item identity does not match its file')
        by_id = {row['id']: row for row in summaries}
        if len(by_id) != len(names):
            raise ValueError('FOLDER_PAGE_INVALID: duplicate staged item identity')
        counts = {'total': len(summaries), 'accepted': sum(row.get('status') == 'accepted' for row in summaries)}
        counts['waiting'] = counts['total'] - counts['accepted']
        eligible = [key for key in sorted(by_id) if status == 'all' or
                    (by_id[key].get('status') == 'accepted') == (status == 'accepted')]
        if after and after not in eligible:
            raise ValueError('FOLDER_PAGE_CURSOR: continuation is not in this population')
        start = eligible.index(after) + 1 if after else 0
        selected = eligible[start:start + limit]
        cards = self._decorate_cards([self.store.load_kind('folder', key) for key in selected])
        if self._folder_population()[0] != population:
            raise ValueError('FOLDER_PAGE_STALE: folder cards changed; restart the listing')
        next_cursor = ''
        if selected and start + len(selected) < len(eligible):
            data = {'v': 1, 'population': population, 'status': status, 'limit': limit, 'after': selected[-1]}
            next_cursor = base64.urlsafe_b64encode(json.dumps(data, separators=(',', ':')).encode('utf8')).decode('ascii')
        return {'cards': cards, 'counts': counts, 'population_id': population, 'next_cursor': next_cursor}

    def overview(self, *, cards=None):
        path = self.vault.librarian / 'folder-surveys.json'
        surveys = json.loads(path.read_text(encoding='utf-8')) if path.is_file() else {}
        paths = sorted({name for report in surveys.values() for name in report['credential_refusals']['paths']})
        return dict(authorship='generated', enabled=True, geo_enabled=bool(self.config.get('enabled')),
                    # The owner's recorded approval of Clerk folder drafts (`[folders] production_drafting`):
                    # it was hard-coded False, so the Web UI's draft button could never enable (release
                    # test run, 29 November). The draft itself still needs a Clerk route and its own gates.
                    drafting_available=production_drafting(self.vault), cards=self.list() if cards is None else cards, purposes=PURPOSES,
                    credential_refusals=dict(count=len(paths), paths=paths))

    def survey(self, root, *, surveyed=None):
        from . import intake
        result = intake.ingest(self.vault, None, 'folder:' + str(root), endpoint=None,
                               _folder_review=self, _surveyed=surveyed)
        if result.status == 'quarantined':
            raise ValueError(result.detail)
        return result.detail

    def _stage_inventory(self, found, record):
        from . import folder_intake
        if self.planner:
            plan = self.planner(found)
        elif not self.config.get('enabled'):
            plan = native_folder_plan(found)
        elif getattr(found, 'geo_grapher', None):
            plan = (found.geo_grapher or {}).get('plan')
        else:
            cat = catalog_path(self.vault)
            cat.parent.mkdir(parents=True, exist_ok=True)
            plan = cli(self.config, ['init-workspace', '--root', found.canonical_root, '--catalog',
                                     str(cat), '--survey-in', '-'], inventory(found))
        if plan.get('shared_survey_fingerprint') != found.fingerprint:
            raise ValueError('SHARED_SURVEY_MISMATCH: both consumers must use the same survey')
        root = Path(found.canonical_root); existing = {c['id']: c for c in self.list()}; cards = []
        # Cards filed under another spelling of this root (a junction such as E:/ResearchPapers for
        # E:/Archive/ResearchPapers): the same folders, so a survey refreshes
        # them instead of filing a second set beside them.
        real = _real_root(root)
        other_roots = {c['source_root'] for c in existing.values()
                       if c.get('kind') == 'folder' and c.get('source_root') and c['source_root'] != str(root)}
        aliases = {r for r in other_roots if _real_root(r) == real}
        twins = {}
        for c in existing.values():
            if c.get('source_root') in aliases:
                held = twins.get(c['path'])
                if held is None or (_decided(c) and not _decided(held)):
                    twins[c['path']] = c
        ours = {str(root), *aliases}

        def known(rel):
            here = existing.get('folder-' + digest([str(root), rel])[:24]); twin = twins.get(rel)
            return twin if twin is not None and (here is None or (_decided(twin) and not _decided(here))) else here
        decided_paths = {c['path'] for c in existing.values() if c['source_root'] in ours and _decided(c)}
        # Files that moved anywhere under the root, read before the cards below refresh their
        # evidence; their staged sources and ledger entries follow them after the cards.
        top = known('.')
        moved = classify_change(previous_rows(self.vault, top), found.entries)['moved'] if top else []
        auto_excluded = [dict(rel=e['rel'], reason=e['reason']) for e in plan.get('excluded', [])
                         if not credential_path(e['rel']) and not generated_path(e['rel'])]
        excluded_rels = {e['rel'] for e in auto_excluded}
        # Auto-excluded paths stay protected in survey metadata without emitting a staged card unless
        # a card already existed for that exact folder.
        proposals = [*plan['partitions'], *[
            dict(key='exclude:' + e['rel'], subtrees=[e['rel']], file_counts={}, bytes=0,
                 suggestion=dict(purpose='exclude', reasons=[e['reason']]))
            for e in auto_excluded
            if _is_preserved_card(known(e['rel']))]]
        proposed = {(p.get('subtrees') or ['.'])[0] or '.' for p in proposals}
        subtrees = Subtrees(found.entries)
        eligible_names = {r[0] for r in folder_intake.eligible(found.entries)}
        by_subtree = {}                                  # subtree -> [(position in proposals, proposal)]
        for position, p in enumerate(proposals):
            for s in p.get('subtrees', []):
                by_subtree.setdefault(s, []).append((position, p))
        inherited_meta = {}
        for name, size, _ in found.entries:
            rel = name.rstrip('/')
            if not name.endswith('/') or size < 0 or rel in proposed or rel in excluded_rels or credential_path(rel):
                continue
            # The nearest proposal/ancestor above this folder, found by walking up its own path
            # instead of testing every proposal (2026-11-16: a 31,000-file tree took hours of CPU).
            parts = rel.split('/')
            parents = sorted((hit for depth in range(1, len(parts)) for hit in by_subtree.get('/'.join(parts[:depth]), [])),
                             key=lambda hit: hit[0])
            inherited = max((p for _, p in parents), key=lambda p: len(p['subtrees'][0]), default=None)
            children = [r for r in subtrees.rows(rel)
                        if r[0] in eligible_names and r[0].startswith(rel + '/') and r[1] >= 0 and not r[0].endswith('/')]
            counts = {}
            for child in children:
                suffix = Path(child[0]).suffix.lower() or '(no extension)'
                counts[suffix] = counts.get(suffix, 0) + 1
            parent_purpose = inherited['suggestion']['purpose'] if inherited else 'own-current'
            parent_root = ((inherited or {}).get('suggestion') or {}).get('inherited_from') or (
                (inherited or {}).get('subtrees', ['.'])[0])
            signal = _content_signal(counts) if parent_purpose == 'own-current' else None
            total_bytes = sum(r[1] for r in children)
            if signal:
                suggestion = dict(purpose=signal[0], reasons=[signal[1]])
            else:
                suggestion = dict(purpose=parent_purpose, inherited_from=parent_root,
                                  reasons=['inherited folder suggestion; a person may override it'])
                inherited_meta[rel] = dict(inherited_from=parent_root, purpose=parent_purpose,
                                           bytes=total_bytes, file_counts=counts)
            node = dict(key=rel, subtrees=[rel], file_counts=counts, bytes=total_bytes, suggestion=suggestion)
            item_id = 'folder-' + digest([str(root), rel])[:24]
            # Clean inherited=True subfolders only stay in survey metadata unless already staged/split
            # or flagged by a content signal (FND-40 / D17).
            if signal is not None or _is_preserved_card(known(rel)):
                proposals.append(node)
                idx = len(proposals) - 1
            else:
                idx = len(proposals)
            by_subtree.setdefault(rel, []).append((idx, node))

        path = self.vault.librarian / 'folder-surveys.json'
        surveys = json.loads(path.read_text(encoding='utf-8')) if path.is_file() else {}
        surveys[found.canonical_root] = dict(fingerprint=found.fingerprint,
            inventory_evidence=record.id, credential_refusals=found.credential_refusals,
            excluded=auto_excluded, inherited=inherited_meta)
        atomic_write_text(path, json.dumps(surveys, indent=1))
        named = set()                                    # one card per folder, whoever proposed it
        for part in proposals:
            rel = (part.get('subtrees') or ['.'])[0] or '.'
            if credential_path(rel) or generated_path(rel): continue
            selected = subtrees.rows(rel)
            fp = digest(selected); item_id = 'folder-' + digest([str(root), rel])[:24]
            # A folder can be proposed twice (a partition and an exclusion naming it): the second
            # card had the first's id, and the duplicate check, keyed by id, failed the whole survey.
            if item_id in named: continue
            named.add(item_id)
            old = known(rel)
            decided = bool(old and (old.get('status') == 'accepted' or old.get('decision')))
            change = None
            if old and old['folder_fingerprint'] != fp:
                # Decided subfolders track their own changes; they never re-ask the parent.
                skip = [d for d in decided_paths if d != rel and (rel == '.' or d.startswith(rel + '/'))]
                before_rows = previous_rows(self.vault, old)
                change = classify_change(before_rows, selected, rel=rel, skip=skip)
                # Whether the decision covered files of its own, or rested on its decided subfolders
                # alone (a root of classified folders). Policy acceptance reads it.
                change['had_own_files'] = bool(_change_files(before_rows, rel, skip)) if before_rows is not None else True
            tracked = old is not None and (change is None or change['kind'] in TRACKED_CHANGES)
            # Keep a decision across a re-survey that changed nothing a review is for: unchanged
            # content, files that moved (same size and time) or files removed. Flag it yellow.
            sug = part.get('suggestion') if isinstance(part.get('suggestion'), dict) else {}
            conflict = bool(part.get('conflict') or sug.get('conflict'))
            ambiguous = bool(part.get('ambiguous') or sug.get('ambiguous'))
            auto_children = list(part.get('auto_classified_children') or sug.get('auto_classified_children') or [])
            if decided and tracked:
                if change is not None:
                    if change['kind'] != 'unchanged':
                        old['change'] = change_record(change, flag='yellow',
                                                      previous_fingerprint=old['folder_fingerprint'])
                    old['folder_fingerprint'] = fp
                old['survey_fingerprint'] = found.fingerprint
                old['conflict'] = conflict
                old['ambiguous'] = ambiguous
                old['auto_classified_children'] = auto_children
                folder_intake.prepare_card(self.vault, old, selected, old)
                self.store.save(old); cards.append(old); continue
            purpose = part['suggestion']['purpose']
            # One graph per project and stratum (Geo-Grapher keeps one stratum per graph, which its
            # ranking and third-party rules rely on); never one graph per folder.
            graph = suggested_graph(self.vault.title, root.name, purpose, third_party_scope(self.vault),
                                    observed_modality(part))
            if not self.config.get('enabled') and not self.applier and not self.planner:
                graph = ''
            inherited_from = part['suggestion'].get('inherited_from')
            card = dict(id=item_id, kind='folder', status='staged', name=rel, path=rel,
                source_root=str(root), folder_fingerprint=fp, survey_fingerprint=found.fingerprint,
                file_counts=part['file_counts'], bytes=part['bytes'], suggested_purpose=purpose,
                suggested_graph=graph, reasons=part['suggestion']['reasons'], partition=part,
                inherited=inherited_from is not None, inherited_from=inherited_from,
                conflict=conflict, ambiguous=ambiguous, auto_classified_children=auto_children,
                authorship=None, authorship_resolution='unclassified',
                description=dict(state='awaiting_model_draft', text='', draft=True, authorship='generated'),
                previous_decision=old.get('decision') if old else None)
            if old is not None:
                held = (old.get('sensitivity') or {}).get('sensitivity') == 'review_required'
                if tracked:
                    # The Clerk's check described this same content: keep it (2026-11-17: a re-survey
                    # cleared seven held repositories' review flags).
                    for key in ('sensitivity', 'description'):
                        if old.get(key) is not None:
                            card[key] = old[key]
                elif held:
                    # Only a person lifts a hold; changed content keeps it until they decide.
                    card['sensitivity'] = dict(old['sensitivity'], reason=str(old['sensitivity'].get('reason') or '')
                                               + ' (kept after the content changed; a person decides)')
                if change is not None and change['kind'] != 'unchanged':
                    card['change'] = change_record(change, flag='yellow' if tracked else 'review',
                                                   previous_fingerprint=old['folder_fingerprint'])
            folder_intake.prepare_card(self.vault, card, selected, old)
            self.store.add(card); cards.append(card)
        followed = follow_moves(self.vault, root, moved)
        # A vanished folder must not leave an accepted, invisible stale decision.
        live = {c['id'] for c in cards}
        live_paths = {c['path']: c['id'] for c in cards}
        folder_dir = self.store.folder('folder')
        for old in existing.values():
            if old['source_root'] in ours and old['id'] not in live:
                twin = live_paths.get(old['path'])
                if twin is not None:
                    # The same folder under the other spelling of this root is the live card, and it
                    # carries this one's decision, hold and description. An undecided copy only asked
                    # the same question twice; a decided one is kept, out of the queue, for the record.
                    if _decided(old):
                        old.update(status='deferred', stale_reason=f'the same folder is {twin}',
                                   retired_by_survey=found.fingerprint)
                        self.store.save(old)
                    else:
                        (folder_dir / f"{old['id']}.json").unlink(missing_ok=True)
                    continue
                if not _is_preserved_card(old) and _is_legacy_noise_card(old):
                    (folder_dir / f"{old['id']}.json").unlink(missing_ok=True)
                else:
                    # Say what happened: the folder is gone, or it is still there and the survey now
                    # leaves it out (2026-12-18: 13-Quarantine-... was still on disk, auto-excluded,
                    # and its card said 'folder no longer present').
                    rel = old['path']
                    present = rel == '.' or any(r[0].rstrip('/') == rel for r in found.entries)
                    reason = ('the survey now leaves this folder out' + (' as excluded' if rel in excluded_rels else '')
                              if present else 'folder no longer present')
                    old.update(status='deferred', stale_reason=reason, retired_by_survey=found.fingerprint)
                    self.store.save(old)
        if self.store.folder('folder').is_dir():
            self.store.summaries('folder')
        return dict(enabled=True, cards=cards, duplicates=folder_intake.duplicates(cards),
                    survey_fingerprint=found.fingerprint, moved_files=len(moved), followed_sources=followed,
                    credential_refusals=found.credential_refusals)

    def split_subfolder(self, source_root, rel: str):
        """Materialize an explicit reviewable card for a clean inherited or auto-excluded subfolder."""
        from . import folder_intake
        clean_rel = str(rel or '').strip().replace('\\', '/').strip('/')
        if not clean_rel or clean_rel == '.' or '..' in Path(clean_rel).parts:
            raise ValueError('SUBFOLDER_PATH: choose a relative subfolder inside the surveyed root')
        if credential_path(clean_rel) or generated_path(clean_rel):
            raise ValueError('SUBFOLDER_FORBIDDEN: credential or generated paths cannot be staged')
        found = self.surveyor(str(source_root))
        root = Path(found.canonical_root)
        item_id = 'folder-' + digest([str(root), clean_rel])[:24]
        existing = {c['id']: c for c in self.list()}
        if item_id in existing:
            return existing[item_id]
        dir_marker = clean_rel + '/'
        exists_in_entries = any(r[0] == dir_marker or r[0].startswith(dir_marker) for r in found.entries)
        if not exists_in_entries:
            raise ValueError(f'FOLDER_NOT_FOUND: {clean_rel!r} is not in {found.canonical_root}')
        selected = Subtrees(found.entries).rows(clean_rel)
        eligible_names = {r[0] for r in folder_intake.eligible(found.entries)}
        children = [r for r in selected if r[0] in eligible_names and r[0].startswith(dir_marker)
                    and r[1] >= 0 and not r[0].endswith('/')]
        counts = {}
        for child in children:
            suffix = Path(child[0]).suffix.lower() or '(no extension)'
            counts[suffix] = counts.get(suffix, 0) + 1
        by_path = {c['path']: c for c in existing.values() if c['source_root'] == str(root)}
        parts = clean_rel.split('/')
        parent_card = None
        for depth in range(len(parts) - 1, 0, -1):
            cand = '/'.join(parts[:depth])
            if cand in by_path:
                parent_card = by_path[cand]
                break
        if parent_card is None:
            parent_card = by_path.get('.')
        parent_rel = parent_card['path'] if parent_card is not None else '.'
        parent_purpose = ((parent_card.get('decision') or {}).get('purpose')
                          or parent_card.get('suggested_purpose')) if parent_card else 'own-current'
        surveys_path = self.vault.librarian / 'folder-surveys.json'
        surveys = json.loads(surveys_path.read_text(encoding='utf-8')) if surveys_path.is_file() else {}
        survey_meta = surveys.get(found.canonical_root, {})
        excluded_entry = next((e for e in survey_meta.get('excluded', []) if isinstance(e, dict) and e.get('rel') == clean_rel), None)
        signal = _content_signal(counts) if parent_purpose == 'own-current' and excluded_entry is None else None
        if excluded_entry is not None:
            purpose = 'exclude'
            reasons = [f"explicit split of excluded folder ({excluded_entry.get('reason', 'excluded')})"]
        elif signal:
            purpose, reasons = signal[0], [signal[1]]
        else:
            purpose = parent_purpose
            reasons = ['explicit subfolder split; a person may review or override']
        total_bytes = sum(r[1] for r in children)
        partition = dict(key=clean_rel, subtrees=[clean_rel], file_counts=counts, bytes=total_bytes,
                         suggestion=dict(purpose=purpose, reasons=reasons))
        graph = suggested_graph(self.vault.title, root.name, purpose, third_party_scope(self.vault),
                                observed_modality(partition))
        card = dict(
            id=item_id, kind='folder', status='staged', name=clean_rel, path=clean_rel,
            source_root=str(root), folder_fingerprint=digest(selected), survey_fingerprint=found.fingerprint,
            file_counts=counts, bytes=total_bytes, suggested_purpose=purpose, suggested_graph=graph,
            reasons=reasons, partition=partition, inherited=False, inherited_from=None, split_from=parent_rel,
            authorship=None, authorship_resolution='unclassified',
            description=dict(state='awaiting_model_draft', text='', draft=True, authorship='generated'),
            previous_decision=None,
        )
        folder_intake.prepare_card(self.vault, card, selected, None)
        self.store.add(card)
        return card

    def prune_legacy_noise(self, *, dry_run: bool = True, fingerprint: str = "") -> dict:
        """Preview or quarantine legacy cards with an exact-byte recovery journal."""
        from uuid import uuid4

        folder = self.store.folder('folder')
        populations = {name: [] for name in ('candidates', 'preserved_by_decision_or_history',
                                           'active_genuine_review', 'malformed')}
        candidate_rows = []
        reviewed = []
        reasons = {}
        unqualified = []
        preserved = 0
        for path in sorted(folder.glob("*.json")):
            try:
                if path.is_symlink():
                    raise ValueError("card is a link")
                raw = path.read_bytes()
                digest = hashlib.sha256(raw).hexdigest()
                card = json.loads(raw)
                self.store._item_id(path.stem)
                self.store.validate_item(card, path.stem, 'folder')
            except (ValueError, TypeError, OSError):
                populations['malformed'].append(path.name)
                reasons[path.name] = 'invalid or unreadable card'
                reviewed.append([path.name, 'malformed'])
                continue
            keep = _is_preserved_card(card)
            preserved += keep
            if not keep and _is_legacy_noise_card(card):
                bucket = 'candidates'
                candidate_rows.append({'id': path.stem, 'from': path.relative_to(self.vault.root).as_posix(),
                                       'sha256': digest})
            elif any(card.get(field) for field in ('decision', 'previous_decision', 'history', 'split_from')) or (
                    card.get('status') in ('accepted', 'rejected')) or _retired_by_survey(card):
                bucket = 'preserved_by_decision_or_history'
            else:
                bucket = 'active_genuine_review'
            populations[bucket].append(path.stem)
            if bucket == 'candidates':
                reasons[path.stem] = ('inherited legacy card' if card.get('inherited') is True
                                      else 'auto-excluded legacy card')
            elif bucket == 'preserved_by_decision_or_history':
                reasons[path.stem] = (f"retired by a survey: {card.get('stale_reason')}" if _retired_by_survey(card)
                                      and not card.get('decision') else
                                      'person decision, recorded history, split or completed status')
            elif card.get('conflict') is True or card.get('ambiguous') is True:
                reasons[path.stem] = 'recorded structural conflict or ambiguity'
            else:
                reasons[path.stem] = 'retained; structural ambiguity not established by the card'
                unqualified.append(path.stem)
            reviewed.append([path.name, bucket, digest])

        plan_hash = hashlib.sha256(json.dumps(reviewed, separators=(',', ':')).encode()).hexdigest()
        counts = {name: len(items) for name, items in populations.items()}
        out: dict = {'dry_run': dry_run, 'candidates': len(candidate_rows), 'removed': 0,
                     'preserved': preserved, 'remaining': len(reviewed), 'total': len(reviewed),
                     'candidate_ids': populations['candidates'], 'buckets': counts,
                     'card_ids_by_bucket': populations, 'reason_by_id': reasons,
                     'unqualified_ids': unqualified, 'qualification_complete': not unqualified,
                     'fingerprint': plan_hash}
        if not dry_run and not fingerprint:
            raise ValueError('FOLDER_PRUNE_PLAN_REQUIRED: preview this exact cleanup first')
        if fingerprint and fingerprint != plan_hash:
            raise ValueError('FOLDER_PRUNE_PLAN_STALE')
        if dry_run or not candidate_rows:
            return out
        if unqualified:
            raise ValueError('FOLDER_PRUNE_UNQUALIFIED: some retained cards require a fresh structural review')
        quarantine = self.vault.librarian / 'quarantine' / f'folder-prune-{uuid4().hex}'
        quarantine.mkdir(parents=True, exist_ok=False)
        atomic_write_text(quarantine / 'manifest.json', json.dumps(
            {'version': 1, 'created_at': now_iso(), 'reason': 'FND-40 legacy unreviewed folder cards',
             'fingerprint': plan_hash, 'cards': candidate_rows}, indent=2))
        for row in candidate_rows:
            src = folder / f"{row['id']}.json"
            if src.is_symlink() or hashlib.sha256(src.read_bytes()).hexdigest() != row['sha256']:
                raise ValueError(f"FOLDER_PRUNE_PLAN_STALE: {src.name}; journal is {quarantine.name}")
            src.rename(quarantine / src.name)
        out.update(removed=len(candidate_rows), remaining=len(reviewed) - len(candidate_rows),
                   quarantine=quarantine.relative_to(self.vault.root).as_posix())
        return out

    def restore_legacy_noise(self, journal: str) -> dict:
        """Restore moved files, including after an interrupted prune or restore."""
        if not re.fullmatch(r'folder-prune-[0-9a-f]{32}', journal):
            raise ValueError('invalid folder-prune journal name')
        quarantine = self.vault.librarian / 'quarantine' / journal
        if quarantine.is_symlink():
            raise ValueError('linked folder-prune journal')
        manifest_path = quarantine / 'manifest.json'
        if manifest_path.is_symlink():
            raise ValueError('linked folder-prune manifest')
        manifest = json.loads(manifest_path.read_bytes())
        if manifest.get('version') != 1 or not isinstance(manifest.get('cards'), list):
            raise ValueError('invalid folder-prune manifest')
        folder = self.store.folder('folder')
        moves = []
        seen = set()
        for row in manifest['cards']:
            card_id = self.store._item_id(row['id'])
            src, dst = quarantine / f"{card_id}.json", folder / f"{card_id}.json"
            if card_id in seen or src.is_symlink() or dst.is_symlink():
                raise ValueError(f'invalid restore source or destination: {card_id}')
            seen.add(card_id)
            if dst.exists() == src.exists():
                raise ValueError(f'conflicting or missing card: {card_id}')
            existing = src if src.exists() else dst
            if hashlib.sha256(existing.read_bytes()).hexdigest() != row['sha256']:
                raise ValueError(f'card digest changed: {card_id}')
            if existing == src:
                moves.append((src, dst))
        folder.mkdir(parents=True, exist_ok=True)
        for src, dst in moves:
            src.rename(dst)
        return {'restored': len(moves), 'already_present': len(seen) - len(moves),
                'journal': journal}

    def approve_batch(self, item_ids, *, person=False):
        """Queue one bounded exact set; the existing batch processes, not accepts."""
        if not person:
            raise ValueError('PERSON_CONFIRMS: a person starts folder processing')
        if not isinstance(item_ids, list) or not 1 <= len(item_ids) <= 100 or len(set(item_ids)) != len(item_ids):
            raise ValueError('FOLDER_BATCH: choose 1-100 distinct cards')
        cards = [self.store.load(key) for key in item_ids]
        for card in cards:
            if card['kind'] != 'folder' or card['status'] not in {'staged', 'deferred', 'partial', 'failed'}:
                raise ValueError('FOLDER_BATCH: only waiting folder cards can be approved')
            if (card.get('sensitivity') or {}).get('sensitivity') == 'review_required':
                raise ValueError('SENSITIVITY_REVIEW: review this card individually as a person')
            if card.get('suggested_purpose') not in {'own-current', 'own-legacy', 'own-docs',
                                                    'research-docs', 'third-party', 'exclude'}:
                raise ValueError('FOLDER_BATCH: ambiguous classification needs individual review')
            self.validate(card)
        for card in cards:
            card.update(status='approved')
            self.store.save(card)
        return dict(approved=item_ids, next='Start process_approved; acceptance remains separate')

    def validate(self, card):
        from .folder_intake import validate_card
        found = deploy_survey.survey(card['source_root'], geographer={'enabled': False})
        rel = card['path']
        rows = [r for r in found.entries if rel == '.' or r[0].rstrip('/') == rel or r[0].startswith(rel + '/')]
        if found.partial or found.unreadable or found.stops or digest(rows) != card['folder_fingerprint']:
            raise ValueError('FOLDER_STALE: survey and review this card again')
        validate_card(self.vault, card, rows)

    def draft(self, item_id, endpoint, *, approved=False, persist=True):
        if not approved: raise ValueError('SPEND_APPROVAL_REQUIRED')
        if endpoint is None: raise ValueError('CLERK_UNAVAILABLE')
        from . import clerk
        if not isinstance(endpoint, clerk.Scripted) and not production_drafting(self.vault):
            raise ValueError('FOLDER_DRAFT_DISABLED: owner approval of a qualified Clerk route is required')
        card = self.store.load(item_id)
        # Only metadata reaches the Clerk, including for third-party folders. No graph/source bodies.
        # The total is given, not left to the model: summing 30 extension counts, the Clerk
        # stated 2,211 files for 2,292 and the provenance check refused it (2026-11-16).
        payload = dict(path=card['path'], files=sum(card['file_counts'].values()),
                       file_counts=card['file_counts'], bytes=card['bytes'])
        kind = clerk.Kind('folder_brief', 'describe folder inventory metadata without inferring source behaviour',
            {'type': 'object', 'required': ['description'], 'properties': {
                'description': {'type': 'string', 'maxLength': 400}}}, max_tokens=320)
        results = clerk.run([clerk.Task(kind, json.dumps(payload), 'Describe this inventory in one sentence.'),
                             clerk.sensitivity(json.dumps(payload))], endpoint)
        result = results[0]
        if not result.ok:
            # The Clerk's own status and problem, about its reply's shape (only folder metadata was
            # sent): on 16 November ten folder drafts failed as a bare FOLDER_DRAFT_FAILED (W-BAT-01).
            problem = ' '.join(str(getattr(result, 'problems', '') or '').split())[:200]
            raise ValueError(f"FOLDER_DRAFT_FAILED: {result.status}{': ' + problem if problem else ''}")
        from . import provenance
        claims = provenance.check_sections(self.vault, {'Description': result.value['description']},
            {'evidence': [e['id'] for e in card.get('evidence', [])]})
        if any(r['outcome'] == 'contradicted' for r in claims):
            raise ValueError('FOLDER_PROVENANCE: description contradicts its inventory')
        if len(results) < 2 or not results[1].ok:
            raise ValueError('FOLDER_SENSITIVITY: review is incomplete')
        held = (card.get('sensitivity') or {}).get('sensitivity') == 'review_required'
        if held and results[1].value.get('sensitivity') != 'review_required':
            # Only a person lifts a hold. A later check that sees nothing sensitive is recorded
            # beside it, never in its place (2026-11-17: a re-check passed a held repository as
            # normal and a policy pass then accepted it).
            card['sensitivity'] = dict(card['sensitivity'], later_check=results[1].value)
        else:
            card['sensitivity'] = results[1].value
        card['description'] = dict(state='model_draft', text=result.value['description'], draft=True,
                                   authorship='generated', provenance=claims)
        if persist:
            self.commit(lambda: self.store.save(card))
        return card

    def accept(self, item_id, fingerprint, *, purpose, graph, person=False, description=None, authorship=None):
        if not person: raise ValueError('PERSON_CONFIRMS: only the folder review UI can accept a folder')
        if purpose not in PURPOSES: raise ValueError('FOLDER_PURPOSE: choose a listed purpose')
        from .access import AUTHORSHIP, PURPOSE_AUTHORSHIP
        derived = PURPOSE_AUTHORSHIP.get(purpose)
        if purpose == 'exclude':
            authorship = None
        elif derived:
            if authorship is not None and authorship != derived:
                raise ValueError('FOLDER_AUTHORSHIP: this purpose determines its authorship')
            authorship = derived
        elif authorship not in AUTHORSHIP:
            raise ValueError('FOLDER_AUTHORSHIP: data and logs/transcripts require an explicit authorship choice')
        if purpose != 'exclude' and (not isinstance(graph, str) or not graph.strip() or len(graph) > 120):
            raise ValueError('FOLDER_GRAPH: choose a graph label')
        card = self.store.load(item_id)
        if card['kind'] != 'folder' or fingerprint != card['folder_fingerprint']:
            raise ValueError('FOLDER_STALE: review this card again')
        found = self.surveyor(card['source_root'])
        rel = card['path']; rows = [r for r in found.entries if rel == '.' or r[0].rstrip('/') == rel or r[0].startswith(rel + '/')]
        if found.partial or found.unreadable or digest(rows) != fingerprint:
            raise ValueError('FOLDER_STALE: the folder changed; survey again')
        from .folder_intake import validate_card
        validate_card(self.vault, card, rows)
        description = description if description is not None else card['description']['text']
        if description is not None:
            from . import provenance
            if not isinstance(description, str) or len(description) > 400:
                raise ValueError('FOLDER_DESCRIPTION: limit the description to 400 characters')
            claims = provenance.check_sections(self.vault, {'Description': description},
                {'evidence': [e['id'] for e in card['evidence']]})
            if any(r['outcome'] == 'contradicted' for r in claims):
                raise ValueError('FOLDER_PROVENANCE: description contradicts its inventory')
        candidate = dict(card, decision=dict(purpose=purpose, authorship=authorship, graph=(graph or '').strip(),
                         description=description if description is not None else card['description']['text'],
                         accepted_by='person', accepted_at=now_iso()), status='accepted')
        candidate.update(authorship=authorship, authorship_resolution='declared' if authorship else 'excluded')
        all_cards = [c for c in self.list() if c['id'] != item_id] + [candidate]
        selected = [c for c in all_cards if c['status'] == 'accepted' and c.get('decision')]
        surveys = {found.canonical_root: found}
        targets = _target_groups_for([(card, candidate)], selected)
        rebuilt = set(targets)
        # With no target groups Geo-Grapher rebuilds every group, so every read folder is checked.
        everything = not targets and bool(card.get('application'))
        for member in selected:
            if (member.get('decision') or {}).get('purpose') == 'exclude' and member['id'] != item_id:
                # An excluded folder is never read, so a change inside it cannot make a graph
                # stale. Checking it let one churning folder block every accept in the library
                # (one once refused six unrelated decisions on another drive).
                continue
            if not everything and member['id'] != item_id and (member.get('decision') or {}).get('graph') not in rebuilt:
                # Only the graphs this decision rebuilds read their members now. Checking every
                # accepted folder in the library let one changing repository, or one folder moved
                # away, refuse every decision on every other root (one busy repository, a detached
                # drive and some moved folders once blocked ten waiting cards on another
                # drive). Those folders are checked
                # when their own graph is rebuilt.
                continue
            source_root = member['source_root']
            if source_root not in surveys:
                surveys[source_root] = self.surveyor(source_root)
            checked = surveys[source_root]; relative = member['path']
            entries = [r for r in checked.entries if relative == '.' or r[0].rstrip('/') == relative or r[0].startswith(relative + '/')]
            if checked.partial or checked.unreadable or checked.stops or digest(entries) != member['folder_fingerprint']:
                raise ValueError(f'FOLDER_STALE: accepted folder {relative} changed; survey again before applying any group')
            validate_card(self.vault, member, entries)
        # Persist the read barrier before ingestion; a failed graph build cannot enable writes.
        request = dict(library=str(self.vault.root), decisions=selected, inventory=inventory(found),
                       withheld=withheld_paths(all_cards, selected))
        if targets:
            request['target_groups'] = targets
        should_apply = bool(targets) or bool(card.get('application'))
        card.update(status='processing', pending_decision=candidate['decision'])
        self.commit(lambda: (self._root_access(candidate), self.store.save(card)))
        try:
            result = self._apply(request) if should_apply else {}
        except Exception:
            card.update(status='failed', failure='graph application failed; read-only barrier retained')
            self.commit(lambda: self.store.save(card)); raise
        candidate['application'] = result; candidate.pop('pending_decision', None)
        from .folder_intake import accepted_record

        def finish():
            accepted_record(self.vault, candidate)
            self._root_access(candidate)
            self.store.save(candidate)
        self.commit(finish); return candidate

    # Unambiguous purposes an agent may accept as suggested under promotion.mode = agent.
    POLICY_PURPOSES = frozenset({'own-current', 'own-legacy', 'own-docs', 'research-docs', 'third-party', 'exclude'})

    def accept_by_policy(self, source_root):
        """Accept every unambiguous, non-sensitive staged card under one source root as suggested.

        The orchestration rule: with ``promotion.mode = agent`` the
        library accepts what can be inferred, and only sensitive or un-inferable folders wait
        for a person. One survey and one graph application cover the whole set, because a
        large project cannot afford a full re-survey and graph rebuild per card. A person's
        decision is never replaced, and nothing is changed from its suggestion.
        """
        if str(self.vault.setting('promotion', 'mode') or 'person') != 'agent':
            raise ValueError('PROMOTION_MODE: policy acceptance needs promotion.mode = agent for this library')
        from .access import PURPOSE_AUTHORSHIP
        from .folder_intake import accepted_record, validate_card
        found = self.surveyor(str(source_root))
        if found.partial or found.unreadable:
            raise ValueError('FOLDER_STALE: the folder could not be read completely; survey again')
        root = found.canonical_root
        accepted, held, chosen, covered = [], [], [], 0
        by_path = {c['path']: c for c in self.list() if c['kind'] == 'folder' and c['source_root'] == root}

        def ancestry(rel):
            """owner_created or third_party from the nearest ancestor whose purpose implies it, else None."""
            parts = rel.split('/')
            for depth in range(len(parts) - 1, -1, -1):
                parent = by_path.get('/'.join(parts[:depth]) or '.')
                if parent is None:
                    continue
                purpose = (parent.get('decision') or {}).get('purpose') or parent['suggested_purpose']
                if purpose in PURPOSE_AUTHORSHIP:
                    return PURPOSE_AUTHORSHIP[purpose]
            return None

        def excluded_above(rel):
            """True when an ancestor is excluded, by a decision or by this pass (2026-11-16):
            nothing under an excluded folder is ever ingested, so it needs no card of its own."""
            parts = rel.split('/') if rel != '.' else []
            for depth in range(len(parts) - 1, -1, -1):
                parent = by_path.get('/'.join(parts[:depth]) or '.')
                purpose = ((parent or {}).get('decision') or {}).get('purpose')
                if purpose:
                    return purpose == 'exclude'
            return False

        def linked(rel):
            """The folder, or a folder between it and the root, is a link or junction: never
            followed (a junction can point anywhere, even outside the root)."""
            base = Path(os.path.realpath(root)); path = Path(root); expected = base
            for part in ([] if rel == '.' else rel.split('/')):
                path, expected = path / part, expected / part
                if path.is_symlink() or os.path.normcase(os.path.realpath(path)) != os.path.normcase(str(expected)):
                    return True
            return False

        subtrees = Subtrees(found.entries)
        pending = [c for c in self.list() if c['kind'] == 'folder' and c['source_root'] == root
                   and c['status'] != 'accepted' and not c.get('decision')]
        for card in sorted(pending, key=lambda c: (c['path'] != '.', c['path'].count('/'), c['path'])):
            if excluded_above(card['path']):
                covered += 1                                 # under an excluded folder
                continue
            if card.get('inherited'):
                covered += 1                                 # its parent's decision covers it
                continue
            rel = card['path']; purpose = card['suggested_purpose']
            rows = subtrees.rows(rel)
            reason = None
            sensitivity = (card.get('sensitivity') or {}).get('sensitivity')
            # Content that changed after a decision is decided again by policy only where that cannot
            # conflict with the decision (a root accepted as suggested stays
            # accepted while its changed content raises no conflict). A person's
            # decision is never replaced; and a decision that rested on its decided subfolders alone
            # (a root holding no files of its own) does not extend to files that now sit in it.
            earlier = card.get('previous_decision') or {}
            changed = (card.get('change') or {})
            if earlier and changed.get('kind') == 'content':
                if earlier.get('accepted_by') == 'person':
                    reason = 'changed: its content changed after a person decided it; a person decides it again'
                elif changed.get('had_own_files') is False:
                    reason = ('changed: files now sit directly in this folder, whose decision rested on its '
                              'decided subfolders; a person decides them')
            if reason:
                pass                                         # held above, before the other checks
            elif linked(rel):
                reason = 'link: a link or junction is never followed; a person decides it'
            elif sensitivity == 'review_required':
                reason = 'sensitive: a person reviews this folder'
            elif sensitivity != 'normal' and purpose != 'exclude':      # excluded folders are never ingested
                reason = 'sensitivity not yet checked: run the folder check (Clerk) first'
            elif purpose not in self.POLICY_PURPOSES and not ancestry(rel):
                reason = f'{purpose}: authorship cannot be inferred; a person chooses it'
            elif digest(rows) != card['folder_fingerprint']:
                reason = 'stale: the folder changed since the survey'
            else:
                try:
                    validate_card(self.vault, card, rows)
                except ValueError as exc:
                    reason = f'validation: {str(exc)[:160]}'
            if reason:
                held.append(dict(id=card['id'], path=rel, reason=reason)); continue
            authorship = None if purpose == 'exclude' else PURPOSE_AUTHORSHIP.get(purpose)
            rule = 'unambiguous suggestion, not sensitive'
            if purpose not in self.POLICY_PURPOSES:
                authorship = ancestry(rel)
                rule = 'data/logs authorship inferred from its nearest classified ancestor folder'
            by_path[rel] = dict(card, decision=dict(purpose=purpose))   # children see it this pass
            chosen.append(dict(card, decision=dict(purpose=purpose, authorship=authorship,
                graph='' if purpose == 'exclude' else suggested_graph(
                    self.vault.title, Path(root).name, purpose,
                    third_party_scope(self.vault),
                    observed_modality(card.get('partition'))),  # never a stale suggestion
                description=card['description']['text'],
                accepted_by='agent-policy', accepted_at=now_iso(),
                policy=dict(mode='agent', rule=rule)),
                status='accepted', authorship=authorship,
                authorship_resolution='declared' if authorship else 'excluded'))
        if chosen:
            manifest = content_roots.manifest_path(self.vault.root)
            before = manifest.read_bytes() if manifest.is_file() else None

            def barrier():
                for candidate in chosen:
                    self._root_access(candidate)             # read barrier before any ingestion
            self.commit(barrier)
            ids = {c['id'] for c in chosen}
            listed = self.list()
            listed_by_id = {c['id']: c for c in listed}
            selected = [c for c in listed if c['id'] not in ids and c['status'] == 'accepted' and c.get('decision')] + chosen
            targets = _target_groups_for([(listed_by_id.get(c['id']), c) for c in chosen], selected)
            request = dict(library=str(self.vault.root), decisions=selected, inventory=inventory(found),
                           withheld=withheld_paths([c for c in listed if c['id'] not in ids], selected))
            if targets:
                request['target_groups'] = targets
            should_apply = bool(targets) or any((listed_by_id.get(c['id']) or {}).get('application') for c in chosen)
            try:
                result = self._apply(request) if should_apply else {}
            except Exception:
                # Nothing was accepted, so no folder it would have attached may stay attached
                # (2026-11-17: a failed build left the new roots in the manifest).
                def restore():
                    if before is None:
                        manifest.unlink(missing_ok=True)
                    else:
                        atomic_write_text(manifest, before.decode('utf-8'))
                self.commit(restore)
                raise

            def finish():
                for candidate in chosen:
                    candidate['application'] = result
                    accepted_record(self.vault, candidate)
                    self.store.save(candidate)
            self.commit(finish)
            accepted.extend(c['path'] for c in chosen)
        return dict(accepted=sorted(accepted), held=sorted(held, key=lambda h: h['path']), covered=covered,
                    rule='promotion.mode = agent: unambiguous, not sensitive, unchanged suggestion')

    def _root_access(self, card):
        root = Path(card['source_root']); target = root if card['path'] == '.' else root / card['path']
        attached = not target.resolve().is_relative_to(self.vault.root.resolve())
        purpose = card['decision']['purpose']
        access = 'read_only' if attached or purpose in READ_ONLY or card['decision'].get('authorship') == 'third_party' else 'read_write'
        data = content_roots.load(self.vault.root) or dict(version=1, mode='create',
            roots=[dict(path='.', access='read_write')], excludes=[])
        path = str(target) if attached else target.relative_to(self.vault.root).as_posix()
        data['roots'] = [r for r in data['roots'] if r['path'] != path]
        if purpose != 'exclude':
            data['roots'].append(dict(path=path, access=access, attached=attached,
                purpose=purpose, authorship=card['decision']['authorship'],
                folder_decision=card['id'], survey_fingerprint=card['survey_fingerprint'],
                description=card['decision'].get('description', ''), graph_label=card['decision'].get('graph', ''),
                evidence=[e['id'] for e in card.get('evidence', [])] +
                         ([card['accepted_evidence']] if card.get('accepted_evidence') else [])))
        else:
            data['excludes'] = sorted(set(data.get('excludes', [])) | {path})
        content_roots._write_json(content_roots.manifest_path(self.vault.root), data)


_DECISION_SNAPSHOT = threading.local()


def _auto_excluded_by_root(vault):
    path = vault.librarian / 'folder-surveys.json'
    if not path.is_file():
        return {}
    try:
        surveys = json.loads(path.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return {}
    if not isinstance(surveys, dict):
        return {}
    out = {}
    for root_str, report in surveys.items():
        if not isinstance(report, dict):
            continue
        for item in report.get('excluded') or []:
            rel = item.get('rel') if isinstance(item, dict) else str(item)
            if not rel or rel == '.':
                continue
            reason = item.get('reason', 'excluded') if isinstance(item, dict) else 'excluded'
            target = Path(root_str) / rel
            out[os.path.normcase(str(target))] = {
                'purpose': 'exclude',
                'authorship': 'excluded',
                'auto_excluded': True,
                'reason': reason,
            }
    return out


def _decisions_by_root(vault):
    by_root = _auto_excluded_by_root(vault)
    for card in StagingStore(vault).summaries('folder'):
        decision = card.get('decision_record')
        if not decision or not card.get('source_root'):
            continue
        root = Path(card['source_root']); root = root if card['path'] in ('.', None, '') else root / card['path']
        by_root[os.path.normcase(str(root))] = decision
    return by_root


@contextlib.contextmanager
def decision_snapshot(vault):
    """Read the folder decisions once for a run of `decision_for` calls on this thread.

    Labelling a result's provenance asks for the decision on every path it names; for the 15,543-card
    folder_overview that rebuilt the map 15,543 times (2026-12-03: the call took over ten minutes)."""
    if getattr(_DECISION_SNAPSHOT, 'held', None) is not None:
        yield                                          # an outer snapshot already covers this one
        return
    _DECISION_SNAPSHOT.held = (os.path.normcase(str(vault.root)), _decisions_by_root(vault))
    try:
        yield
    finally:
        _DECISION_SNAPSHOT.held = None


def decision_for(vault, path):
    """Deepest accepted folder decision wins. Stale/failed read barriers stay conservative.

    Read from the cached card summaries and looked up through the path's own parents: loading and
    resolving every card on each call (12,722 in one library) made every access check, and the
    index refresh before each search, slow (2026-11-18)."""
    path = resolved(path)
    snapshot = getattr(_DECISION_SNAPSHOT, 'held', None)
    by_root = snapshot[1] if snapshot and snapshot[0] == os.path.normcase(str(vault.root)) else _decisions_by_root(vault)
    for candidate in (path, *path.parents):
        decision = by_root.get(os.path.normcase(str(candidate)))
        if decision is not None:
            return decision
    return None


def refuse_write(vault, path):
    from .rules import Refusal
    decision = decision_for(vault, path)
    if decision and (decision['purpose'] in READ_ONLY | {'exclude'} or decision.get('authorship') == 'third_party'):
        raise Refusal('FOLDER_READ_ONLY', f'{path}: accepted folder is read-only or excluded')
    manifest = content_roots.load(vault.root) or {}
    matches = []
    for root in manifest.get('roots', []):
        folder = Path(root['path']); folder = folder if folder.is_absolute() else vault.root / folder
        if Path(path).resolve().is_relative_to(folder.resolve()): matches.append((len(folder.parts), root))
    if matches and max(matches, key=lambda item:item[0])[1].get('access') == 'read_only':
        raise Refusal('FOLDER_READ_ONLY', f'{path}: attached or read-only content root')
