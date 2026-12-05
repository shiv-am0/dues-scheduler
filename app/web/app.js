// Dues Scheduler: minimal UI over the REST API. No framework, no build step.
// Validation is intentionally left to the server (forms use `novalidate`):
// the API's error envelope { code, message, details[{path,message}] } is shown
// inline next to each field, so the UI and the API can never disagree on rules.

const $ = (sel, root = document) => root.querySelector(sel);
const $$ = (sel, root = document) => [...root.querySelectorAll(sel)];

/** Tiny DOM builder. Text is always set via text nodes, so user data can't inject HTML. */
function h(tag, attrs = {}, ...children) {
  const el = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs ?? {})) {
    if (v == null || v === false) continue;
    if (k === 'class') el.className = v;
    else if (k.startsWith('on')) el.addEventListener(k.slice(2), v);
    else el.setAttribute(k, v === true ? '' : v);
  }
  for (const c of children.flat()) if (c != null && c !== false) el.append(c instanceof Node ? c : String(c));
  return el;
}

// localStorage can throw (private mode, blocked storage): never let that break the app.
const store = {
  get: (k) => { try { return localStorage.getItem(k); } catch { return null; } },
  set: (k, v) => { try { v == null ? localStorage.removeItem(k) : localStorage.setItem(k, v); } catch { /* ignore */ } },
};

const state = {
  token: store.get('dues.token'),
  user: null,
  obligations: [],
  occurrences: [],
  scheduled: [],
  sent: [],
  duesFilter: 'open',
  remindersTab: 'scheduled',
  dev: false,
  simNow: null,
};

// ---------------------------------------------------------------- API client
class ApiError extends Error {
  constructor(status, body) {
    const e = body?.error ?? {};
    super(e.message || `Request failed (${status})`);
    Object.assign(this, { status, code: e.code, details: e.details, requestId: e.request_id });
  }
}

async function api(method, path, body, headers = {}) {
  const res = await fetch(path, {
    method,
    headers: {
      ...(body !== undefined && { 'content-type': 'application/json' }),
      ...(state.token && { authorization: `Bearer ${state.token}` }),
      ...headers,
    },
    body: body === undefined ? undefined : JSON.stringify(body),
  });
  const data = res.status === 204 ? null : await res.json().catch(() => null);
  if (!res.ok) throw new ApiError(res.status, data);
  return data;
}

// ---------------------------------------------------------------- formatting
const LABELS = { cook: 'Cook', cleaner: 'Cleaner', driver: 'Driver', dog_walker: 'Dog walker', rent: 'Rent', electricity: 'Electricity', other: 'Other' };
const CATEGORIES = { salary: ['cook', 'cleaner', 'driver', 'dog_walker', 'other'], bill: ['rent', 'electricity', 'other'] };

function money(minor, currency = 'INR') {
  if (minor == null) return 'Varies';
  const frac = minor % 100 ? 2 : 0;
  return new Intl.NumberFormat('en-IN', { style: 'currency', currency, minimumFractionDigits: frac, maximumFractionDigits: frac }).format(minor / 100);
}
const toMinor = (v) => (String(v).trim() === '' ? null : Math.round(Number(v) * 100));
const fromMinor = (m) => (m == null ? '' : String(m / 100));

function fmtDate(iso) {
  const [y, m, d] = iso.split('-').map(Number);
  return new Intl.DateTimeFormat('en-IN', { weekday: 'short', day: 'numeric', month: 'short', timeZone: 'UTC' }).format(Date.UTC(y, m - 1, d));
}
function fmtDateTime(iso) {
  return new Intl.DateTimeFormat('en-IN', {
    day: 'numeric', month: 'short', hour: 'numeric', minute: '2-digit', timeZone: state.user?.timezone,
  }).format(new Date(iso));
}
const localToday = () => new Intl.DateTimeFormat('en-CA', { timeZone: state.user.timezone }).format(new Date()); // YYYY-MM-DD
const daysBetween = (a, b) => Math.round((Date.parse(b) - Date.parse(a)) / 86_400_000);
const plural = (n, w) => `${n} ${w}${n === 1 ? '' : 's'}`;
function ordinal(n) {
  const s = ['th', 'st', 'nd', 'rd'], v = n % 100;
  return n + (s[(v - 20) % 10] || s[v] || s[0]);
}
function reminderKind(kind) {
  if (kind === 'due_day') return 'on the due date';
  if (kind === 'overdue') return 'overdue nudge';
  if (kind === 'snooze') return 'snoozed';
  const m = /^before_(\d+)d$/.exec(kind);
  return m ? `${plural(Number(m[1]), 'day')} before` : kind;
}
function offsetsText(days) {
  return [...days].sort((a, b) => b - a).map((d) => (d === 0 ? 'on the day' : `${d}d before`)).join(', ');
}
/** Same as a <input type=datetime-local> value, in the browser's timezone. */
function toLocalInput(date) {
  const p = (n) => String(n).padStart(2, '0');
  return `${date.getFullYear()}-${p(date.getMonth() + 1)}-${p(date.getDate())}T${p(date.getHours())}:${p(date.getMinutes())}`;
}
const avatar = (category, name) => h('div', { class: `avatar cat-${category}`, 'aria-hidden': 'true' }, (name || '?').trim().charAt(0).toUpperCase());

// ---------------------------------------------------------------- feedback
function toast(message, kind = 'info', sub) {
  const t = h('div', { class: `toast ${kind}`, role: kind === 'error' ? 'alert' : 'status' }, h('div', {}, message), sub && h('div', { class: 'toast-sub' }, sub));
  const box = $('#toasts');
  box.append(t);
  // Toasts live in a popover so they render above modal dialogs (both use the top layer;
  // re-showing moves the popover to the front).
  try { if (box.matches(':popover-open')) box.hidePopover(); box.showPopover(); } catch { /* no popover support */ }
  setTimeout(() => t.classList.add('out'), 4200);
  setTimeout(() => { t.remove(); if (!box.children.length) try { box.hidePopover(); } catch { /* ignore */ } }, 4600);
}
function showError(err) {
  if (!(err instanceof ApiError)) { console.error(err); toast('Network error: is the API running?', 'error'); return; }
  const sub = [err.status, err.code, err.requestId && `req ${err.requestId.slice(0, 8)}`].filter(Boolean).join(' · ');
  toast(err.message, 'error', sub);
}

function clearFieldErrors(form) {
  $$('.field-error', form).forEach((e) => (e.textContent = ''));
  $$('[aria-invalid]', form).forEach((e) => e.removeAttribute('aria-invalid'));
}
/** Put each { path, message } from the API next to its field. */
function applyFieldErrors(form, err) {
  for (const d of Array.isArray(err.details) ? err.details : []) {
    const key = String(d.path ?? '').split('.')[0];
    const slot = form.querySelector(`[data-error-for="${CSS.escape(key)}"]`);
    if (!slot) continue;
    slot.textContent = d.message;
    slot.closest('.field')?.querySelector('input, select')?.setAttribute('aria-invalid', 'true');
  }
}
/** Runs a form submit: disables the button, maps API errors to fields.
 *  Returns null on success, or the error. */
async function submitWith(form, fn) {
  clearFieldErrors(form);
  const btn = form.querySelector('[type=submit]');
  btn.disabled = true;
  try {
    await fn();
    return null;
  } catch (err) {
    if (err instanceof ApiError) applyFieldErrors(form, err);
    showError(err);
    return err;
  } finally {
    btn.disabled = false;
  }
}

// ---------------------------------------------------------------- data
async function loadAll() {
  const [user, obs, occ, scheduled, sent] = await Promise.all([
    api('GET', '/v1/users/me'),
    api('GET', '/v1/obligations?limit=100'),
    api('GET', '/v1/occurrences'),
    api('GET', '/v1/notifications?status=scheduled&limit=20'),
    api('GET', '/v1/notifications?status=sent&limit=20'),
  ]);
  Object.assign(state, { user, obligations: obs.data, occurrences: occ.data, scheduled: scheduled.data, sent: sent.data });
  render();
}

async function refresh() {
  try { await loadAll(); } catch (err) { if (err.status === 401) signOut(); else showError(err); }
}

// ---------------------------------------------------------------- render
function render() {
  renderHeader();
  renderSummary();
  renderDues();
  renderObligations();
  renderReminders();
  renderDev();
}

function renderHeader() {
  const u = state.user;
  $('#user-initial').textContent = u.name.charAt(0).toUpperCase();
  $('#user-name').textContent = u.name;
  $('#user-prefs').textContent = `${u.timezone} · reminders at ${u.reminder_time}`;
}

function sumLine(items, pick) {
  const known = items.filter((o) => pick(o) != null);
  const total = known.reduce((s, o) => s + pick(o), 0);
  const varying = items.length - known.length;
  return { total, varying };
}

function renderSummary() {
  const open = state.occurrences.filter((o) => o.status === 'upcoming' || o.status === 'overdue');
  const overdue = state.occurrences.filter((o) => o.status === 'overdue');
  const paid = state.occurrences.filter((o) => o.status === 'paid');
  const a = sumLine(open, (o) => o.amount_minor);
  const b = sumLine(overdue, (o) => o.amount_minor);
  const c = sumLine(paid, (o) => o.paid_amount_minor ?? o.amount_minor);
  $('#stat-due').textContent = money(a.total);
  $('#stat-due-sub').textContent = `${plural(open.length, 'payment')}${a.varying ? ` · ${a.varying} varying` : ''}`;
  $('#stat-overdue').textContent = money(b.total);
  $('#stat-overdue-sub').textContent = overdue.length ? `${plural(overdue.length, 'payment')} need attention` : 'All caught up';
  $('#stat-paid').textContent = money(c.total);
  $('#stat-paid-sub').textContent = plural(paid.length, 'payment');
}

const DUE_FILTERS = [
  ['open', 'To pay', (o) => o.status === 'upcoming' || o.status === 'overdue'],
  ['overdue', 'Overdue', (o) => o.status === 'overdue'],
  ['paid', 'Paid', (o) => o.status === 'paid'],
  ['skipped', 'Skipped', (o) => o.status === 'skipped'],
  ['all', 'All', () => true],
];

function renderTabs(container, tabs, current, onPick) {
  container.replaceChildren(...tabs.map(([key, label, count]) =>
    h('button', { class: 'tab', role: 'tab', type: 'button', 'aria-selected': String(key === current), onclick: () => onPick(key) },
      label, count != null && h('span', { class: 'count' }, count))));
}

function renderDues() {
  renderTabs($('#dues-tabs'), DUE_FILTERS.map(([k, l, f]) => [k, l, state.occurrences.filter(f).length]), state.duesFilter,
    (k) => { state.duesFilter = k; renderDues(); });
  const filter = DUE_FILTERS.find(([k]) => k === state.duesFilter)[2];
  const items = state.occurrences.filter(filter);
  const list = $('#dues-list');
  if (!items.length) {
    list.replaceChildren(h('li', { class: 'empty' }, state.obligations.length
      ? 'Nothing here.'
      : 'No dues yet. Add your first recurring payment →'));
    return;
  }
  list.replaceChildren(...items.map(dueItem));
}

function dueItem(o) {
  const ob = o.obligation;
  const today = localToday();
  const d = daysBetween(today, o.due_date);
  let badge;
  if (o.status === 'paid') badge = h('span', { class: 'badge paid' }, 'Paid');
  else if (o.status === 'skipped') badge = h('span', { class: 'badge' }, 'Skipped');
  else if (o.status === 'overdue') badge = h('span', { class: 'badge overdue' }, `Overdue ${plural(-d, 'day')}`);
  else if (d === 0) badge = h('span', { class: 'badge today' }, 'Due today');
  else badge = h('span', { class: 'badge upcoming' }, `In ${plural(d, 'day')}`);

  const open = o.status === 'upcoming' || o.status === 'overdue';
  const what = ob.kind === 'salary' ? `${LABELS[ob.category]} salary` : `${LABELS[ob.category]} bill`;
  return h('li', { class: `item${open ? '' : ' is-muted'}` },
    avatar(ob.category, ob.payee_name),
    h('div', {},
      h('div', { class: 'item-title' }, ob.payee_name),
      h('div', { class: 'item-sub' }, h('span', {}, `${what} · ${fmtDate(o.due_date)}`), badge)),
    h('div', { class: 'item-amount' }, o.status === 'paid' ? money(o.paid_amount_minor ?? o.amount_minor) : money(o.amount_minor)),
    open && h('div', { class: 'item-actions' },
      h('button', { class: 'btn ghost sm', type: 'button', onclick: () => snooze(o) }, 'Snooze 1 day'),
      h('button', { class: 'btn ghost sm', type: 'button', onclick: () => skip(o) }, 'Skip'),
      h('button', { class: 'btn primary sm', type: 'button', onclick: () => openPaid(o) }, 'Mark paid')));
}

function renderObligations() {
  const list = $('#obligation-list');
  if (!state.obligations.length) {
    list.replaceChildren(h('li', { class: 'empty' },
      h('div', {}, 'Add your cook, cleaner, driver, dog-walker, rent and electricity.'),
      h('button', { class: 'btn', type: 'button', onclick: addSampleHousehold }, 'Add a sample household')));
    return;
  }
  list.replaceChildren(...state.obligations.map((o) => {
    const paused = o.status === 'paused';
    return h('li', { class: `item${paused ? ' is-muted' : ''}` },
      avatar(o.category, o.payee_name),
      h('div', {},
        h('div', { class: 'item-title' }, o.payee_name),
        h('div', { class: 'item-sub' },
          h('span', {}, `${LABELS[o.category]} · ${ordinal(o.due_day)} of every month`),
          paused && h('span', { class: 'badge paused' }, 'Paused')),
        h('div', { class: 'item-sub' }, `Reminders: ${offsetsText(o.remind_days_before)}`)),
      h('div', { class: 'item-amount' }, money(o.amount_minor, o.currency)),
      h('div', { class: 'item-actions' },
        h('button', { class: 'btn ghost sm', type: 'button', onclick: () => openObligation(o) }, 'Edit'),
        h('button', { class: 'btn ghost sm', type: 'button', onclick: () => togglePause(o) }, paused ? 'Resume' : 'Pause'),
        h('button', { class: 'btn ghost sm danger', type: 'button', onclick: () => removeObligation(o) }, 'Delete')));
  }));
}

function renderReminders() {
  renderTabs($('#reminder-tabs'), [['scheduled', 'Upcoming', state.scheduled.length], ['sent', 'Sent', state.sent.length]],
    state.remindersTab, (k) => { state.remindersTab = k; renderReminders(); });
  const list = $('#reminder-list');
  const items = state.remindersTab === 'scheduled' ? state.scheduled : state.sent;
  if (!items.length) {
    list.replaceChildren(h('li', { class: 'empty' }, state.remindersTab === 'scheduled'
      ? 'No reminders scheduled.'
      : 'Nothing sent yet. Use time travel below to fire some.'));
    return;
  }
  list.replaceChildren(...items.map((n) => state.remindersTab === 'scheduled'
    ? h('li', { class: 'item' },
        h('div', {},
          h('div', { class: 'item-title' }, `${n.payee_name} · ${LABELS[n.category]}`),
          h('div', { class: 'item-sub' }, `${reminderKind(n.kind)} · for ${fmtDate(n.due_date)}`)),
        h('div', { class: 'item-sub' }, fmtDateTime(n.fire_at)))
    : h('li', { class: 'item' },
        h('div', {},
          h('div', { class: 'item-title' }, n.message),
          h('div', { class: 'item-sub' }, `via ${(n.channels ?? []).join(', ') || '—'}`)),
        h('div', { class: 'item-sub' }, fmtDateTime(n.sent_at)))));
}

function renderDev() {
  $('#dev-panel').hidden = !state.dev;
  if (!state.dev) return;
  const sim = state.simNow ?? new Date();
  $('#sim-now').textContent = `Simulated clock: ${fmtDateTime(sim.toISOString())}`;
  $('#tick-next').disabled = !state.scheduled.length;
  const input = $('#tick-at').elements.at;
  if (!input.value) input.value = toLocalInput(sim);
}

// ---------------------------------------------------------------- actions: dues
async function snooze(o) {
  try {
    const job = await api('POST', `/v1/occurrences/${o.id}/snooze`, { hours: 24 });
    toast(`We'll remind you again ${fmtDateTime(job.fire_at)}`, 'ok');
    await refresh();
  } catch (err) { showError(err); }
}

async function skip(o) {
  try {
    await api('POST', `/v1/occurrences/${o.id}/skip`);
    toast(`Skipped ${o.obligation.payee_name} for ${fmtDate(o.due_date)}. No more reminders for it.`, 'ok');
    await refresh();
  } catch (err) { showError(err); }
}

let paying = null;
function openPaid(o) {
  paying = o;
  const form = $('#paid-form');
  clearFieldErrors(form);
  $('#paid-desc').textContent = `${o.obligation.payee_name} · due ${fmtDate(o.due_date)}`;
  form.elements.amount.value = fromMinor(o.amount_minor);
  form.elements.paid_at.value = toLocalInput(new Date());
  $('#paid-dialog').showModal();
}

async function submitPaid(e) {
  e.preventDefault();
  const form = e.currentTarget;
  const f = form.elements;
  const body = {};
  const amount = toMinor(f.amount.value);
  if (amount != null) body.paid_amount_minor = amount;
  if (f.paid_at.value) body.paid_at = new Date(f.paid_at.value).toISOString();
  const ok = !(await submitWith(form, () => api('POST', `/v1/occurrences/${paying.id}/mark-paid`, body)));
  if (ok) {
    $('#paid-dialog').close();
    toast(`Marked paid. Remaining reminders for ${paying.obligation.payee_name} cancelled.`, 'ok');
    await refresh();
  }
}

// ---------------------------------------------------------------- actions: obligations
let editing = null;        // obligation being edited, or null when adding
let idempotencyKey = null; // one key per "Add" dialog: double-submits can't create duplicates

function fillCategories(form, kind, selected) {
  form.elements.category.replaceChildren(...CATEGORIES[kind].map((c) => h('option', { value: c, selected: c === selected }, LABELS[c])));
  $('#varies-wrap').hidden = kind !== 'bill';
  if (kind !== 'bill') form.elements.varies.checked = false;
  form.elements.amount.disabled = form.elements.varies.checked;
}

function openObligation(o = null) {
  editing = o;
  idempotencyKey = o ? null : crypto.randomUUID();
  const form = $('#obligation-form');
  form.reset();
  clearFieldErrors(form);
  $('#ob-dialog-title').textContent = o ? `Edit ${o.payee_name}` : 'Add recurring payment';
  const kind = o?.kind ?? 'salary';
  form.elements.kind.value = kind;
  if (o) {
    form.elements.payee_name.value = o.payee_name;
    form.elements.amount.value = fromMinor(o.amount_minor);
    form.elements.varies.checked = o.kind === 'bill' && o.amount_minor == null;
    form.elements.due_day.value = o.due_day;
    form.elements.notes.value = o.notes ?? '';
    $$('input[name=remind]', form).forEach((c) => (c.checked = o.remind_days_before.includes(Number(c.value))));
  }
  fillCategories(form, kind, o?.category);
  $('#obligation-dialog').showModal();
  form.elements.payee_name.focus();
}

function readObligationForm(form) {
  const f = form.elements;
  const kind = f.kind.value;
  const varies = kind === 'bill' && f.varies.checked;
  return {
    kind,
    category: f.category.value,
    payee_name: f.payee_name.value,
    amount_minor: varies ? null : toMinor(f.amount.value),
    due_day: f.due_day.value === '' ? null : Number(f.due_day.value),
    remind_days_before: $$('input[name=remind]:checked', form).map((c) => Number(c.value)),
    notes: f.notes.value.trim() || null,
  };
}

async function submitObligation(e) {
  e.preventDefault();
  const form = e.currentTarget;
  const body = readObligationForm(form);
  let message;
  const err = await submitWith(form, async () => {
    if (!editing) {
      const ob = await api('POST', '/v1/obligations', body, { 'idempotency-key': idempotencyKey });
      message = `Added ${ob.payee_name}. Reminders are scheduled.`;
      return;
    }
    // PATCH only what changed, guarded by the version we loaded (optimistic locking).
    const patch = {};
    for (const [k, v] of Object.entries(body)) {
      const cur = editing[k];
      const same = Array.isArray(v) ? JSON.stringify([...v].sort()) === JSON.stringify([...cur].sort()) : v === cur;
      if (!same) patch[k] = v;
    }
    if (!Object.keys(patch).length) { message = 'No changes.'; return; }
    await api('PATCH', `/v1/obligations/${editing.id}`, patch, { 'if-match': String(editing.version) });
    message = `Saved ${body.payee_name}. Future reminders were rescheduled.`;
  });
  if (!err) {
    $('#obligation-dialog').close();
    toast(message, 'ok');
    await refresh();
  } else if (err.code === 'VERSION_CONFLICT') {
    // Someone else (another device) changed it. Never retry with stale form
    // values, which would silently undo their change: reload the latest
    // version into the form and let the user re-apply their edit.
    await refresh();
    const latest = state.obligations.find((o) => o.id === editing.id);
    if (latest) {
      openObligation(latest);
      toast('This was changed elsewhere. Showing the latest version; please re-apply your edit.', 'info');
    } else $('#obligation-dialog').close();
  }
}

async function togglePause(o) {
  const status = o.status === 'paused' ? 'active' : 'paused';
  try {
    await api('PATCH', `/v1/obligations/${o.id}`, { status }, { 'if-match': String(o.version) });
    toast(status === 'paused' ? `Paused ${o.payee_name}. Pending reminders cancelled.` : `Resumed ${o.payee_name}.`, 'ok');
  } catch (err) { showError(err); }
  await refresh();
}

async function removeObligation(o) {
  if (!confirm(`Delete ${o.payee_name} (${LABELS[o.category]})?\n\nPending reminders are cancelled. Payment history is kept.`)) return;
  try {
    await api('DELETE', `/v1/obligations/${o.id}`);
    toast(`Deleted ${o.payee_name}.`, 'ok');
  } catch (err) { showError(err); }
  await refresh();
}

const SAMPLE = [
  { kind: 'salary', category: 'cook', payee_name: 'Ramesh', amount_minor: 800000, due_day: 1 },
  { kind: 'salary', category: 'cleaner', payee_name: 'Sunita', amount_minor: 500000, due_day: 1 },
  { kind: 'salary', category: 'driver', payee_name: 'Raju', amount_minor: 1800000, due_day: 1 },
  { kind: 'salary', category: 'dog_walker', payee_name: 'Vikram', amount_minor: 300000, due_day: 5 },
  { kind: 'bill', category: 'rent', payee_name: 'Mr. Sharma', amount_minor: 3500000, due_day: 5 },
  { kind: 'bill', category: 'electricity', payee_name: 'BESCOM', amount_minor: null, due_day: 15 },
];

async function addSampleHousehold(e) {
  e.currentTarget.disabled = true;
  try {
    for (const [i, item] of SAMPLE.entries()) {
      await api('POST', '/v1/obligations', item, { 'idempotency-key': `sample-${state.user.id}-${i}` });
    }
    toast('Added 4 staff salaries, rent and electricity.', 'ok');
  } catch (err) { showError(err); }
  await refresh();
}

// ---------------------------------------------------------------- actions: dev time travel
async function tick(at) {
  try {
    const r = await api('POST', '/dev/scheduler/tick', { now: at.toISOString() });
    state.simNow = at;
    store.set('dues.simNow', at.toISOString());
    $('#tick-at').elements.at.value = toLocalInput(at);
    const d = r.dispatched;
    const parts = [`sent ${d.sent}`, d.skipped && `skipped ${d.skipped} (paid, stale or too late)`, d.retried && `retried ${d.retried}`, d.failed && `failed ${d.failed}`].filter(Boolean);
    toast(`Scheduler ran at ${fmtDateTime(at.toISOString())}`, d.sent ? 'ok' : 'info', parts.join(' · '));
    if (d.sent) state.remindersTab = 'sent';
    await refresh();
  } catch (err) { showError(err); }
}

function simNow() {
  return state.simNow && state.simNow > new Date() ? state.simNow : new Date();
}

// ---------------------------------------------------------------- auth & settings
function populateTimezones() {
  const browserTz = Intl.DateTimeFormat().resolvedOptions().timeZone;
  let zones = [];
  try { zones = Intl.supportedValuesOf('timeZone'); } catch { /* older browsers */ }
  if (!zones.includes('Asia/Kolkata')) zones.push('Asia/Kolkata');
  if (browserTz && !zones.includes(browserTz)) zones.push(browserTz);
  zones.sort();
  for (const sel of $$('.tz-select')) {
    sel.replaceChildren(...zones.map((z) => h('option', { value: z }, z.replaceAll('_', ' '))));
    sel.value = browserTz || 'Asia/Kolkata';
  }
}

function show(view) {
  $('#auth-view').hidden = view !== 'auth';
  $('#app-view').hidden = view !== 'app';
}

function signIn(token) {
  state.token = token;
  store.set('dues.token', token);
}

function signOut() {
  state.token = null;
  store.set('dues.token', null);
  show('auth');
}

async function submitSignup(e) {
  e.preventDefault();
  const form = e.currentTarget;
  const f = form.elements;
  const body = { name: f.name.value, timezone: f.timezone.value, reminder_time: f.reminder_time.value || '09:00' };
  if (f.phone.value.trim()) body.phone = f.phone.value.trim();
  const ok = !(await submitWith(form, async () => {
    const r = await api('POST', '/v1/users', body);
    signIn(r.token);
    await loadAll();
  }));
  if (ok) { show('app'); toast(`Welcome, ${state.user.name}!`, 'ok'); }
}

async function submitToken(e) {
  e.preventDefault();
  const form = e.currentTarget;
  signIn(form.elements.token.value.trim());
  const ok = !(await submitWith(form, loadAll));
  if (ok) show('app');
  else { state.token = null; store.set('dues.token', null); }
}

function openSettings() {
  const form = $('#settings-form');
  clearFieldErrors(form);
  const u = state.user;
  form.elements.name.value = u.name;
  if (![...form.elements.timezone.options].some((o) => o.value === u.timezone)) {
    form.elements.timezone.append(h('option', { value: u.timezone }, u.timezone));
  }
  form.elements.timezone.value = u.timezone;
  form.elements.reminder_time.value = u.reminder_time;
  form.elements.token.value = state.token;
  $('#settings-dialog').showModal();
}

async function submitSettings(e) {
  e.preventDefault();
  const form = e.currentTarget;
  const f = form.elements;
  const patch = {};
  for (const k of ['name', 'timezone', 'reminder_time']) if (f[k].value !== state.user[k]) patch[k] = f[k].value;
  if (!Object.keys(patch).length) { $('#settings-dialog').close(); return; }
  const ok = !(await submitWith(form, () => api('PATCH', '/v1/users/me', patch)));
  if (ok) {
    $('#settings-dialog').close();
    toast(patch.timezone || patch.reminder_time ? 'Saved. Pending reminders were rescheduled.' : 'Saved.', 'ok');
    await refresh();
  }
}

// ---------------------------------------------------------------- wiring
function bind() {
  $('#signup-form').addEventListener('submit', submitSignup);
  $('#token-form').addEventListener('submit', submitToken);
  $('#sign-out').addEventListener('click', signOut);
  $('#open-settings').addEventListener('click', openSettings);
  $('#settings-form').addEventListener('submit', submitSettings);
  $('#copy-token').addEventListener('click', async () => {
    try { await navigator.clipboard.writeText(state.token); toast('Token copied.', 'ok'); }
    catch { $('#settings-form').elements.token.select(); }
  });

  $('#add-obligation').addEventListener('click', () => openObligation());
  const obForm = $('#obligation-form');
  obForm.addEventListener('submit', submitObligation);
  obForm.addEventListener('change', (e) => {
    if (e.target.name === 'kind') fillCategories(obForm, e.target.value);
    if (e.target.name === 'varies') obForm.elements.amount.disabled = e.target.checked;
  });
  $('#paid-form').addEventListener('submit', submitPaid);
  $$('[data-close]').forEach((b) => b.addEventListener('click', () => b.closest('dialog').close()));

  $('#tick-next').addEventListener('click', () => {
    const next = state.scheduled[0] && new Date(state.scheduled[0].fire_at);
    if (next) tick(next > simNow() ? next : simNow());
  });
  $('#tick-day').addEventListener('click', () => tick(new Date(simNow().getTime() + 86_400_000)));
  $('#tick-at').addEventListener('submit', (e) => {
    e.preventDefault();
    const v = e.currentTarget.elements.at.value;
    if (v) tick(new Date(v));
  });
  $('#tick-reset').addEventListener('click', () => {
    state.simNow = null;
    store.set('dues.simNow', null);
    $('#tick-at').elements.at.value = '';
    renderDev();
  });
}

async function boot() {
  populateTimezones();
  bind();
  const savedSim = store.get('dues.simNow');
  if (savedSim) state.simNow = new Date(savedSim);
  try { state.dev = (await api('GET', '/dev/status')).enabled === true; } catch { state.dev = false; }
  if (state.token) {
    try { await loadAll(); show('app'); return; } catch (err) { if (err.status !== 401) showError(err); signOut(); return; }
  }
  show('auth');
}

boot();
