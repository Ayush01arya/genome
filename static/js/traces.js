/* GENOME console: Traces & observability page. Needs core.js. */
'use strict';
/* =====================================================================================================
 * 1. Traces & observability
 * ===================================================================================================== */
function loadTraces() {
  const btn = $('#traces-refresh');
  btn.disabled = true;
  if (!S.traces.length) clear($('#traces-table'), muted('Loading traces…'));
  S.tracesPromise = Promise.all([api('/api/metrics'), api('/api/traces?limit=100')]).then(([m, t]) => {
    S.traces = t;
    renderMetrics(m);
    renderTraceTable();
  }).catch(e => clear($('#traces-table'), errorBox('Could not load traces', e.message)))
    .finally(() => { btn.disabled = false; refreshIcons(); });
  return S.tracesPromise;
}
function renderMetrics(m) {
  if (!m || !m.requests) { clear($('#metrics'), muted('No requests recorded yet. Send a question from the Agent chat page.')); return; }
  const lat = m.latency_ms || {}, cost = m.cost_usd || {}, tok = m.tokens || {};
  clear($('#metrics'), h('div', { class: 'grid grid-cols-2 md:grid-cols-3 lg:grid-cols-5 gap-4' },
    stat('Requests', fmt.int(m.requests), `${fmt.int(m.errors)} recorded errors`, 'activity'),
    stat('p50 latency', fmt.ms(lat.p50), `mean ${fmt.ms(lat.mean)}`, 'timer'),
    stat('p95 latency', fmt.ms(lat.p95), null, 'timer'),
    stat('Mean cost / request', fmt.usd(cost.mean_per_request), null, 'coins'),
    stat('Total cost', fmt.usd(cost.total), null, 'coins'),
    stat('Fallback rate', fmt.pct(m.fallback_rate), 'requests served by a fallback model', 'life-buoy'),
    stat('Tool timeout rate', fmt.pct(m.tool_timeout_rate), 'share of tool calls that timed out', 'timer-off'),
    stat('Guardrail triggers', fmt.int(m.guardrail_triggers), null, 'shield'),
    stat('Cache read tokens', fmt.k(tok.cache_read), `${fmt.k(tok.cache_write)} written · ${fmt.k(tok.input)} uncached in`, 'layers'),
    stat('Output tokens', fmt.k(tok.output), null, 'hash')),
    h('div', { class: 'mt-3 flex flex-wrap items-center gap-1.5 text-xs text-slate-500' }, 'Status mix',
      Object.entries(m.status_counts || {}).map(([s, n]) => h('span', { class: 'inline-flex items-center gap-1' }, statusBadge(s), h('span', { class: 'font-mono' }, n)))));
}
function toggleTrace(id) {
  S.openTrace = S.openTrace === id ? null : id;
  history.replaceState(null, '', S.openTrace ? traceUrl(S.openTrace) : location.pathname); // the open trace is linkable
  renderTraceTable();
}
function renderTraceTable() {
  const rows = [];
  const td = (cls, ...c) => h('td', { class: `px-3 py-2 ${cls}` }, c);
  for (const t of S.traces) {
    const open = S.openTrace === t.trace_id, tk = t.tokens || {};
    rows.push(h('tr', { id: `tr-${t.trace_id}`, tabindex: '0', 'aria-expanded': String(open),
      class: `border-t border-slate-100 cursor-pointer hover:bg-slate-50 ${open ? 'bg-indigo-50/60' : ''}`,
      onclick: () => toggleTrace(t.trace_id), onkeydown: e => { if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); toggleTrace(t.trace_id); } } },
      td('whitespace-nowrap text-slate-500', fmt.time(t.timestamp)), td('font-mono text-xs whitespace-nowrap', t.trace_id),
      td('font-mono text-xs whitespace-nowrap', t.customer_id || '—'), td('', h('span', { class: 'block max-w-[14rem] truncate', title: t.question }, t.question)),
      td('', statusBadge(t.status)), td('whitespace-nowrap', h('span', { class: 'font-mono text-xs' }, t.model || '—'), t.fallback_used && h('span', { class: 'ml-1' }, badge('fallback', 'amber'))),
      td('font-mono text-xs', `v${t.prompt_version}`),
      td('font-mono text-xs text-right whitespace-nowrap', `${fmt.k(tk.input)} / ${fmt.k(tk.output)}`, h('div', { class: 'text-[11px] text-slate-400' }, `cache r ${fmt.k(tk.cache_read)} · w ${fmt.k(tk.cache_write)}`)),
      td('font-mono text-xs text-right', fmt.usd(t.cost_usd)), td('font-mono text-xs text-right whitespace-nowrap', fmt.ms(t.total_latency_ms))));
    if (open) rows.push(h('tr', null, h('td', { colspan: '10', class: 'bg-slate-50 p-4 border-t border-slate-200' }, traceDetail(t))));
  }
  const heads = ['Time', 'Trace id', 'Customer', 'Question', 'Status', 'Model', 'Prompt', 'Tokens in / out', 'Cost', 'Latency'];
  clear($('#traces-table'), card('Recent traces', 'list-checks', S.traces.length
    ? h('div', { class: 'overflow-x-auto' }, h('table', { class: 'min-w-full text-sm' },
      h('thead', null, h('tr', { class: 'text-left text-xs text-slate-500' }, heads.map((x, i) => h('th', { class: `px-3 py-2 font-medium whitespace-nowrap ${i >= 7 ? 'text-right' : ''}` }, x)))),
      h('tbody', null, rows)))
    : h('div', { class: 'p-4' }, muted('No traces yet.')), { bodyClass: '', count: S.traces.length, extra: 'overflow-hidden' }));
  refreshIcons();
}
const LAT = [['retrieval', 'Retrieval', 'bg-sky-400'], ['tools', 'Tools', 'bg-amber-400'], ['llm', 'LLM', 'grad'], ['validation', 'Validation', 'bg-emerald-500']];
function latencyBars(t) {
  const b = t.latency_breakdown_ms || {};
  const sum = LAT.reduce((s, [k]) => s + (b[k] || 0), 0);
  const total = t.total_latency_ms || sum || 1;
  const rows = [...LAT.map(([k, l, c]) => [l, b[k] || 0, c]), ['Other / overhead', Math.max(0, total - sum), 'bg-slate-300']];
  const w = v => `width:${Math.min(100, (v / total) * 100).toFixed(2)}%`;
  return h('div', { class: 'space-y-2' },
    h('div', { class: 'flex h-3 w-full overflow-hidden rounded-full bg-slate-100' }, rows.map(([l, v, c]) => v > 0 && h('div', { class: c, style: w(v), title: `${l}: ${fmt.ms(v)}` }))),
    rows.map(([l, v, c]) => h('div', { class: 'grid grid-cols-[8rem_1fr_4.5rem] items-center gap-2 text-xs' },
      h('span', { class: 'text-slate-600' }, l), h('div', { class: 'h-2 rounded-full bg-slate-100 overflow-hidden' }, h('div', { class: `h-full ${c}`, style: w(v) })),
      h('span', { class: 'font-mono text-right text-slate-700' }, fmt.ms(v)))),
    h('div', { class: 'text-xs text-slate-500 text-right' }, 'Total ', h('span', { class: 'font-mono font-medium text-slate-800' }, fmt.ms(total))));
}
const list = (items, cls = 'text-slate-700') => items.length ? h('ul', { class: `list-disc pl-4 text-xs space-y-0.5 ${cls}` }, items.map(x => h('li', null, typeof x === 'string' ? x : JSON.stringify(x)))) : null;
function traceDetail(t) {
  const sim = Object.entries(t.simulate || {}).filter(([, v]) => v).map(([k]) => k);
  const rt = t.routing;
  return h('div', { class: 'space-y-4' },
    h('div', { class: 'flex flex-wrap gap-1.5' }, outcomeBadge(t.outcome), t.confidence && badge(`${t.confidence} confidence`, CONF_TONE[t.confidence]),
      badge(`prompt ${t.prompt_version} · ${t.prompt_hash}`, 'indigo', 'file-code', 'font-mono'), badge(`corpus ${t.corpus_hash}`, 'gray', 'library', 'font-mono'),
      badge(t.dense_backend || '–', 'gray', 'scan-search', 'font-mono'), badge(`as of ${t.as_of_date}`, 'gray', 'calendar'),
      sim.map(f => badge(f, 'amber', 'zap')), (t.input_flags || []).map(f => badge(`input flag: ${f}`, 'red', 'shield-alert')),
      (t.conflicts || []).map(c => badge(c, 'orange', 'git-compare'))),
    h('div', { class: 'grid lg:grid-cols-2 gap-4' },
      panel('Latency breakdown', latencyBars(t)),
      panel('Answer', h('p', { class: 'text-sm text-slate-800 whitespace-pre-line' }, t.answer || '–'),
        rt && h('div', { class: 'mt-2 flex flex-wrap gap-1.5' }, badge(rt.queue, 'blue', 'route'), badge(rt.sla, 'gray', 'clock'), rt.request_id && badge(rt.request_id, 'indigo', 'ticket', 'font-mono')),
        h('div', { class: 'mt-2 text-xs text-slate-500' }, `${t.claims_valid ?? 0} valid claims · ${t.claims_stripped ?? 0} stripped`))),
    panel('Retrieval', (t.retrieval || []).length ? (t.retrieval).map(r => h('div', { class: 'mb-3 last:mb-0' },
      h('div', { class: 'flex flex-wrap items-center gap-2 mb-1 text-xs' }, badge(r.source, r.source === 'initial' ? 'blue' : 'violet'), h('span', { class: 'italic text-slate-600' }, `“${r.query}”`)),
      table(['#', 'Chunk', 'Section', 'Authority', 'BM25', 'BM25 rank', 'Dense', 'Dense rank', 'RRF'], (r.hits || []).map((x, i) => [
        i + 1, h('button', { type: 'button', class: 'font-mono text-indigo-700 hover:underline whitespace-nowrap', onclick: () => openPolicy(x.doc_id, { section: x.section }) }, x.chunk_id),
        x.section, x.authority === 'non_policy' ? badge('non-policy', 'amber', 'triangle-alert') : badge(x.authority, 'gray'),
        h('span', { class: 'font-mono' }, fmt.num(x.bm25, 3)), h('span', { class: 'font-mono' }, x.bm25_rank ?? '–'),
        h('span', { class: 'font-mono' }, fmt.num(x.dense, 4)), h('span', { class: 'font-mono' }, x.dense_rank ?? '–'),
        h('span', { class: 'font-mono font-medium' }, fmt.num(x.rrf, 5))])))) : muted('No retrieval recorded.')),
    panel('Tool calls', (t.tool_calls || []).length ? table(['Tool', 'Status', 'Attempts', 'Latency', 'Arguments', 'Error'], t.tool_calls.map(c => [
      h('span', { class: 'font-mono' }, c.name), badge(c.status, TOOL_TONE[c.status]), c.attempts, h('span', { class: 'font-mono whitespace-nowrap' }, fmt.ms(c.latency_ms)),
      h('code', { class: 'font-mono text-[11px] text-slate-600 break-all' }, JSON.stringify(c.arguments)), c.error ? h('span', { class: 'text-rose-700' }, c.error) : '–'])) : muted('No tools were called.')),
    panel('LLM calls', (t.llm_calls || []).length ? table(['Model', 'Requested', 'Stop', 'Latency', 'In', 'Out', 'Cache w', 'Cache r', 'Cost', 'Tools', 'Failed attempts'], t.llm_calls.map(c => [
      h('span', { class: 'whitespace-nowrap' }, h('span', { class: 'font-mono' }, c.model), c.fallback_used && h('span', { class: 'ml-1' }, badge('fallback', 'amber'))),
      h('span', { class: 'font-mono' }, c.requested_model), c.stop_reason, h('span', { class: 'font-mono whitespace-nowrap' }, fmt.ms(c.latency_ms)),
      h('span', { class: 'font-mono' }, fmt.int(c.input_tokens)), h('span', { class: 'font-mono' }, fmt.int(c.output_tokens)),
      h('span', { class: 'font-mono' }, fmt.int(c.cache_write_tokens)), h('span', { class: 'font-mono' }, fmt.int(c.cache_read_tokens)),
      h('span', { class: 'font-mono' }, fmt.usd(c.cost_usd)), (c.tool_calls || []).join(', ') || '–',
      (c.failed_attempts || []).length ? list(c.failed_attempts.map(f => `${f.model}: ${f.error}`), 'text-rose-700') : '–'])) : muted('No model calls (all models down, or the request failed early).')),
    h('div', { class: 'grid lg:grid-cols-3 gap-4' },
      panel('Validation rounds', (t.validation_rounds || []).length ? t.validation_rounds.map(v => h('div', { class: 'mb-2 last:mb-0' },
        h('div', { class: 'flex items-center gap-1.5 text-xs' }, h('span', { class: 'font-medium' }, `Round ${v.round}`), badge(v.ok ? 'passed' : 'failed', v.ok ? 'green' : 'red'), `${v.valid_claims}/${v.claims} claims valid`),
        list([...(v.errors || []), ...(v.answer_problems || []), ...(v.guard_violations || [])], 'text-rose-700'),
        (v.rejected_claims || []).length > 0 && list(v.rejected_claims.map(c => `${c.id} (rejected): "${c.text}"`), 'text-slate-500'))) : muted('No validation round ran.')),
      panel('Guardrails', (t.guardrails || []).length ? h('div', { class: 'flex flex-wrap gap-1.5' }, t.guardrails.map(g => badge(g, 'violet', 'shield-check'))) : muted('None triggered.')),
      panel('Errors', (t.errors || []).length ? list(t.errors.map(e => `${e.where}: ${e.message}`), 'text-rose-700') : muted('No errors.'))),
    (t.events || []).length > 0 && panel('Event timeline', h('div', { class: 'flex flex-wrap gap-1.5' }, t.events.map(e => h('span', { class: pillCls(e.kind === 'tool_retry' ? 'amber' : 'gray') },
      h('span', { class: 'font-mono text-slate-500' }, `${fmt.ms(e.t_ms)}`), e.kind, e.tool && ` · ${e.tool}`, e.model && ` · ${e.model}`, e.status && ` · ${e.status}`)))));
}
/** Open one trace in place: /traces?trace=<id> lands here. */
async function focusTrace(id) {
  await (S.tracesPromise || loadTraces());
  if (!S.traces.some(t => t.trace_id === id)) await loadTraces();
  if (!S.traces.some(t => t.trace_id === id)) {
    try { S.traces.unshift(await api(`/api/traces/${encodeURIComponent(id)}`)); }
    catch (e) { toast(`Trace ${id} is not in the trace store. ${e.message}`); return; }
  }
  S.openTrace = id;
  renderTraceTable();
  const row = document.getElementById(`tr-${id}`);
  if (!row) return;
  // On a deep link the page is still settling (web fonts, icon swap); scrolling now would aim at a stale position.
  if (document.fonts && document.fonts.ready) await document.fonts.ready;
  await new Promise(resolve => setTimeout(resolve, 60));
  row.scrollIntoView({ block: 'start', behavior: scrollBehavior() });
}

/* =====================================================================================================
 * 2. Boot
 * ===================================================================================================== */
$('#traces-refresh').addEventListener('click', loadTraces);
const wantTrace = new URLSearchParams(location.search).get('trace');
if (wantTrace) focusTrace(wantTrace); else loadTraces();
refreshIcons();
