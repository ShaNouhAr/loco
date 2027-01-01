/* Services d'un poste Windows (fiche du poste, onglet « Services ») : lus et pilotés par l'agent, à la demande. La session
   s'ouvre à la première visite de l'onglet et se ferme avec la page. Les boutons ne sont là que pour qui peut gérer les
   services ; c'est le serveur qui contrôle chaque demande et l'inscrit au journal. */

const root = document.getElementById('service-manager');
if (!root) throw new Error('loco: gestion des services absente');

const tr = window.t || ((s, v) => Object.keys(v || {}).reduce((o, k) => o.split('%(' + k + ')s').join(v[k]), s));
const LANG = ({ en: 'en-US', es: 'es-ES' })[document.documentElement.lang] || 'fr-FR';
const $ = sel => root.querySelector(sel);
const rows = $('[data-sv-rows]'), statusEl = $('[data-sv-status]'), emptyEl = $('[data-sv-empty]'), lockEl = $('[data-sv-locked]');
const showBox = $('[data-sv-show]'), textIn = $('[data-sv-text]'), refreshBtn = $('[data-sv-refresh]');
const STATE = { running: ['ok', tr('En cours')], stopped: ['', tr('Arrêté')], paused: ['warn', tr('En pause')],
  start_pending: ['warn', tr('Démarrage…')], stop_pending: ['warn', tr('Arrêt…')], continue_pending: ['warn', tr('Reprise…')], pause_pending: ['warn', tr('Mise en pause…')] };
const STARTUP = { auto: tr('Automatique'), delayed: tr('Automatique (différé)'), manual: tr('Manuel'), disabled: tr('Désactivé') };

const ACCOUNT = { localsystem: tr('Système local'), 'nt authority\\system': tr('Système local'), 'nt authority\\localservice': tr('Service local'), 'nt authority\\networkservice': tr('Service réseau') };
const svg = d => '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">' + d + '</svg>';
const ICON = { start: svg('<path d="M7 4.5v15l12-7.5z" fill="currentColor"/>'), stop: svg('<rect x="6" y="6" width="12" height="12" rx="1.5" fill="currentColor"/>'),
  pause: svg('<path d="M8.5 5v14M15.5 5v14" stroke-width="3"/>'), resume: svg('<path d="M5.5 5v14" stroke-width="3"/><path d="M11 5v14l10-7z" fill="currentColor"/>'),
  restart: svg('<path d="M21 12a9 9 0 1 1-2.64-6.36"/><path d="M21 3v6h-6"/>'), lock: svg('<rect x="5" y="11" width="14" height="10" rx="2"/><path d="M8 11V7a4 4 0 0 1 8 0v4"/>'),
  more: svg('<path d="M4 7h9M19 7h1M4 17h1M11 17h9"/><circle cx="16" cy="7" r="2.5"/><circle cx="8" cy="17" r="2.5"/>') };
const ACTION = { start: tr('Démarrer'), stop: tr('Arrêter'), pause: tr('Suspendre'), resume: tr('Reprendre'), restart: tr('Redémarrer') };
const PROTECTED = tr('Service protégé : indispensable à Windows ou à la liaison avec loco, il ne peut être ni arrêté ni reconfiguré d’ici.');

let session = null, started = false, manage = false, recoveries = [], services = [], busy = '', sortKey = 'display', sortDown = false;
const dec = new TextDecoder();
const esc = s => String(s).replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;').replace(/"/g, '&quot;');
const plain = s => String(s || '').normalize('NFD').replace(/[\u0300-\u036f]/g, '').toLowerCase();
const parse = data => JSON.parse(dec.decode(data) || 'null');
function setStatus(text, kind = '') { statusEl.textContent = text; statusEl.className = 'aside small ' + (kind === 'err' ? 'err-text' : 'muted'); }
const toast = (text, kind) => { if (window.lrToast) window.lrToast(text, kind); else setStatus(text, kind === 'error' ? 'err' : ''); };

// Automatique, arrêté, sans déclencheur : un service qui devrait tourner.
const missing = s => s.state === 'stopped' && (s.startup === 'auto' || s.startup === 'delayed') && !s.trigger;
const SHOW = { all: () => true, running: s => s.state === 'running', stopped: s => s.state === 'stopped', missing };

// Ce qui s'applique au service dans son état : les autres commandes restent à leur place, grisées.
const can = (s, action) => manage && !busy && ({
  start: s.state === 'stopped' && s.startup !== 'disabled',
  stop: !s.protected && s.can_stop && (s.state === 'running' || s.state === 'paused'),
  pause: !s.protected && s.can_pause && s.state === 'running',
  resume: !s.protected && s.state === 'paused',
  restart: !s.protected && s.can_stop && (s.state === 'running' || s.state === 'paused') && s.startup !== 'disabled' })[action];
const actions = s => ['start', 'stop', s.state === 'paused' ? 'resume' : 'pause', 'restart'];
const tone = { start: ' go', resume: ' go', stop: ' halt' };

function tools(s) {
  const more = '<button type="button" class="sv-tool more" data-sv-open title="' + esc(tr('Propriétés')) + '" aria-label="' + esc(tr('Propriétés')) + '">' + ICON.more + '</button>';
  if (!manage) return '<span class="sv-tools read">' + more + '</span>';
  return '<span class="sv-tools">' + (busy === s.name ? '<span class="busy-note"><span class="spin"></span>' + esc(tr('en cours…')) + '</span>'
    : actions(s).map(a => '<button type="button" class="sv-tool' + (tone[a] || '') + '" data-sv-do="' + a + '" title="' + esc(ACTION[a]) + '" aria-label="' + esc(ACTION[a]) + '"' +
      (can(s, a) ? '' : ' disabled') + '>' + ICON[a] + '</button>').join('')) + more + '</span>';
}

const accountName = a => ACCOUNT[String(a || '').toLowerCase()] || a || '—';
const stateChip = s => { const [cls, label] = STATE[s.state] || ['', s.state]; return '<span class="st' + (missing(s) ? ' warn' : cls ? ' ' + cls : '') + '">' + esc(label) + '</span>'; };
const modes = mode => Object.keys(STARTUP).map(k => '<option value="' + k + '"' + (k === mode ? ' selected' : '') + '>' + esc(STARTUP[k]) + '</option>').join('');

function row(s) {
  const line = document.createElement('tr');
  line.className = 'ev-row';
  line.tabIndex = 0;
  line.dataset.service = s.name;
  const trigger = s.trigger ? ' title="' + esc(tr('Windows le démarre aussi quand il en a besoin (déclencheur)')) + '"' : '';
  line.innerHTML = '<td class="sv-name"><b>' + esc(s.display || s.name) + '</b> ' + (s.protected ? '<span class="sv-lock" title="' + esc(PROTECTED) + '">' + ICON.lock + '</span> ' : '') +
    '<span class="mono small faint">' + esc(s.name) + '</span>' + (s.description ? '<span class="sv-desc small muted">' + esc(s.description) + '</span>' : '') + '</td>' +
    '<td class="nowrap" data-label="' + esc(tr('État')) + '">' + stateChip(s) + '</td>' +
    '<td class="nowrap small" data-label="' + esc(tr('Démarrage')) + '"' + trigger + '>' + (manage && !s.protected && STARTUP[s.startup]
      ? '<select class="sv-mode" data-sv-startup aria-label="' + esc(tr('Type de démarrage de %(name)s', { name: s.display || s.name })) + '"' + (busy ? ' disabled' : '') + '>' + modes(s.startup) + '</select>'
      : esc(STARTUP[s.startup] || s.startup || '—')) + '</td>' +
    '<td class="small sv-account" data-label="' + esc(tr('Compte')) + '" title="' + esc(s.account || '') + '">' + esc(accountName(s.account)) + '</td>' +
    '<td class="sv-actions">' + tools(s) + '</td>';
  return line;
}

const sortText = s => sortKey === 'state' ? (STATE[s.state] || ['', s.state])[1] : sortKey === 'startup' ? STARTUP[s.startup] || s.startup : sortKey === 'account' ? accountName(s.account) : s.display || s.name;
function shownServices() {
  const chosen = showBox.querySelector('input:checked'), keep = SHOW[chosen ? chosen.value : 'all'], text = plain(textIn.value.trim());
  const by = (a, b) => String(a || '').localeCompare(String(b || ''), LANG);
  return services.filter(s => keep(s) && (!text || plain(s.name + ' ' + s.display + ' ' + s.description).includes(text)))
    .sort((a, b) => (sortDown ? -1 : 1) * by(sortText(a), sortText(b)) || by(a.display || a.name, b.display || b.name));
}

function render() {
  const shown = shownServices(), frag = document.createDocumentFragment();
  shown.forEach(s => frag.appendChild(row(s)));
  rows.replaceChildren(frag);
  emptyEl.hidden = shown.length > 0;
  const n = x => x.toLocaleString(LANG);
  setStatus(shown.length === services.length ? tr('%(n)s services, %(r)s en cours', { n: n(services.length), r: n(services.filter(SHOW.running).length) })
    : tr('%(n)s services sur %(total)s', { n: n(shown.length), total: n(services.length) }));
}

async function load() {
  if (!session || !session.running) return;
  refreshBtn.disabled = true;
  if (!services.length) setStatus(tr('Lecture des services…'));
  try { services = parse((await session.request('list')).data) || []; render(); }
  catch (err) { setStatus(err.message, 'err'); } finally { refreshBtn.disabled = false; }
}

const find = name => services.find(s => s.name.toLowerCase() === String(name).toLowerCase());
const names = list => list.map(d => d.display || d.name).join(', ');
const detail = async name => parse((await session.request('detail', { service: name })).data);

// Une demande à la fois : l'agent les traite dans l'ordre, et la liste relue ensuite montre aussi les services dépendants.
async function run(name, op, extra, done) {
  busy = name; render(); if (current) fillRun();
  let ok = false;
  try { await session.request(op, { service: name, ...extra }); ok = true; toast(done, 'ok'); }
  catch (err) { toast(err.message, 'error'); }
  busy = '';
  render();
  if (current && current.name === name) await refresh();
  await load();
  return ok;
}

async function act(name, action, args) {
  const s = find(name) || current, label = s.display || s.name;
  if (action === 'start') return run(name, 'control', args && args.length ? { action, args } : { action }, tr('%(name)s est démarré.', { name: label }));
  if (action === 'pause') return run(name, 'control', { action }, tr('%(name)s est suspendu.', { name: label }));
  if (action === 'resume') return run(name, 'control', { action }, tr('%(name)s a repris.', { name: label }));
  let running;
  try { running = ((await detail(name)).dependents || []).filter(d => d.running); }
  catch (err) { toast(err.message, 'error'); return false; }
  const restart = action === 'restart';
  const also = !running.length ? '' : ' ' + (restart ? tr('Ces services, qui en dépendent, seront redémarrés aussi : %(names)s.', { names: names(running) })
    : tr('Ces services, qui en dépendent, seront arrêtés aussi : %(names)s.', { names: names(running) }));
  const text = (restart ? tr('Le service est interrompu le temps du redémarrage.') : tr('Ce que ce service assure sur le poste cesse jusqu’à son redémarrage.')) + also;
  if (!await window.lrConfirm(restart ? tr('Redémarrer %(name)s ?', { name: label }) : tr('Arrêter %(name)s ?', { name: label }), text, ACTION[action], true)) return false;
  return run(name, 'control', { action, dependents: running.length > 0 }, restart ? tr('%(name)s est redémarré.', { name: label }) : tr('%(name)s est arrêté.', { name: label }));
}

const confirmDisable = label => window.lrConfirm(tr('Désactiver %(name)s ?', { name: label }),
  tr('Windows ne le démarrera plus, même quand un autre service en a besoin. S’il est en cours, il le reste jusqu’à son arrêt.'), tr('Désactiver'), true);
async function startup(name, select) {
  const s = find(name), label = s.display || s.name, mode = select.value;
  if (mode === 'disabled' && !await confirmDisable(label)) { select.value = s.startup; return; }
  run(name, 'startup', { mode }, tr('%(name)s : démarrage %(mode)s.', { name: label, mode: STARTUP[mode].toLowerCase() }));
}

/* ------------------------------------------------------------------ propriétés d'un service */

const props = $('[data-sv-props]'), form = $('[data-sv-form]'), field = form.elements, saveBtn = $('[data-sv-save]');
const out = key => props.querySelector('[data-sv-o="' + key + '"]');
let current = null, saved = {}, saving = false;
const note = (text, bad) => { out('note').textContent = text; out('note').className = 'dlg-f-note small ' + (bad ? 'err-text' : 'muted'); };
const FAIL = / ?\/fail=%1%$/;
const decimal = n => String(Math.round(n * 1e5) / 1e5);

// Chaque partie telle qu'elle partirait : seules celles qui ont changé depuis l'ouverture sont envoyées.
const PART = {
  startup: () => ({ mode: field.startup.value }),
  logon: () => field.who.value === 'other' ? { account: field.account.value.trim(), password: field.password.value, interact: false }
    : { account: field.who.value, password: '', interact: field.who.value === 'LocalSystem' && field.interact.checked },
  recovery: () => ({ actions: [0, 1, 2].map(i => field['fail' + i].value), reset: field.reset.value === '' ? -1 : Math.round(Number(field.reset.value) * 86400),
    restart_delay: Math.round(Number(field.restart_delay.value) * 60), reboot_delay: Math.round(Number(field.reboot_delay.value) * 60),
    command: field.command.value.trim() + (field.command.value.trim() && field.count.checked ? ' /fail=%1%' : ''), message: field.message.value.trim(), on_error: field.on_error.checked }),
};
const changed = () => Object.keys(PART).filter(k => saved[k] !== JSON.stringify(PART[k]()));

function sync() {
  const fails = PART.recovery().actions, who = field.who.value;
  const on = { system: who === 'LocalSystem', other: who === 'other', restart: fails.includes('restart'), run: fails.includes('run'), reboot: fails.includes('reboot') };
  props.querySelectorAll('[data-sv-if]').forEach(el => { el.hidden = !on[el.dataset.svIf]; });
  saveBtn.disabled = saving || !changed().length;
}

function fillRun() {
  const s = current;
  out('state').innerHTML = stateChip(s);
  out('run').innerHTML = !manage ? '' : busy ? '<span class="busy-note"><span class="spin"></span>' + esc(tr('en cours…')) + '</span>'
    : actions(s).map(a => '<button type="button" class="btn sm' + (a === 'stop' ? ' danger' : '') + '" data-sv-do="' + a + '"' + (can(s, a) ? '' : ' disabled') + '>' + ICON[a] + esc(ACTION[a]) + '</button>').join('');
  field.args.disabled = !can(s, 'start');
}

function fill(d) {
  current = d;
  $('#sv-props-title').textContent = d.display || d.name;
  out('name').textContent = d.name;
  out('description').textContent = d.description || '';
  out('facts').innerHTML = [[tr('Exécutable'), d.path ? '<span class="mono break">' + esc(d.path) + '</span>' : ''], [tr('Compte'), esc(accountName(d.account))],
    [tr('Processus'), d.pid ? esc(d.pid) : ''], [tr('Dernier code de sortie'), d.exit_code ? esc(d.exit_code) : '']]
    .filter(([, v]) => v).map(([k, v]) => '<dt>' + esc(k) + '</dt><dd>' + v + '</dd>').join('');
  for (const key of ['depends_on', 'dependents']) out(key).innerHTML = (d[key] || []).map(x => '<li><button type="button" class="linkbtn" data-sv-go="' + esc(x.name) + '">' + esc(x.display || x.name) + '</button>' +
    (x.running ? '' : ' <span class="faint">' + esc(tr('(arrêté)')) + '</span>') + '</li>').join('') || '<li class="muted">' + esc(tr('aucun')) + '</li>';

  const known = STARTUP[d.startup], editable = manage && !d.protected, r = d.recovery;
  field.startup.querySelectorAll('[data-other]').forEach(o => o.remove());
  if (!known) { const o = new Option(d.startup || '—', d.startup); o.dataset.other = ''; field.startup.add(o); }
  field.startup.value = d.startup; field.startup.disabled = !editable || !known;
  field.args.value = '';
  props.querySelector('[data-sv-args]').hidden = !manage;

  const account = String(d.account || ''), low = account.toLowerCase();
  const own = low === 'localsystem' || low === 'nt authority\\system' ? 'LocalSystem' : [...field.who.options].map(o => o.value).find(v => v.toLowerCase() === low);
  field.who.value = own || 'other';
  field.account.value = own ? '' : account;
  field.password.value = field.confirm.value = '';
  field.interact.checked = d.interact === true;
  const logon = props.querySelector('fieldset[data-sv-part=logon]');
  logon.disabled = !editable || !account;      // pilote : pas de compte

  const recovery = props.querySelector('fieldset[data-sv-part=recovery]'), actionsNow = r ? r.actions : ['none', 'none', 'none'];
  const allowed = actionsNow.every(a => recoveries.includes(a));
  for (const i of [0, 1, 2]) {
    [...field['fail' + i].options].forEach(o => { o.disabled = !recoveries.includes(o.value); });
    field['fail' + i].value = actionsNow[i];
  }
  field.reset.value = !r ? '0' : r.reset < 0 ? '' : decimal(r.reset / 86400);
  field.restart_delay.value = decimal((r ? r.restart_delay : 60) / 60);
  field.reboot_delay.value = decimal((r ? r.reboot_delay : 60) / 60);
  field.command.value = r ? r.command.replace(FAIL, '') : '';
  field.count.checked = !!r && FAIL.test(r.command);
  field.message.value = r ? r.message : '';
  field.on_error.checked = !!r && r.on_error;
  recovery.disabled = !editable || !r || !allowed;

  const text = !manage ? '' : d.protected ? PROTECTED : '';
  out('notice').textContent = text; out('notice').hidden = !text;
  saveBtn.hidden = !editable;
  saved = Object.fromEntries(Object.keys(PART).map(k => [k, JSON.stringify(PART[k]())]));
  note(r && editable && !allowed ? tr('Récupération en lecture seule : son action demande un droit que vous n’avez pas.') : '');
  fillRun(); sync();
}

async function refresh() {
  if (!current) return;
  const kept = current.name;
  try {
    const d = await detail(kept);
    if (!current || current.name !== kept) return;
    if (changed().length) { current = d; fillRun(); } else fill(d);      // saisie en cours : seul l'état est repris
  } catch (err) { note(err.message, true); }
}

async function openProps(name) {
  if (!session || !session.running) return;
  try { fill(await detail(name)); } catch (err) { toast(err.message, 'error'); return; }
  if (!props.open) { props.querySelector('[data-tab=sv-general]').click(); props.showModal(); }
}

// Mot de passe non confirmé, compte ou programme absent : dit avant l'envoi, sur le bon onglet.
function mistake(parts) {
  const at = (tab, name, text) => { props.querySelector('[data-tab=' + tab + ']').click(); field[name].focus(); return text; };
  if (parts.includes('logon') && field.who.value === 'other') {
    const account = field.account.value.trim(), free = /\$$/.test(account) || /^NT SERVICE\\/i.test(account);
    if (!account) return at('sv-logon', 'account', tr('Indiquez le compte.'));
    if (!free && !field.password.value) return at('sv-logon', 'password', tr('Indiquez le mot de passe du compte.'));
    if (field.password.value !== field.confirm.value) return at('sv-logon', 'confirm', tr('Les deux mots de passe sont différents.'));
  }
  if (parts.includes('recovery')) {
    const wrong = ['reset', 'restart_delay', 'reboot_delay'].find(k => !field[k].checkValidity() || (k !== 'reset' && field[k].value === ''));
    if (wrong) return at('sv-recovery', wrong, tr('Durée invalide.'));
    if (PART.recovery().actions.includes('run') && !field.command.value.trim()) return at('sv-recovery', 'command', tr('Indiquez le programme à exécuter.'));
  }
  return '';
}

form.addEventListener('submit', async ev => {
  ev.preventDefault(); ev.stopPropagation();      // envoi par la session : app.js n'a pas à mettre le bouton en attente
  const parts = changed(), name = current.name, label = current.display || name;
  if (saving || busy || !parts.length) return;
  const wrong = mistake(parts);
  if (wrong) { note(wrong, true); return; }
  if (parts.includes('startup') && field.startup.value === 'disabled' && !await confirmDisable(label)) return;
  saving = true; saveBtn.classList.add('loading'); sync(); note('');
  let failed = '';
  for (const part of parts) {
    const values = PART[part]();
    try { await session.request(part, { service: name, ...values }); saved[part] = JSON.stringify(values); }
    catch (err) { failed = err.message; break; }
  }
  saving = false; saveBtn.classList.remove('loading'); sync();
  if (failed) note(failed, true);
  else { toast(tr('%(name)s : réglages enregistrés.', { name: label }), 'ok'); await refresh(); }
  load();
});
form.addEventListener('input', sync);
form.addEventListener('change', sync);
// Arguments séparés par des espaces, « "deux mots" » compris.
const split = text => (text.match(/"[^"]*"|[^\s"]+/g) || []).map(a => a.replace(/^"|"$/g, ''));
props.addEventListener('click', async ev => {
  const button = ev.target.closest('[data-sv-do]'), link = ev.target.closest('[data-sv-go]');
  if (button && !busy && !saving) act(current.name, button.dataset.svDo, split(field.args.value));
  if (!link || saving) return;
  if (changed().length && !await window.lrConfirm(tr('Abandonner les changements ?'), tr('Ce qui n’est pas enregistré est perdu.'), tr('Abandonner'))) return;
  openProps(link.dataset.svGo);
});
props.addEventListener('close', ev => { if (ev.target === props) { current = null; field.password.value = field.confirm.value = ''; } });

/* ------------------------------------------------------------------ liste */

rows.addEventListener('click', ev => {
  const line = ev.target.closest('.ev-row'), button = ev.target.closest('[data-sv-do]');
  if (!line || (!button && ev.target.closest('select, .sv-tools') && !ev.target.closest('[data-sv-open]'))) return;
  if (button) { if (!busy) act(line.dataset.service, button.dataset.svDo); } else openProps(line.dataset.service);
});
rows.addEventListener('keydown', ev => {
  if (!ev.target.matches('.ev-row') || (ev.key !== 'Enter' && ev.key !== ' ')) return;
  ev.preventDefault(); openProps(ev.target.dataset.service);
});
rows.addEventListener('change', ev => { if (ev.target.matches('[data-sv-startup]') && !busy) startup(ev.target.closest('.ev-row').dataset.service, ev.target); });
root.querySelectorAll('[data-sv-sort]').forEach(button => button.addEventListener('click', () => {
  sortDown = sortKey === button.dataset.svSort && !sortDown; sortKey = button.dataset.svSort;
  root.querySelectorAll('.sv-table th').forEach(th => th.removeAttribute('aria-sort'));
  button.parentElement.setAttribute('aria-sort', sortDown ? 'descending' : 'ascending');
  render();
}));
$('[data-sv-export]').addEventListener('click', () => {
  // Une valeur commençant par = + - @ serait une formule pour un tableur : elle est neutralisée.
  const cell = v => '"' + String(v == null ? '' : v).replace(/^[=+\-@\t\r]/, "'$&").replace(/"/g, '""') + '"';
  const lines = [[tr('Nom affiché'), tr('Nom'), tr('Description'), tr('État'), tr('Démarrage'), tr('Compte')]]
    .concat(shownServices().map(s => [s.display, s.name, s.description, (STATE[s.state] || ['', s.state])[1], STARTUP[s.startup] || s.startup, accountName(s.account)]));
  const link = document.createElement('a');
  link.href = URL.createObjectURL(new Blob(['\ufeff' + lines.map(l => l.map(cell).join(';')).join('\r\n')], { type: 'text/csv' }));
  link.download = 'services-' + root.dataset.host + '.csv';
  link.click();
  setTimeout(() => URL.revokeObjectURL(link.href), 10000);
});
showBox.addEventListener('change', render);
textIn.addEventListener('input', render);
refreshBtn.addEventListener('click', () => { if (session && session.running) load(); else start(); });
$('[data-sv-unlock]').addEventListener('click', () => document.dispatchEvent(new CustomEvent('loco:unlock')));
// Mot de passe du poste réservé donné : la session est rouverte, avec les actions cette fois.
document.addEventListener('loco:unlocked', () => { if (lockEl.hidden) return; if (session) session.close(); started = false; start(); });

async function start() {
  if (started) return;
  started = true;
  setStatus(tr('Ouverture de la session…'));
  try {
    const { openRelaySession } = await import(root.dataset.relay);
    session = await openRelaySession({ sessionUrl: root.dataset.sessionUrl, csrf: root.dataset.csrf, kind: 'services', link: root.dataset.link, t: tr,
      hold: on => window.locoHold && window.locoHold('services', on),
      onClosed: text => { setStatus(text + ' ' + tr('Rouvrez l’onglet pour reprendre.'), 'err'); started = false; refreshBtn.disabled = false; } });
    manage = session.info.manage === true;
    recoveries = session.info.recovery || [];
    lockEl.hidden = !session.info.reserved_by;
    lockEl.querySelector('span').textContent = session.info.reserved_by ? tr('Poste réservé par %(owner)s : les services se consultent, mais les modifier demande son mot de passe.', { owner: session.info.reserved_by }) : '';
    $('[data-sv-filters]').hidden = false;
    await load();
  } catch (err) { started = false; setStatus(err.message, 'err'); }
}

// La session s'ouvre à la première visite de l'onglet (app.js bascule la classe « on » du panneau).
const panel = root.closest('.tab-panel');
const watch = () => { if (!panel || panel.classList.contains('on')) start(); };
if (panel) new MutationObserver(watch).observe(panel, { attributes: true, attributeFilter: ['class'] });
watch();
window.addEventListener('pagehide', () => { if (session) session.close(true); });
