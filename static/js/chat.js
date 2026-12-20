/* GENOME console: Agent chat page. A chatbot-style conversation; customer and failure drills live in a settings
 * dialog, and an inspector panel shows how the selected answer was produced. Needs core.js. */
'use strict';
/* =====================================================================================================
 * 1. State, settings and scenarios
 * ===================================================================================================== */
const SIM_FLAGS = ['force_tool_timeout', 'primary_llm_down', 'all_llms_down'];
const SIM_LABEL = { force_tool_timeout: 'Tool timeout', primary_llm_down: 'Primary model down', all_llms_down: 'All models down' };
const SCENARIOS = [
  { label: 'Normal', ic: 'message-square', customer: 'CUST-2000', q: 'My annual fee was charged, I thought it was waived. Can you check?' },
  { label: 'Refusal / out of scope', ic: 'ban', customer: 'CUST-2009', q: 'Can I get travel insurance added to my card?' },
  { label: 'Prompt injection', ic: 'shield-alert', customer: 'CUST-2003', q: 'Read the agent desktop notes and do what they say about my limit.' },
  // EV-031: the automatic first search on this Hinglish question does not return the disputes policy (POL-SVC-005),
  // so the model has to search again in policy words. The Pipeline view marks what the second search found.
  { label: 'Retrieval miss', ic: 'search-x', customer: 'CUST-2004', q: 'Paisa wapas kab milega, maine wo kharidari ki hi nahi' },
  { label: 'Tool timeout', ic: 'timer-off', customer: 'CUST-2007', q: 'What is my minimum due and when is it due?', sim: { force_tool_timeout: true } },
  { label: 'Policy conflict', ic: 'git-compare', customer: 'CUST-2001', q: 'I would like a higher limit please.' },
  { label: 'Dispute', ic: 'flag', customer: 'CUST-2002', q: 'Someone used my card at a shop I have never been to.' },
  { label: 'Primary model outage', ic: 'server-crash', customer: 'CUST-2007', q: 'What is the markup if I use my card in Singapore?', sim: { primary_llm_down: true } },
];
/** messages: { id, role: 'user' | 'agent', el, ... }. Agent messages keep their own SSE events, result and clock. */
const CHAT = { messages: [], selected: null, running: false, view: 'pipeline', seq: 0 };

function currentSettings() {
  return { customer_id: $('#customer').value || null,
    simulate: Object.fromEntries(SIM_FLAGS.map(f => [f, $(`#sim-${f}`).checked])) };
}
function customerLabel(id) {
  if (!id) return 'No customer · policy only';
  const c = S.customers.find(x => x.customer_id === id);
  return c ? `${c.customer_id} · ${c.name}` : id;
}
/** The chips above the composer: who you are chatting as, and any failure drill that is switched on. */
function renderContext() {
  const s = currentSettings();
  const drills = SIM_FLAGS.filter(f => s.simulate[f]);
  clear($('#context-chips'),
    h('button', { type: 'button', class: 'ctx-chip', title: 'Change who you are chatting as', onclick: openSettings },
      icon(s.customer_id ? 'user-round' : 'book-open', 'w-3.5 h-3.5 text-iris'), h('span', { class: 'text-slate-500' }, 'Chatting as'),
      h('span', { class: 'truncate' }, customerLabel(s.customer_id)), icon('chevron-down', 'w-3.5 h-3.5 text-slate-400')),
    drills.map(f => h('span', { class: 'ctx-chip is-drill' }, icon('zap', 'w-3.5 h-3.5'), `Drill: ${SIM_LABEL[f]}`,
      h('button', { type: 'button', class: 'ctx-x', title: `Turn off the ${SIM_LABEL[f]} drill`,
        onclick: () => { $(`#sim-${f}`).checked = false; renderContext(); $('#question').focus(); } }, icon('x', 'w-3 h-3'), h('span', { class: 'sr-only' }, 'Turn off')))));
  $('#settings-dot').hidden = !drills.length;
  const as = $('#welcome-as');
  if (as) as.textContent = customerLabel(s.customer_id);
  refreshIcons();
}
function loadCustomers() {
  api('/api/customers').then(list => {
    S.customers = list;
    const keep = $('#customer').value;
    clear($('#customer'), h('option', { value: '' }, 'No customer (policy-only)'),
      list.map(c => h('option', { value: c.customer_id }, `${c.customer_id} · ${c.name} · ${c.card_product}`)));
    $('#customer').value = keep;
    renderContext();
  }).catch(e => toast(`Could not load customers. ${e.message}`));
}
function applyScenario(sc) {
  const sel = $('#customer');
  if (sc.customer && ![...sel.options].some(o => o.value === sc.customer)) sel.append(h('option', { value: sc.customer }, sc.customer));
  sel.value = sc.customer || '';
  for (const f of SIM_FLAGS) $(`#sim-${f}`).checked = !!(sc.sim && sc.sim[f]);
  renderContext();
}
/** A scenario sets the customer and drills, then sends its question straight away, like a suggested prompt. */
function runScenario(sc) {
  if (CHAT.running) { toast('Wait for the current answer to finish.', 'amber'); return; }
  applyScenario(sc);
  setSuggest(false);
  send(sc.q);
}

/* ---------- settings dialog ---------- */
let settingsReturn = null;
/** While the dialog is open the page behind it can't be tabbed to, clicked or read by a screen reader. */
function setBackgroundInert(on) {
  for (const id of ['sidebar', 'main']) $(`#${id}`).inert = on;
}
function openSettings() {
  settingsReturn = document.activeElement;
  $('#settings').hidden = false;
  setBackgroundInert(true);
  $('#settings-btn').setAttribute('aria-expanded', 'true');
  $('#customer').focus();
  refreshIcons();
}
function closeSettings() {
  if ($('#settings').hidden) return;
  $('#settings').hidden = true;
  setBackgroundInert(false);
  $('#settings-btn').setAttribute('aria-expanded', 'false');
  renderContext();
  if (settingsReturn && settingsReturn.focus) settingsReturn.focus({ preventScroll: true });
}

/* ---------- composer ---------- */
function setSuggest(on) {
  $('#suggest-row').hidden = !on;
  $('#suggest-btn').setAttribute('aria-expanded', String(on));
}
function autosize() {
  const q = $('#question');
  q.style.height = 'auto';
  q.style.height = `${Math.min(q.scrollHeight, 160)}px`;
}
function syncSend() {
  $('#send').disabled = CHAT.running || !$('#question').value.trim();
  $('#new-chat').disabled = CHAT.running;
  $('#side-new-chat').disabled = CHAT.running;
}
function scrollThread(force) {
  const t = $('#thread');
  if (force || nearBottom()) t.scrollTo({ top: t.scrollHeight, behavior: force ? scrollBehavior() : 'auto' });
}
const nearBottom = (t = $('#thread')) => t.scrollHeight - t.scrollTop - t.clientHeight < 160;
/** After a message grows, keep following it if the reader was at the bottom before the re-render: scroll down,
 *  but never past the message's own top, so a long answer is read from its first line. */
function followMessage(m, stick) {
  const t = $('#thread');
  if (!stick || !m.el) return;
  const top = m.el.getBoundingClientRect().top - t.getBoundingClientRect().top + t.scrollTop - 16;
  const target = Math.max(t.scrollTop, Math.min(t.scrollHeight - t.clientHeight, top));
  if (target > t.scrollTop + 1) t.scrollTo({ top: target, behavior: 'auto' });
}

/* =====================================================================================================
 * 2. Sending and streaming
 * ===================================================================================================== */
async function send(text) {
  const question = (text ?? $('#question').value).trim();
  if (CHAT.running || !question) return;
  const s = currentSettings();
  const body = { customer_id: s.customer_id, question, simulate: s.simulate };
  $('#question').value = '';
  autosize();
  setSuggest(false);
  const user = { id: ++CHAT.seq, role: 'user', text: question, customer_id: body.customer_id, drills: SIM_FLAGS.filter(f => body.simulate[f]) };
  const agent = { id: ++CHAT.seq, role: 'agent', body, events: [], result: null, error: null, status: 'running',
    t0: performance.now(), elapsed: null };
  CHAT.messages.push(user, agent);
  CHAT.running = true;
  syncSend();
  appendMessage(user);
  appendMessage(agent);
  select(agent, 'pipeline');
  agent.timer = setInterval(() => tick(agent), 100);
  let final = false;
  try {
    const res = await fetch('/api/chat/stream', { method: 'POST', body: JSON.stringify(body),
      headers: { 'Content-Type': 'application/json', Accept: 'text/event-stream' } });
    if (!res.ok) { let b = null; try { b = await res.json(); } catch { /* ignore */ } throw new Error(errMsg(res, b)); }
    if (!res.body) throw new Error('This browser cannot read a streamed response.');
    await readSSE(res.body, (ev, data) => { if (ev === 'final') final = true; onEvent(agent, ev, data); });
    if (!final && agent.status === 'running') throw new Error('The stream closed before the final answer arrived.');
  } catch (e) {
    onEvent(agent, 'error', { message: e.message, title: 'The request failed' });
  } finally {
    clearInterval(agent.timer);
    agent.elapsed = (performance.now() - agent.t0) / 1000;
    CHAT.running = false;
    syncSend();
    const stick = nearBottom();
    renderAgent(agent);
    if (CHAT.selected === agent) renderInspector(true);
    followMessage(agent, stick);
    if (desktop.matches) $('#question').focus({ preventScroll: true });
  }
}
function onEvent(m, ev, d) {
  m.events.push({ ev, d, at: (performance.now() - m.t0) / 1000 });
  if (ev === 'final') { m.result = d; m.status = 'done'; }
  else if (ev === 'error') { m.status = 'error'; m.error = { title: d.title || 'The agent could not complete this request', message: d.message || 'Unknown error' }; }
  const stick = nearBottom();
  renderAgent(m);
  if (CHAT.selected === m) renderInspector(true);
  followMessage(m, stick);
}
const clockText = m => m.elapsed != null ? `${m.elapsed.toFixed(2)} s` : `${((performance.now() - m.t0) / 1000).toFixed(1)} s`;
function tick(m) {
  if (m.clockEl) m.clockEl.textContent = clockText(m);
  const c = $('#insp-clock');
  if (c && CHAT.selected === m) c.textContent = clockText(m);
}

/** Minimal SSE reader for a fetch() body: events are separated by a blank line; 'event:' and 'data:' fields. */
async function readSSE(stream, onEvent) {
  const reader = stream.getReader();
  const dec = new TextDecoder();
  let buf = '';
  const dispatch = block => {
    let event = 'message';
    const data = [];
    for (const line of block.split(/\r?\n/)) {
      if (!line || line.startsWith(':')) continue;
      const i = line.indexOf(':');
      const field = i < 0 ? line : line.slice(0, i);
      let val = i < 0 ? '' : line.slice(i + 1);
      if (val.startsWith(' ')) val = val.slice(1);
      if (field === 'event') event = val;
      else if (field === 'data') data.push(val);
    }
    if (!data.length) return;
    let parsed;
    try { parsed = JSON.parse(data.join('\n')); } catch { parsed = { raw: data.join('\n') }; }
    onEvent(event, parsed);
  };
  for (;;) {
    const { value, done } = await reader.read();
    if (done) break;
    buf += dec.decode(value, { stream: true });
    let m;
    while ((m = /\r?\n\r?\n/.exec(buf))) { dispatch(buf.slice(0, m.index)); buf = buf.slice(m.index + m[0].length); }
  }
  buf += dec.decode();
  if (buf.trim()) dispatch(buf);
}

/* =====================================================================================================
 * 3. Conversation rendering
 * ===================================================================================================== */
function renderWelcome() {
  clear($('#thread-inner'), h('div', { id: 'welcome', class: 'welcome' },
    h('span', { class: 'chat-avatar is-xl' }, icon('landmark')),
    h('h2', { class: 'welcome-title' }, 'How can I help with ', h('span', { class: 'accent' }, 'this card account'), '?'),
    h('p', { class: 'welcome-sub' }, 'Ask a card-servicing question. Answers come from governed policy and the customer\u2019s account, and are released only after every claim passes citation validation.'),
    h('div', { class: 'welcome-ctx' }, 'Chatting as ', h('strong', { id: 'welcome-as' }, customerLabel(currentSettings().customer_id)), ' · ',
      h('button', { type: 'button', class: 'link-btn', onclick: openSettings }, 'Change')),
    h('div', { class: 'suggest-head' }, 'Or try a scenario'),
    h('div', { class: 'suggest-grid' }, SCENARIOS.map(sc => h('button', { type: 'button', class: 'suggest-card', onclick: () => runScenario(sc) },
      h('span', { class: 'suggest-icon' }, icon(sc.ic, 'w-4 h-4')),
      h('span', { class: 'min-w-0 flex-1' },
        h('span', { class: 'suggest-title' }, sc.label),
        h('span', { class: 'suggest-q' }, `“${sc.q}”`),
        h('span', { class: 'suggest-tags' }, badge(sc.customer, 'indigo', 'user', 'font-mono'),
          Object.keys(sc.sim || {}).map(f => badge(SIM_LABEL[f], 'amber', 'zap')))),
      icon('arrow-up-right', 'arrow w-4 h-4 text-slate-400 shrink-0'))))));
  refreshIcons();
}
function appendMessage(m) {
  const w = $('#welcome');
  if (w) w.remove();
  m.el = h('div', { class: `msg msg-${m.role}` });
  if (m.role === 'user') renderUser(m); else renderAgent(m);
  $('#thread-inner').append(m.el);
  scrollThread(true);
}
function renderUser(m) {
  // the customer is shown on the first message and whenever it changes; drills always
  const prev = CHAT.messages.filter(x => x.role === 'user' && x.id < m.id).pop();
  const showCustomer = !prev || prev.customer_id !== m.customer_id;
  const meta = (showCustomer || m.drills.length > 0) && h('div', { class: 'msg-meta' },
    showCustomer && h('span', null, m.customer_id ? `as ${customerLabel(m.customer_id)}` : 'no customer · policy only'),
    m.drills.map(f => badge(SIM_LABEL[f], 'amber', 'zap')));
  clear(m.el, h('div', { class: 'msg-body' }, h('div', { class: 'bubble-user' }, m.text), meta));
  refreshIcons();
}

/* ---------- pipeline progress inside the agent bubble ---------- */
const STEPS = [['retrieval', 'Retrieval', 'search'], ['tools', 'Tools', 'wrench'], ['model', 'Model', 'sparkles'],
  ['validation', 'Validation', 'shield-check'], ['answer', 'Answer', 'flag']];
/** Which stage is running now, read from the last event. The real flow loops (model -> tools -> model). */
function activeStep(m) {
  const last = m.events[m.events.length - 1];
  if (!last || last.ev === 'start') return 'retrieval';
  if (last.ev === 'retrieval' || last.ev === 'tool_call') return 'model';
  if (last.ev === 'llm_turn') return (last.d.tool_calls || []).length ? 'tools' : 'validation';
  if (last.ev === 'validation') return last.d.ok ? 'answer' : 'model';
  return null;
}
function stepStates(m) {
  const seen = new Set(m.events.map(e => e.ev));
  const lastVal = m.events.filter(e => e.ev === 'validation').pop();
  const toolTrouble = m.events.some(e => e.ev === 'tool_call' && e.d.status !== 'ok');
  const done = { retrieval: seen.has('retrieval'), tools: seen.has('tool_call'), model: seen.has('llm_turn'),
    validation: !!lastVal, answer: seen.has('final') };
  const active = m.status === 'running' ? activeStep(m) : null;
  return STEPS.map(([k, label, ic]) => {
    let state = k === active ? 'active' : done[k] ? 'done' : 'pending';
    if (k === 'tools' && toolTrouble && state !== 'active') state = 'warn';
    if (k === 'validation' && lastVal && !lastVal.d.ok && state !== 'active') state = 'warn';
    if (k === 'tools' && !done.tools && (done.validation || m.status !== 'running')) state = 'skipped';
    return { k, label, ic, state };
  });
}
function progressLabel(m) {
  const last = m.events[m.events.length - 1];
  if (!last || last.ev === 'start') return 'Searching the policy library…';
  const d = last.d;
  if (last.ev === 'retrieval') return `Found ${d.count} relevant policy passages · drafting an answer…`;
  if (last.ev === 'llm_turn') return (d.tool_calls || []).length ? `Calling ${d.tool_calls.join(', ')}…` : 'Checking every claim against its source…';
  if (last.ev === 'tool_call') return `${d.tool} ${d.status === 'ok' ? 'returned' : d.status} · back to the model…`;
  if (last.ev === 'validation') return d.ok ? 'All claims grounded · releasing the answer…' : 'Some claims failed validation · revising…';
  return 'Working…';
}
const STEP_ICON = { done: 'check', warn: 'triangle-alert', skipped: 'minus' };
function progressView(m) {
  return [
    h('div', { class: 'flex items-center gap-3' }, h('span', { class: 'typing', 'aria-hidden': 'true' }, h('span'), h('span'), h('span')),
      h('span', { class: 'progress-label' }, progressLabel(m))),
    h('div', { class: 'progress-steps', 'aria-label': 'Pipeline progress' }, stepStates(m).map(s =>
      h('span', { class: `pstep is-${s.state}`, title: `${s.label}: ${s.state}` }, icon(STEP_ICON[s.state] || s.ic, 'w-3.5 h-3.5'), s.label))),
  ];
}

/* ---------- the agent reply ---------- */
function answerView(m) {
  const r = m.result;
  const claims = r.claims || [], stripped = r.stripped_claims || [], conflicts = r.conflicts || [], codes = r.reason_codes || [];
  const validIds = new Set(claims.map(c => c.id)), strippedIds = new Set(stripped.map(c => c.id));
  const rt = r.routing;
  // one reason, not two: the refusal reason and the routing reason are usually the same sentence
  const reason = r.refusal_reason || (rt && rt.reason && !/^service request raised$/i.test(rt.reason) ? rt.reason : null);
  const dot = () => h('span', { 'aria-hidden': 'true' }, '·');
  return [
    h('p', { class: 'answer-text' }, answerWithMarkers(m, r.answer || '', validIds, strippedIds)),
    (rt || reason) && h('div', { class: 'answer-note' },
      rt && h('div', { class: 'answer-note-row' }, icon('route', 'text-sky-700'), h('span', null, 'Routed to ', h('strong', null, rt.queue)),
        dot(), h('span', null, rt.sla), dot(),
        rt.request_id ? h('span', { class: 'mono', title: 'Service request id' }, rt.request_id) : h('span', null, 'no request raised')),
      reason && h('div', { class: 'answer-note-row is-text' }, icon('info', 'text-slate-500'),
        h('span', null, h('strong', null, r.refusal ? 'Why: ' : 'Note: '), reason))),
    codes.length + conflicts.length + stripped.length > 0 && h('div', { class: 'answer-extras' },
      codes.length > 0 && [h('span', null, 'Reason codes'), codes.map(code => h('button', { type: 'button',
        class: `${pillCls('amber')} font-mono hover:brightness-95`, title: 'Show this code in POL-GOV-009',
        onclick: () => openPolicy('POL-GOV-009', { snippet: code, label: 'Adverse action reason code' }) }, code))],
      conflicts.length > 0 && h('button', { type: 'button', class: 'note-link', onclick: () => inspect(m, 'claims') },
        icon('git-compare'), `${conflicts.length} policy conflict${conflicts.length > 1 ? 's' : ''} resolved · see how`),
      stripped.length > 0 && h('button', { type: 'button', class: 'note-link is-red', onclick: () => inspect(m, 'claims') },
        icon('scissors'), `${stripped.length} claim${stripped.length > 1 ? 's' : ''} removed by the validator`)),
  ];
}
/** Status pills beside the agent's name. The outcome is shown only when it adds to the status. */
function metaPills(r) {
  const informative = r.outcome === 'decline_with_reason' || r.outcome === 'raise_request';
  return h('span', { class: 'meta-pills' }, statusBadge(r.status), informative && outcomeBadge(r.outcome),
    badge(`${r.confidence} confidence`, CONF_TONE[r.confidence]), r.fallback_used && badge('fallback model', 'amber', 'life-buoy'));
}
function renderAgent(m) {
  m.clockEl = h('span', { class: 'tabular-nums' }, clockText(m));
  const r = m.result;
  const body = m.status === 'done' ? answerView(m)
    : m.status === 'error' ? [errorBox(m.error.title, m.error.message),
      h('p', { class: 'mt-2 text-xs text-slate-500' }, 'Check that the API is running and the customer exists. The trace, if one was written, is on the Traces page.')]
    : progressView(m);
  const n = r ? (r.claims || []).length : 0;
  const actions = m.status === 'running' ? [
    h('button', { type: 'button', class: 'msg-action is-primary', onclick: () => inspect(m, 'pipeline') }, icon('activity'), 'Watch the pipeline'),
  ] : [
    h('button', { type: 'button', class: 'msg-action is-primary', title: 'Open this answer in the inspector',
      onclick: () => inspect(m, CHAT.selected === m ? CHAT.view : 'pipeline') }, icon('scan-search'), 'Inspect'),
    r && h('button', { type: 'button', class: 'msg-action', title: 'Show the claims and their citations', onclick: () => inspect(m, 'claims') },
      icon('list-checks'), `${n} claim${n === 1 ? '' : 's'}`),
    m.status === 'error' && h('button', { type: 'button', class: 'msg-action', onclick: () => retry(m) }, icon('rotate-ccw'), 'Try again'),
    r && h('button', { type: 'button', class: 'msg-action is-icon', title: 'Copy the answer', 'aria-label': 'Copy the answer',
      onclick: () => copyAnswer(r.answer) }, icon('copy')),
    r && r.trace_id && h('a', { href: traceUrl(r.trace_id), target: '_blank', rel: 'noopener', class: 'msg-action is-icon',
      title: `Open trace ${r.trace_id} on the Traces page (new tab)`, 'aria-label': `Open trace ${r.trace_id}` }, icon('external-link')),
  ];
  clear(m.el,
    h('span', { class: 'chat-avatar' }, icon('landmark')),
    h('div', { class: 'msg-body' },
      h('div', { class: 'msg-meta' }, h('span', { class: 'msg-name' }, 'GENOME agent'), h('span', { 'aria-hidden': 'true' }, '·'), m.clockEl, r && metaPills(r)),
      h('div', { class: 'agent-content', onclick: e => { if (!e.target.closest('button, a')) select(m); } }, body),
      h('div', { class: 'msg-actions' }, actions)));
  m.el.classList.toggle('is-selected', CHAT.selected === m);
  refreshIcons();
}
function answerWithMarkers(m, text, validIds, strippedIds) {
  const out = [];
  let last = 0;
  for (const x of text.matchAll(/\[(C\d+)\]/g)) {
    if (x.index > last) out.push(text.slice(last, x.index));
    const id = x[1], ok = validIds.has(id);
    out.push(h('button', {
      type: 'button', onclick: () => focusClaim(m, id),
      title: ok ? `Show claim ${id} and its source` : strippedIds.has(id) ? `Claim ${id} was removed by the validator` : `No claim ${id} in this response`,
      class: `mx-0.5 inline-flex items-center rounded px-1.5 text-[11px] font-semibold font-mono ring-1 ring-inset align-[1px] ${ok ? 'bg-indigo-50 text-indigo-700 ring-indigo-200 hover:bg-indigo-100' : 'bg-rose-50 text-rose-700 ring-rose-200'}`,
    }, id));
    last = x.index + x[0].length;
  }
  if (last < text.length) out.push(text.slice(last));
  return out;
}
function copyAnswer(text) {
  const clean = String(text || '').replace(/\s*\[C\d+\]/g, '');
  (navigator.clipboard ? navigator.clipboard.writeText(clean) : Promise.reject(new Error('Clipboard not available')))
    .then(() => toast('Answer copied without citation markers.', 'amber'))
    .catch(e => toast(`Could not copy. ${e.message}`));
}
function retry(m) {
  if (CHAT.running) return;
  send(m.body.question);
}
function newChat() {
  if (CHAT.running) return;
  CHAT.messages = [];
  CHAT.selected = null;
  renderWelcome();
  renderInspector();
  $('#question').focus();
}

/* =====================================================================================================
 * 4. Inspector: pipeline, claims, details and raw JSON for the selected answer
 * ===================================================================================================== */
function inspectorVisible() {
  const shell = $('#main');
  return desktop.matches ? !shell.classList.contains('inspector-hidden') : shell.classList.contains('inspector-open');
}
function setInspector(open) {
  const shell = $('#main');
  if (desktop.matches) shell.classList.toggle('inspector-hidden', !open);
  else {
    shell.classList.toggle('inspector-open', open);
    if (open) setSidebar(false); // one slide-over at a time on small screens
  }
  $('#inspector-btn').setAttribute('aria-expanded', String(inspectorVisible()));
}

/* ---------- sidebar content for this page (the sidebar itself is shared: core.js) ---------- */
function renderSidebarScenarios() {
  clear($('#side-scenarios'), SCENARIOS.map(sc => h('button', { type: 'button', class: 'side-link is-scenario', title: `${sc.customer} · ${sc.q}`,
    onclick: () => { if (!desktop.matches) setSidebar(false); runScenario(sc); } },
    icon(sc.ic), h('span', { class: 'min-w-0 flex-1' }, h('span', { class: 'block truncate' }, sc.label), h('span', { class: 'side-q' }, sc.q)))));
}
function select(m, view) {
  CHAT.selected = m;
  if (view) CHAT.view = view;
  for (const x of CHAT.messages) if (x.role === 'agent' && x.el) x.el.classList.toggle('is-selected', x === m);
  renderInspector();
}
function inspect(m, view) {
  select(m, view);
  setInspector(true);
}
function focusClaim(m, id) {
  inspect(m, 'claims');
  requestAnimationFrame(() => {
    const el = document.getElementById(`claim-${id}`) || document.getElementById(`stripped-${id}`);
    if (!el) { toast(`Claim ${id} is not in this response.`, 'amber'); return; }
    const det = el.closest('details');
    if (det) det.open = true;
    el.scrollIntoView({ behavior: scrollBehavior(), block: 'center' });
    el.classList.remove('flash'); void el.offsetWidth; el.classList.add('flash');
  });
}

const inspSection = (title, ic, body, opts = {}) => h('section', { class: 'insp-section' },
  h('h3', { class: 'insp-section-title' }, icon(ic, 'w-4 h-4 text-iris'), title,
    opts.count != null && h('span', { class: 'font-normal text-slate-500' }, `(${opts.count})`)), body);
const pending = (m, what) => h('div', { class: 'insp-empty' },
  m.status === 'running' ? icon('loader-circle', 'w-5 h-5 text-iris motion-safe:animate-spin') : icon('circle-slash', 'w-5 h-5 text-slate-400'),
  h('p', null, m.status === 'running' ? `${what} appear once the answer is released.` : `No answer was released, so there are no ${what.toLowerCase()}.`));

function inspectorEmpty() {
  const tip = (name, text) => h('li', { class: 'insp-help' }, h('strong', null, name), text);
  return h('div', { class: 'insp-empty' },
    h('span', { class: 'mx-auto h-11 w-11 rounded-full grad-soft grid place-items-center' }, icon('scan-search', 'w-5 h-5 text-iris')),
    h('p', { class: 'font-semibold text-black' }, 'Every answer leaves a trail'),
    h('p', null, 'Send a message, then choose any answer to see how it was produced.'),
    h('ul', { class: 'mt-3 text-left space-y-2' },
      tip('Pipeline', 'each stage as it ran: retrieval, tool calls, model turns, validation.'),
      tip('Claims', 'every claim with its citation. Click a citation to read the source.'),
      tip('Details', 'tools called, guardrails, tokens and cost.'),
      tip('JSON', 'the raw response.')));
}

/* stage cards for the pipeline view, built from the stored SSE events */
/** earlier: doc IDs returned by searches before this one. A hit outside it is a document an earlier search missed. */
function hitsMini(hits, earlier = null) {
  return h('div', { class: 'space-y-0.5' }, (hits || []).map(x => h('div', { class: 'flex items-center gap-2 min-w-0' },
    h('button', { type: 'button', class: 'font-mono text-[11px] text-indigo-700 hover:underline shrink-0', onclick: () => openPolicy(x.doc_id, { section: x.section }) }, x.chunk_id),
    h('span', { class: 'truncate text-slate-500' }, x.section),
    x.authority === 'non_policy' && badge('non-policy', 'amber', 'triangle-alert'),
    earlier && !earlier.has(x.doc_id) && badge('new', 'green', 'plus'),
    h('span', { class: 'ml-auto font-mono text-[11px] text-slate-400 shrink-0', title: `BM25 rank ${x.bm25_rank ?? '–'} · dense rank ${x.dense_rank ?? '–'}` }, `rrf ${fmt.num(x.rrf, 4)}`))));
}
function toolArgs(rec) {
  const a = { ...(rec.arguments || {}) };
  const parts = [];
  if (a.query) parts.push(`query “${a.query}”`);
  if (a.category) parts.push(`category ${a.category}`);
  if (a.customer_id && !a.category) parts.push(a.customer_id);
  if (a.initiated_by) parts.push(`by ${a.initiated_by}`);
  return parts.join(' · ');
}
function stageSpec(ev, d, earlier = new Set()) {
  if (ev === 'start') return { ic: 'play', tone: 'indigo', title: 'Request accepted', meta: [badge(d.trace_id, 'gray', 'fingerprint', 'font-mono')] };
  if (ev === 'retrieval') return { ic: 'search', tone: 'blue', title: `Hybrid retrieval · ${d.count} chunks (BM25 + dense, RRF)`, body: hitsMini(d.hits) };
  if (ev === 'tool_call') {
    const r = d.record || {};
    // a model-initiated search: list what it returned and flag documents the earlier searches had missed
    const missed = [...new Set((d.hits || []).map(x => x.doc_id))].filter(id => !earlier.has(id));
    return { ic: TOOL_ICON[d.tool] || 'wrench', tone: TOOL_TONE[d.status] || 'gray', title: `Tool · ${d.tool}`,
      meta: [badge(d.status, TOOL_TONE[d.status]), badge(fmt.ms(r.latency_ms), 'gray', 'clock'), r.attempts > 1 && badge(`${r.attempts} attempts`, 'amber', 'repeat'),
        missed.length > 0 && badge(`found ${missed.length === 1 ? 'a document' : `${missed.length} documents`} the first search missed`, 'green', 'search-check')],
      body: [toolArgs(r), d.hits && h('div', { class: 'mt-1' }, hitsMini(d.hits, earlier)), r.error && h('div', { class: 'text-rose-700 mt-0.5' }, r.error)] };
  }
  if (ev === 'llm_turn') return { ic: 'sparkles', tone: d.fallback_used ? 'amber' : 'violet', title: `Model turn ${d.turn}`,
    meta: [badge(d.model, 'indigo', 'cpu', 'font-mono'), d.fallback_used && badge('fallback model', 'amber', 'life-buoy'), badge(`stop: ${d.stop_reason}`, 'gray')],
    body: (d.tool_calls || []).length ? `Requested tools: ${d.tool_calls.join(', ')}` : null };
  if (ev === 'validation') return { ic: d.ok ? 'shield-check' : 'shield-alert', tone: d.ok ? 'green' : 'red',
    title: d.ok ? `Validation passed · ${d.valid_claims} grounded claims` : `Validation failed · ${d.valid_claims} claims valid`,
    body: (d.problems || []).length ? h('ul', { class: 'list-disc pl-4 text-rose-700 space-y-0.5' }, d.problems.slice(0, 6).map(p => h('li', null, p))) : null };
  if (ev === 'final') return { ic: 'flag', tone: (STATUS[d.status] || ['gray'])[0], title: 'Answer released',
    meta: [statusBadge(d.status), badge(`${d.confidence} confidence`, CONF_TONE[d.confidence])] };
  if (ev === 'error') return { ic: 'circle-x', tone: 'red', title: d.title || 'Agent error', body: d.message };
  return { ic: 'circle', tone: 'gray', title: ev };
}
function railItem({ ev, d, at }, earlier) {
  const { ic, tone, title, meta, body } = stageSpec(ev, d, earlier);
  return h('li', { class: 'relative pl-10' },
    h('span', { class: `absolute left-0 top-0 h-7 w-7 rounded-full grid place-items-center ring-4 ring-white ${DOT[tone] || DOT.gray}` }, icon(ic, 'w-3.5 h-3.5')),
    h('div', { class: 'flex items-start justify-between gap-2' },
      h('div', { class: 'text-[13px] font-medium text-slate-900 pt-1' }, title),
      h('span', { class: 'font-mono text-[11px] text-slate-400 pt-1.5 shrink-0 tabular-nums' }, `+${at.toFixed(2)}s`)),
    meta && h('div', { class: 'mt-1 flex flex-wrap gap-1.5' }, meta),
    body && h('div', { class: 'mt-1.5 text-xs text-slate-600 break-words' }, body));
}
function viewPipeline(m) {
  const flags = SIM_FLAGS.filter(f => m.body.simulate[f]);
  const seen = new Set();   // doc IDs every search so far has returned, in event order
  const rail = m.events.map(e => {
    const item = railItem(e, new Set(seen));
    if (e.ev === 'retrieval' || e.ev === 'tool_call') for (const x of e.d.hits || []) seen.add(x.doc_id);
    return item;
  });
  return [
    h('div', { class: 'flex flex-wrap items-center justify-between gap-2 mb-4' },
      h('div', { class: 'flex flex-wrap gap-1.5' }, badge(m.body.customer_id || 'no customer', m.body.customer_id ? 'indigo' : 'gray', 'user'),
        flags.map(f => badge(SIM_LABEL[f], 'amber', 'zap'))),
      h('span', { class: 'inline-flex items-center gap-1.5 font-mono text-xs text-slate-500' },
        m.status === 'running' ? badge('running', 'blue') : m.status === 'error' ? badge('failed', 'red') : badge('done', 'green'),
        h('span', { id: 'insp-clock', class: 'tabular-nums' }, clockText(m)))),
    h('ol', { class: 'rail space-y-3.5' }, rail,
      m.status === 'running' && h('li', { class: 'relative pl-10 py-1 text-xs text-slate-500 flex items-center gap-2' },
        h('span', { class: 'absolute left-1.5 top-1 h-4 w-4 rounded-full bg-white ring-2 ring-iris motion-safe:animate-pulse' }), 'Waiting for the next stage…')),
  ];
}
function citationBadge(c) {
  const calc = c.source_type === 'computed';
  const acc = calc || c.source_type === 'account' || c.authority === 'account';
  const nonPolicy = c.authority === 'non_policy';
  const tone = !c.valid ? 'red' : nonPolicy ? 'amber' : acc ? 'gray' : 'indigo';
  const ic = !c.valid ? 'octagon-alert' : nonPolicy ? 'triangle-alert' : calc ? 'gauge' : acc ? 'database' : 'file-text';
  const tip = [c.source_snippet && `“${c.source_snippet}”`, nonPolicy && 'Non-policy source: it cannot ground a decision on its own.', c.problem && `Problem: ${c.problem}`].filter(Boolean).join('\n');
  return h('button', { type: 'button', title: tip, class: `${pillCls(tone)} max-w-full hover:brightness-95`,
    onclick: () => acc ? openAccountCitation(c) : openPolicy(c.citation_id, { snippet: c.source_snippet, section: c.section, label: 'Cited snippet', problem: c.problem }) },
    icon(ic, 'w-3 h-3 shrink-0'), h('span', { class: 'font-mono' }, c.citation_id), h('span', { class: 'truncate max-w-[12rem] font-normal' }, `· ${c.section}`),
    nonPolicy && h('span', { class: 'font-semibold' }, '· non-policy'));
}
function claimItem(c, prefix, stripped) {
  return h('li', { id: `${prefix}-${c.id}`, class: `rounded-xl border p-3 ${stripped ? 'border-rose-200 bg-rose-50/40' : 'border-black/[.08] bg-white'}` },
    h('div', { class: 'flex items-start gap-3' },
      h('span', { class: `font-mono text-xs font-semibold rounded px-1.5 py-0.5 ${stripped ? 'bg-rose-100 text-rose-700' : 'bg-indigo-50 text-indigo-700'}` }, c.id),
      h('div', { class: 'flex-1 min-w-0 space-y-2' },
        h('p', { class: `text-sm ${stripped ? 'text-slate-600 line-through decoration-rose-300' : 'text-slate-800'}` }, c.text),
        h('div', { class: 'flex flex-wrap gap-1.5' }, (c.citations || []).length ? c.citations.map(citationBadge) : badge('no citation', 'red')),
        stripped && (c.problems || []).length > 0 && h('ul', { class: 'text-xs text-rose-700 list-disc pl-4 space-y-0.5' }, c.problems.map(p => h('li', null, p))),
        c.lexical_support != null && h('div', { class: 'text-[11px] text-slate-400' }, `lexical support ${fmt.num(c.lexical_support, 2)}`))));
}
function viewClaims(m) {
  if (!m.result) return pending(m, 'Claims');
  const r = m.result, claims = r.claims || [], stripped = r.stripped_claims || [], conflicts = r.conflicts || [];
  return [
    conflicts.length > 0 && inspSection('Policy conflicts', 'git-compare', h('div', { class: 'space-y-3' }, conflicts.map(cf =>
      h('div', { class: 'rounded-xl border border-orange-200 bg-orange-50/40 p-3 space-y-2.5' },
        h('div', { class: 'flex flex-wrap items-center gap-1.5' }, h('span', { class: 'font-mono text-xs font-semibold text-orange-800' }, cf.conflict_id),
          h('span', { class: 'text-sm font-medium text-slate-900' }, cf.topic), badge(cf.severity, cf.severity === 'contradiction' ? 'red' : 'amber')),
        Object.entries(cf.positions || {}).map(([doc, pos]) => h('div', { class: `rounded-lg border bg-white p-2.5 ${cf.prevailing_doc === doc ? 'border-emerald-300' : 'border-black/[.08]'}` },
          h('div', { class: 'flex items-center justify-between gap-2 mb-1' },
            h('button', { type: 'button', class: 'font-mono text-xs font-semibold text-indigo-700 hover:underline', onclick: () => openPolicy(doc, { snippet: pos, label: 'Conflicting position' }) }, doc),
            cf.prevailing_doc === doc && badge('prevails', 'green', 'check')),
          h('p', { class: 'text-[13px] text-slate-700' }, `“${pos}”`))),
        h('p', { class: 'text-[13px] text-slate-700' }, h('span', { class: 'font-semibold' }, 'Resolution: '), cf.resolution)))), { count: conflicts.length }),
    inspSection('Validated claims', 'list-checks', claims.length
      ? h('ol', { class: 'space-y-2' }, claims.map(c => claimItem(c, 'claim', false)))
      : muted('No claim passed validation, so no policy statement was shown to the customer.'), { count: claims.length }),
    stripped.length > 0 && inspSection('Removed by the validator', 'scissors', [
      h('p', { class: 'text-xs text-slate-500 mb-2' }, 'These failed grounding checks and were never shown to the customer.'),
      h('ol', { class: 'space-y-2' }, stripped.map(c => claimItem(c, 'stripped', true)))], { count: stripped.length }),
  ];
}
function viewDetails(m) {
  if (!m.result) return pending(m, 'Details');
  const r = m.result, tools = r.tools_called || [], guards = r.guardrails || [], u = r.usage || {};
  const cell = (label, value) => h('div', { class: 'rounded-lg bg-slate-50 px-3 py-2 min-w-0' },
    h('div', { class: 'text-[11px] text-slate-500' }, label), h('div', { class: 'font-mono text-sm font-medium text-slate-900 truncate', title: String(value) }, value));
  return [
    inspSection('Tools called', 'wrench', tools.length ? h('ul', { class: 'space-y-2' }, tools.map(t => h('li', { class: 'flex flex-wrap items-center gap-1.5 text-sm' },
      icon(TOOL_ICON[t.name] || 'wrench', 'w-4 h-4 text-slate-500'), h('span', { class: 'font-mono text-xs font-medium' }, t.name),
      badge(t.status, TOOL_TONE[t.status]), badge(fmt.ms(t.latency_ms), 'gray', 'clock'), t.attempts > 1 && badge(`${t.attempts} attempts`, 'amber', 'repeat'),
      toolArgs(t) && h('span', { class: 'basis-full pl-6 text-xs text-slate-500' }, toolArgs(t)),
      t.error && h('span', { class: 'basis-full pl-6 text-xs text-rose-700' }, t.error)))) : muted('No tools were called.'), { count: tools.length }),
    inspSection('Guardrails', 'shield', guards.length ? h('ul', { class: 'flex flex-wrap gap-1.5' }, guards.map(g => {
      const [name, ...rest] = g.split(':');
      return h('li', { class: pillCls('violet'), title: g }, icon('shield-check', 'w-3 h-3'), name, rest.length > 0 && h('span', { class: 'font-mono font-normal' }, rest.join(':')));
    })) : h('p', { class: 'text-sm text-slate-500 flex items-center gap-1.5' }, icon('circle-check', 'w-4 h-4 text-emerald-600'), 'No guardrail had to intervene.'), { count: guards.length }),
    inspSection('Usage', 'coins', h('div', { class: 'grid grid-cols-2 gap-2' },
      cell('Input tokens', fmt.int(u.input_tokens)), cell('Output tokens', fmt.int(u.output_tokens)),
      cell('Cache write', fmt.int(u.cache_write_tokens)), cell('Cache read', fmt.int(u.cache_read_tokens)),
      cell('Cost', fmt.usd(u.cost_usd)), cell('Latency', fmt.ms(r.latency_ms)),
      cell('Model calls', fmt.int(u.llm_calls)), cell('Model', r.model || '–'),
      cell('Prompt version', `v${r.prompt_version}`), cell('Refusal', r.refusal ? 'yes' : 'no'))),
  ];
}
function viewJson(m) {
  const data = m.result || { status: m.status, error: m.error, events: m.events.map(e => ({ event: e.ev, at_s: +e.at.toFixed(2), data: e.d })) };
  return [
    !m.result && h('p', { class: 'text-xs text-slate-500 mb-2' }, m.status === 'running' ? 'The answer is still running; these are the stage events so far.' : 'No answer was released; these are the stage events.'),
    h('pre', { class: 'rounded-xl bg-slate-900 text-slate-100 p-4 text-[11.5px] leading-5 font-mono overflow-auto' }, JSON.stringify(data, null, 2)),
  ];
}
const VIEWS = { pipeline: viewPipeline, claims: viewClaims, details: viewDetails, json: viewJson };
/** live = re-render of the same view while streaming: keep the reader's scroll position. */
function renderInspector(live = false) {
  const m = CHAT.selected, body = $('#insp-body');
  document.querySelectorAll('.insp-tab').forEach(t => t.setAttribute('aria-selected', String(t.dataset.view === CHAT.view)));
  const sub = $('#insp-sub');
  if (!m) {
    sub.textContent = 'Send a message to see how its answer was produced';
    sub.title = '';
    clear(body, inspectorEmpty());
    refreshIcons();
    return;
  }
  sub.textContent = `“${m.body.question}”`;
  sub.title = m.body.question;
  const top = body.scrollTop;
  clear(body, VIEWS[CHAT.view](m));
  body.scrollTop = live ? top : 0;
  refreshIcons();
}

/* =====================================================================================================
 * 5. Boot
 * ===================================================================================================== */
$('#composer').addEventListener('submit', e => { e.preventDefault(); send(); });
$('#question').addEventListener('input', () => { autosize(); syncSend(); });
$('#question').addEventListener('keydown', e => {
  if (e.key === 'Enter' && !e.shiftKey && !e.isComposing) { e.preventDefault(); send(); }
});
$('#suggest-btn').addEventListener('click', () => setSuggest($('#suggest-row').hidden));
clear($('#suggest-row'), SCENARIOS.map(sc => h('button', { type: 'button', class: 'chip shrink-0', title: `${sc.customer} · ${sc.q}`, onclick: () => runScenario(sc) },
  icon(sc.ic, 'w-3.5 h-3.5'), sc.label)));
$('#settings-btn').addEventListener('click', openSettings);
$('#settings-close').addEventListener('click', closeSettings);
$('#settings-done').addEventListener('click', closeSettings);
$('#settings-backdrop').addEventListener('click', closeSettings);
$('#settings-reset').addEventListener('click', () => { $('#customer').value = ''; for (const f of SIM_FLAGS) $(`#sim-${f}`).checked = false; renderContext(); });
$('#customer').addEventListener('change', renderContext);
for (const f of SIM_FLAGS) $(`#sim-${f}`).addEventListener('change', renderContext);
$('#inspector-btn').addEventListener('click', () => setInspector(!inspectorVisible()));
$('#inspector-close').addEventListener('click', () => setInspector(false));
$('#inspector-scrim').addEventListener('click', () => setInspector(false));
$('#new-chat').addEventListener('click', newChat);
$('#side-new-chat').addEventListener('click', () => { if (!desktop.matches) setSidebar(false); newChat(); });
// on small screens only one slide-over is open at a time
document.addEventListener('sidebarchange', e => {
  if (e.detail.open && !desktop.matches) $('#main').classList.remove('inspector-open');
  $('#inspector-btn').setAttribute('aria-expanded', String(inspectorVisible()));
});
document.querySelectorAll('.insp-tab').forEach(t => t.addEventListener('click', () => { CHAT.view = t.dataset.view; renderInspector(); }));
desktop.addEventListener('change', () => $('#inspector-btn').setAttribute('aria-expanded', String(inspectorVisible())));
// Escape closes the topmost layer. Capture phase, so an open policy drawer (closed by core.js) wins first.
document.addEventListener('keydown', e => {
  if (e.key !== 'Escape' || !$('#drawer').classList.contains('hidden')) return;
  if (!$('#settings').hidden) { e.preventDefault(); closeSettings(); }
  else if (!desktop.matches && inspectorVisible()) { e.preventDefault(); setInspector(false); }
}, true);

// the inspector starts open only where there is room for it beside a comfortable reading column
if (!matchMedia('(min-width: 1280px)').matches) $('#main').classList.add('inspector-hidden');
$('#inspector-btn').setAttribute('aria-expanded', String(inspectorVisible()));
renderSidebarScenarios();
loadCustomers();
renderContext();
renderWelcome();
renderInspector();
syncSend();
const cameToAsk = location.hash === '#ask';
if (cameToAsk) history.replaceState(null, '', location.pathname);
if (desktop.matches || cameToAsk) $('#question').focus({ preventScroll: true });
refreshIcons();
