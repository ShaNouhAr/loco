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

let session = null, started = false, manage = false, services = [], open = '', busy = '';
const dec = new TextDecoder();
const esc = s => String(s).replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;').replace(/"/g, '&quot;');
const plain = s => String(s || '').normalize('NFD').replace(/[\u0300-\u036f]/g, '').toLowerCase();
const parse = data => JSON.parse(dec.decode(data) || 'null');
function setStatus(text, kind = '') { statusEl.textContent = text; statusEl.className = 'aside small ' + (kind === 'err' ? 'err-text' : 'muted'); }
const toast = (text, kind) => { if (window.lrToast) window.lrToast(text, kind); else setStatus(text, kind === 'error' ? 'err' : ''); };

// Automatique, arrêté, sans déclencheur : un service qui devrait tourner.
const missing = s => s.state === 'stopped' && (s.startup === 'auto' || s.startup === 'delayed') && !s.trigger;
const SHOW = { all: () => true, running: s => s.state === 'running', stopped: s => s.state === 'stopped', missing };

function buttons(s) {
  if (!manage) return '';
  const one = (action, label) => '<button type="button" class="btn sm ghost" data-sv-do="' + action + '"' + (busy ? ' disabled' : '') + '>' + esc(label) + '</button>';
  if (busy === s.name) return '<span class="busy-note"><span class="spin"></span>' + esc(tr('en cours…')) + '</span>';
  if (s.state === 'stopped') return s.startup === 'disabled' ? '' : one('start', tr('Démarrer'));
  if (s.protected) return '<span class="muted small" title="' + esc(tr('Indispensable à Windows ou à la liaison avec loco')) + '">' + esc(tr('protégé')) + '</span>';
  return s.state === 'running' || s.state === 'paused' ? one('restart', tr('Redémarrer')) + one('stop', tr('Arrêter')) : '';
}

function row(s) {
  const [cls, label] = STATE[s.state] || ['', s.state];
  const line = document.createElement('tr');
  line.className = 'ev-row' + (open === s.name ? ' open' : '');
  line.tabIndex = 0;
  line.dataset.service = s.name;
  line.innerHTML = '<td class="sv-name"><b>' + esc(s.display || s.name) + '</b> <span class="mono small faint">' + esc(s.name) + '</span>' +
    (s.description ? '<span class="sv-desc small muted">' + esc(s.description) + '</span>' : '') + '</td>' +
    '<td class="nowrap" data-label="' + esc(tr('État')) + '"><span class="st' + (missing(s) ? ' warn' : cls ? ' ' + cls : '') + '">' + esc(label) + '</span></td>' +
    '<td class="nowrap small" data-label="' + esc(tr('Démarrage')) + '">' + esc(STARTUP[s.startup] || s.startup || '—') +
    (s.trigger ? ' <span class="faint" title="' + esc(tr('Windows le démarre quand il en a besoin')) + '">' + esc(tr('· déclencheur')) + '</span>' : '') + '</td>' +
    '<td class="small sv-account" data-label="' + esc(tr('Compte')) + '" title="' + esc(s.account || '') + '">' + esc((s.account || '—').replace(/^(NT AUTHORITY|AUTORITE NT)\\/i, '')) + '</td>' +
    (root.dataset.manage === '1' ? '<td class="sv-actions">' + buttons(s) + '</td>' : '');
  return line;
}

function render() {
  const chosen = showBox.querySelector('input:checked'), keep = SHOW[chosen ? chosen.value : 'all'], text = plain(textIn.value.trim());
  const shown = services.filter(s => keep(s) && (!text || plain(s.name + ' ' + s.display + ' ' + s.description).includes(text)));
  const detail = rows.querySelector('.ev-detail'), frag = document.createDocumentFragment();
  shown.forEach(s => { frag.appendChild(row(s)); if (s.name === open && detail) frag.appendChild(detail); });
  rows.replaceChildren(frag);
  if (!shown.some(s => s.name === open)) open = '';
  emptyEl.hidden = shown.length > 0;
  const n = x => x.toLocaleString(LANG);
  setStatus(shown.length === services.length ? tr('%(n)s services, %(r)s en cours', { n: n(services.length), r: n(services.filter(SHOW.running).length) })
    : tr('%(n)s services sur %(total)s', { n: n(shown.length), total: n(services.length) }));
}

async function load() {
  if (!session || !session.running) return;
  refreshBtn.disabled = true;
  if (!services.length) setStatus(tr('Lecture des services…'));
  try {
    const { data } = await session.request('list');
    services = (parse(data) || []).sort((a, b) => (a.display || a.name).localeCompare(b.display || b.name, LANG));
    render();
  } catch (err) { setStatus(err.message, 'err'); } finally { refreshBtn.disabled = false; }
}

const find = name => services.find(s => s.name === name);
const names = list => list.map(d => d.display || d.name).join(', ');

// Détail sous la ligne : chemin, processus, dépendances et, pour qui peut gérer, le type de démarrage.
async function showDetail(name) {
  const old = rows.querySelector('.ev-detail');
  if (old) old.remove();
  open = open === name ? '' : name;
  rows.querySelectorAll('.ev-row').forEach(l => l.classList.toggle('open', l.dataset.service === open));
  if (!open) return;
  const line = [...rows.children].find(l => l.dataset.service === name), detail = document.createElement('tr');
  detail.className = 'ev-detail';
  detail.innerHTML = '<td colspan="5"><p class="muted small">' + esc(tr('Chargement…')) + '</p></td>';
  line.after(detail);
  try {
    const d = parse((await session.request('detail', { service: name })).data);
    const list = l => l.length ? l.map(x => esc(x.display || x.name) + (x.running ? '' : ' <span class="faint">' + esc(tr('(arrêté)')) + '</span>')).join(', ') : esc(tr('aucun'));
    const facts = [[tr('Nom'), '<span class="mono">' + esc(d.name) + '</span>'], [tr('Compte'), esc(d.account || '—')],
      [tr('Processus'), d.pid ? esc(d.pid) : ''], [tr('Dernier code de sortie'), d.exit_code ? esc(d.exit_code) : ''],
      [tr('Exécutable'), d.path ? '<span class="mono break">' + esc(d.path) + '</span>' : ''],
      [tr('Dépend de'), list(d.depends_on || [])], [tr('Services qui en dépendent'), list(d.dependents || [])]]
      .filter(([, v]) => v).map(([k, v]) => '<dt>' + esc(k) + '</dt><dd>' + v + '</dd>').join('');
    const known = STARTUP[d.startup];
    const choice = manage && !d.protected && known ? '<label class="sv-startup small">' + esc(tr('Type de démarrage')) + ' <select data-sv-startup>' +
      Object.keys(STARTUP).map(k => '<option value="' + k + '"' + (k === d.startup ? ' selected' : '') + '>' + esc(STARTUP[k]) + '</option>').join('') + '</select></label>'
      : manage && d.protected ? '<p class="muted small">' + esc(tr('Service protégé : indispensable à Windows ou à la liaison avec loco, il ne peut être ni arrêté ni reconfiguré d’ici.')) + '</p>' : '';
    detail.firstChild.innerHTML = (d.description ? '<p class="ev-text">' + esc(d.description) + '</p>' : '') + '<dl class="kv small sv-facts">' + facts + '</dl>' + choice;
  } catch (err) { detail.firstChild.innerHTML = '<p class="err-text small">' + esc(err.message) + '</p>'; }
}

// Une demande à la fois : l'agent les traite dans l'ordre, et la liste relue ensuite montre aussi les services dépendants.
async function run(name, op, extra, done) {
  busy = name; render();
  try {
    await session.request(op, { service: name, ...extra });
    toast(done, 'ok');
  } catch (err) { toast(err.message, 'error'); }
  busy = '';
  if (open === name) { const detail = rows.querySelector('.ev-detail'); if (detail) detail.remove(); open = ''; }
  render();
  await load();
}

async function act(name, action) {
  const s = find(name), label = s.display || s.name;
  if (action === 'start') { run(name, 'control', { action }, tr('%(name)s est démarré.', { name: label })); return; }
  let running;
  try { running = (parse((await session.request('detail', { service: name })).data).dependents || []).filter(d => d.running); }
  catch (err) { toast(err.message, 'error'); return; }
  const restart = action === 'restart';
  const also = !running.length ? '' : ' ' + (restart ? tr('Ces services, qui en dépendent, seront redémarrés aussi : %(names)s.', { names: names(running) })
    : tr('Ces services, qui en dépendent, seront arrêtés aussi : %(names)s.', { names: names(running) }));
  const text = (restart ? tr('Le service est interrompu le temps du redémarrage.') : tr('Ce que ce service assure sur le poste cesse jusqu’à son redémarrage.')) + also;
  if (!await window.lrConfirm(restart ? tr('Redémarrer %(name)s ?', { name: label }) : tr('Arrêter %(name)s ?', { name: label }), text, restart ? tr('Redémarrer') : tr('Arrêter'))) return;
  run(name, 'control', { action, dependents: running.length > 0 }, restart ? tr('%(name)s est redémarré.', { name: label }) : tr('%(name)s est arrêté.', { name: label }));
}

async function startup(name, select) {
  const s = find(name), label = s.display || s.name, mode = select.value;
  if (mode === 'disabled' && !await window.lrConfirm(tr('Désactiver %(name)s ?', { name: label }),
    tr('Windows ne le démarrera plus, même quand un autre service en a besoin. S’il est en cours, il le reste jusqu’à son arrêt.'), tr('Désactiver'))) { select.value = s.startup; return; }
  run(name, 'startup', { mode }, tr('%(name)s : démarrage %(mode)s.', { name: label, mode: STARTUP[mode].toLowerCase() }));
}

rows.addEventListener('click', ev => {
  const line = ev.target.closest('.ev-row');
  if (!line || busy) return;
  const button = ev.target.closest('[data-sv-do]');
  if (button) act(line.dataset.service, button.dataset.svDo); else showDetail(line.dataset.service);
});
rows.addEventListener('keydown', ev => {
  if (!ev.target.matches('.ev-row') || busy || (ev.key !== 'Enter' && ev.key !== ' ')) return;
  ev.preventDefault(); showDetail(ev.target.dataset.service);
});
rows.addEventListener('change', ev => { if (ev.target.matches('[data-sv-startup]') && open && !busy) startup(open, ev.target); });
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
