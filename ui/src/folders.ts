import type { Api } from './api';
import { clear, h } from './dom';

const purposes = ['own-current', 'own-legacy', 'own-docs', 'research-docs', 'third-party',
  'data', 'logs/transcripts', 'exclude'];

// Like the Sources list, the folder list shows what is waiting by default; decided cards
// move to their own filter instead of staying in the queue. Kept across re-renders.
let folderFilter: 'waiting' | 'accepted' = 'waiting';

function formatFolderError(err: unknown): string {
  const raw = err instanceof Error ? err.message : String(err ?? 'Folder operation failed.');
  const stripped = raw
    .replace(/^(?:facts|capture|evidence):\s*/i, '')
    .replace(/^(?:FOLDER_REFERENCE|GEOGRAPHER_UNAVAILABLE):\s*/i, '')
    .trim();
  if (/\[WinError 2\]|FileNotFoundError|cannot find the path|no such file or directory/i.test(stripped)) {
    return 'Folder not found. Check that the folder path exists on this computer.';
  }
  return stripped ? stripped[0].toUpperCase() + stripped.slice(1) : 'Folder operation failed.';
}

/** The person's second trust tier. Suggestions and drafts never accept themselves.
 * `notice` is shown in the status line after a re-render; `onDecided` lets the host
 * refresh its waiting counts once a card has been accepted. */
export async function folderReview(api: Api, container: HTMLElement, notice = '',
                                   onDecided: () => void = () => {}): Promise<void> {
  const out = await api.get(`/api/folders/page?status=${encodeURIComponent(folderFilter)}&limit=50`);
  const rerender = (message = '') => folderReview(api, container, message, onDecided);
  const status = h('p', {role:'status'}, notice);
  const filter = h('select', {'aria-label':'Which folders', onchange: () => {
    folderFilter = filter.value as typeof folderFilter; void rerender();
  }}, h('option', {value:'waiting'}, 'Waiting for a person'), h('option', {value:'accepted'}, 'Accepted')) as HTMLSelectElement;
  filter.value = folderFilter;
  const source = h('input', {type:'text', class:'folder-path-input', 'aria-label':'Folder to survey', placeholder:'Full path to an attached source folder'}) as HTMLInputElement;
  const scan = h('button', {type:'button', class:'ghost', disabled:!out.enabled, onclick: async () => {
    if (!source.value.trim()) { status.textContent = 'Enter or paste a folder path first.'; source.focus(); return; }
    (scan as HTMLButtonElement).disabled = true; status.textContent = 'Surveying metadata…';
    try { await api.post('/api/folders/survey', {path:source.value.trim()}); await rerender(); }
    catch (e) { status.textContent = formatFolderError(e); }
    finally { (scan as HTMLButtonElement).disabled = false; }
  }}, 'Survey folders');
  const cleanupStatus = h('p', {role:'status'}, '');
  const restoreId = h('input', {type:'text', 'aria-label':'Cleanup journal', placeholder:'folder-prune journal name'}) as HTMLInputElement;
  const applyCleanup = h('button', {type:'button', class:'ghost', disabled:true}, 'Move previewed legacy cards') as HTMLButtonElement;
  let cleanupFingerprint = '';
  const previewCleanup = h('button', {type:'button', class:'ghost', onclick:async () => {
    applyCleanup.disabled = true; cleanupFingerprint = '';
    try {
      const plan = await api.post('/api/folders/prune/preview', {});
      const unresolved = (plan.unqualified_ids ?? []).length;
      const malformed = Number(plan.buckets?.malformed ?? 0);
      cleanupStatus.textContent = `${plan.candidates} cards can move; ${unresolved} retained cards need structural review; ${malformed} cards are malformed.`;
      if (plan.qualification_complete && plan.candidates > 0) {
        cleanupFingerprint = plan.fingerprint; applyCleanup.disabled = false;
      }
    } catch (e) { cleanupStatus.textContent = formatFolderError(e); }
  }}, 'Preview legacy cleanup');
  applyCleanup.onclick = async () => {
    applyCleanup.disabled = true;
    try {
      const result = await api.post('/api/folders/prune/apply', {fingerprint:cleanupFingerprint});
      restoreId.value = String(result.quarantine ?? '').split('/').pop() ?? '';
      cleanupStatus.textContent = `Moved ${result.removed} cards to reversible quarantine. Keep the journal name to restore them.`;
      cleanupFingerprint = '';
    } catch (e) { cleanupStatus.textContent = formatFolderError(e); }
  };
  const restoreCleanup = h('button', {type:'button', class:'ghost', onclick:async () => {
    if (!restoreId.value.trim()) { cleanupStatus.textContent = 'Enter the cleanup journal name.'; return; }
    try {
      const result = await api.post('/api/folders/prune/restore', {journal:restoreId.value.trim()});
      cleanupStatus.textContent = `Restored ${result.restored} cards.`; onDecided();
    } catch (e) { cleanupStatus.textContent = formatFolderError(e); }
  }}, 'Restore cleanup');
  const refused = out.credential_refusals ?? {count:0, paths:[]};
  const all = (out.cards ?? []) as any[];
  const waitingCount = Number(out.counts?.waiting ?? 0);
  const selected = new Set<string>();
  const approveBatch = h('button', {type:'button', class:'ghost', disabled: true,
    title: 'Select one or more waiting folder cards first',
    onclick: async () => {
    if (!selected.size) { status.textContent='Select folder cards first.'; return; }
    try {
      await api.post('/api/folders/approve-batch', {items:[...selected]});
      status.textContent='Selected for the description batch: start it in Staging. Nothing is decided yet; each folder is still accepted on its own.';
    } catch(e) { status.textContent=formatFolderError(e); }
  }}, 'Select for the description batch') as HTMLButtonElement;
  const syncBatchButtons = () => {
    approveBatch.disabled = selected.size === 0;
  };
  // Agent-mode orchestration: accept every unambiguous, sensitivity-checked card as suggested.
  const acceptPolicy = h('button', {type:'button', class:'ghost',
    disabled: !out.enabled || waitingCount === 0,
    title: !out.enabled ? 'Folder policy acceptance is unavailable.'
      : waitingCount === 0 ? 'No waiting folder cards to accept.'
      : 'Library promotion mode must be agent. Sensitive, unchecked, data and log folders stay for you.',
    onclick: async () => {
      if (!source.value.trim()) { status.textContent = 'Enter the surveyed folder first.'; source.focus(); return; }
      status.textContent = 'Accepting unambiguous folders…';
      try {
        const out = await api.post('/api/folders/accept-policy', {root: source.value.trim()});
        onDecided();
        await rerender(`Accepted ${out.accepted.length} as suggested; ${out.held.length} held for you.`);
      } catch (e) { status.textContent = formatFolderError(e); }
    }}, 'Accept unambiguous folders') as HTMLButtonElement;
  clear(container, h('h2', {}, 'Folder purposes'),
    h('p', {class:'note'}, 'Review suggested purpose and access before accepting. Attached sources remain read-only.'),
    out.geo_enabled === false ? h('p', {class:'note'}, 'Native folder review is available. Graph building requires a configured Geo-Grapher runtime.') : null,
    h('div', {class:'view-head'}, source, scan, approveBatch, acceptPolicy),
    h('details', {}, h('summary', {}, 'Legacy card cleanup'),
      h('p', {class:'note'}, 'Preview first. Cards are kept if their structural classification is not established.'),
      previewCleanup, applyCleanup, restoreId, restoreCleanup, cleanupStatus),
    h('div', {class:'folder-toolbar'}, filter, status),
    refused.count > 0
      ? h('details', {}, h('summary', {}, `${refused.count} credential-like paths refused — names only`),
          h('ul', {}, (refused.paths as string[]).map(path => h('li', {}, path))))
      : h('p', {class:'dim'}, 'No credential-like paths detected.'));
  const cards = h('div', {class:'folder-cards'}); container.append(cards);
  // Inherited cards remain separately reviewable as pages arrive.
  const inheritedCards = h('div', {class:'folder-cards'});
  const inheritedDetails = h('details', {class:'inherited-folders'},
    h('summary', {}, "Subfolders inherit their parent's suggestion — open to override"), inheritedCards);
  inheritedDetails.hidden = true;
  container.append(inheritedDetails);
  let visibleCount = 0;
  let nextCursor = String(out.next_cursor ?? '');
  const total = Number(folderFilter === 'accepted' ? out.counts?.accepted : out.counts?.waiting);
  const pageStatus = h('p', {class:'dim', 'aria-live':'polite'});
  const more = h('button', {type:'button', class:'ghost'}, 'Show next 50 folders') as HTMLButtonElement;
  const appendCard = (card: any): void => {
    const accepted = card.status === 'accepted';
    const cardPath = String(card.path ?? card.id ?? '');
    const article = h('article', {class:'folder-card', 'aria-label':cardPath});
    const include = h('input', {type:'checkbox', 'aria-label':`Select ${cardPath} for the description batch`,
      disabled:accepted || card.sensitivity?.sensitivity==='review_required',
      onchange:(event:Event)=>{
        if((event.target as HTMLInputElement).checked)selected.add(card.id);
        else selected.delete(card.id);
        syncBatchButtons();
      }});
    const purpose = h('select', {'aria-label':'Purpose'}, purposes.map(p => h('option', {value:p}, p))) as HTMLSelectElement;
    purpose.value = card.decision?.purpose ?? card.suggested_purpose ?? 'research-docs';
    const authorship = h('select', {'aria-label':'Authorship'},
      h('option', {value:''}, 'Choose authorship'),
      ...['owner_created', 'generated', 'third_party'].map(value => h('option', {value}, value))) as HTMLSelectElement;
    const derived: Record<string, string> = {'own-current':'owner_created', 'own-legacy':'owner_created',
      'own-docs':'owner_created', 'research-docs':'third_party', 'third-party':'third_party'};
    const updateAuthorship = () => {
      authorship.value = derived[purpose.value] ?? '';
      authorship.disabled = accepted || purpose.value === 'exclude' || !!derived[purpose.value];
    };
    updateAuthorship();
    if (!derived[purpose.value] && card.decision?.authorship) authorship.value = card.decision.authorship;
    purpose.addEventListener('change', updateAuthorship);
    const graph = h('input', {type:'text', 'aria-label':'Graph', maxlength:120}) as HTMLInputElement;
    graph.value = card.decision?.graph ?? card.suggested_graph ?? '';
    const description = h('textarea', {class:'f', 'aria-label':'Brief description', rows:2, maxlength:400}) as HTMLTextAreaElement;
    description.value = card.decision?.description ?? card.description?.text ?? '';
    // One meaning per state, from the Core (W-FOL-05): selected for the batch is not decided.
    const outcome = h('p', {role:'status'}, card.state_label ?? (accepted ? 'Decided and applied' : 'Waiting for a decision'));
    const accept = h('button', {type:'button', class:'primary', disabled:accepted, onclick: async () => {
      (accept as HTMLButtonElement).disabled = true; outcome.textContent = 'Applying the reviewed decision…';
      try {
        await api.post('/api/folders/accept', {id:card.id, folder_fingerprint:card.folder_fingerprint,
          purpose:purpose.value, graph:graph.value, description:description.value,
          authorship:authorship.value || null});
        onDecided();
        await rerender(`Accepted ${cardPath}. It now appears under Accepted.`);
      } catch (e) { outcome.textContent = formatFolderError(e); (accept as HTMLButtonElement).disabled = false; }
    }}, 'Accept folder decision');
    const draftStatus = h('p', {class:'note'}, accepted ? 'Person-reviewed description' :
      card.description?.state === 'model_draft' ? 'Draft — not accepted' : 'Awaiting a model draft — no model called');
    const approval = h('input', {type:'checkbox', 'aria-label':'Approve one paid folder draft'}) as HTMLInputElement;
    const draft = h('button', {type:'button', class:'ghost', disabled:accepted || !out.drafting_available, onclick: async () => {
      if (!approval.checked) { outcome.textContent = 'Approve the bounded model call first.'; return; }
      (draft as HTMLButtonElement).disabled = true;
      try {
        const updated = await api.post('/api/folders/draft', {id:card.id, approve_spend:true});
        description.value = updated.description.text; draftStatus.textContent = 'Draft — not accepted';
        outcome.textContent = 'Draft staged for your review'; approval.checked = false;
      } catch (e) { outcome.textContent = formatFolderError(e); }
      finally { (draft as HTMLButtonElement).disabled = accepted || !out.drafting_available; }
    }}, 'Draft from inventory metadata');
    article.append(h('h3', {}, cardPath), h('label', {}, include, ' Select for the description batch'),
      h('p', {class:'dim'}, String(card.source_root ?? '')),
      h('p', {class:'note'}, 'Inventory metadata observed; content not examined.'),
      h('p', {}, `${Number(card.bytes ?? 0).toLocaleString()} bytes · ` + Object.entries(card.file_counts ?? {}).map(([kind, n]) => `${kind}: ${n}`).join(' · ')),
      h('p', {class:'note'}, Array.isArray(card.reasons) ? (card.reasons as string[]).join('; ') : ''),
      h('label', {}, 'Purpose ', purpose), h('label', {}, 'Authorship ', authorship),
      h('label', {}, 'Graph ', graph), draftStatus,
    // The Core decides which folders can be queued (folder_overview's `queueable`), so the button and
    // the queue tool agree on every surface: own-docs was accepted by the tool but hidden here (M1a).
    ...(card.queueable === true ? [h('button', {type:'button', class:'ghost',
      title:'Queue the documents of this reference folder for intake as Sources (no model call until processing)',
      onclick: async () => {
        try {
          const root = cardPath === '.' ? card.source_root : `${card.source_root}/${cardPath}`;
          const out = await api.post('/api/folders/sources', {folder: root, limit: 200});
          outcome.textContent = `Queued ${out.queued} of ${out.documents} documents as Sources; ${out.remaining} remaining.`;
        } catch (e) { outcome.textContent = formatFolderError(e); }
      }}, 'Queue documents as Sources')] : []),
      h('label', {}, 'Brief description ', description),
      h('details', {}, h('summary', {}, 'Optional model draft'),
        h('p', {}, out.drafting_available
          ? 'Drafting is approved for this library ([folders] production_drafting). It checks inventory arithmetic and sensitivity; source text is never sent, and each draft is a paid Clerk call you approve below.'
          : 'Production drafting is disabled pending owner approval of a qualified Clerk. Drafting checks inventory arithmetic and sensitivity; source text is never sent.'),
        h('label', {}, approval, ' Approve one paid folder draft'), draft), outcome, accept);
    if (card.inherited && card.status !== 'accepted' && !card.decision) {
      inheritedDetails.hidden = false; inheritedCards.append(article);
    } else cards.append(article);
  };
  const appendPage = (items: any[]) => {
    for (const card of items) { appendCard(card); visibleCount++; }
    pageStatus.textContent = `Showing ${visibleCount} of ${total} folders.`;
    more.hidden = !nextCursor;
  };
  more.onclick = async () => {
    if (!nextCursor) return;
    more.disabled = true;
    try {
      const next = await api.get(`/api/folders/page?status=${encodeURIComponent(folderFilter)}&limit=50&cursor=${encodeURIComponent(nextCursor)}`);
      if (!container.isConnected) return;
      nextCursor = String(next.next_cursor ?? '');
      appendPage(next.cards ?? []);
    } catch (e) {
      if (String(e).includes('FOLDER_PAGE_STALE')) {
        await rerender('Folder cards changed; the list was refreshed.');
      } else status.textContent = formatFolderError(e);
    } finally { more.disabled = false; }
  };
  appendPage(all);
  container.append(pageStatus, more);
  if (!Number(out.counts?.total ?? 0)) container.append(h('p', {class:'dim'}, 'No folder cards yet. Survey an attached content root to stage its suggestions.'));
  else if (!total) container.append(h('p', {class:'dim'}, folderFilter === 'waiting'
    ? `0 waiting. Nothing here. ${out.counts.accepted} accepted: choose Accepted to see them.` : 'No accepted folders yet.'));
}
