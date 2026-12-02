/* Observateur d'événements d'un poste Windows (fiche du poste, onglet « Événements ») : les journaux sont lus par
   l'agent, à la demande, en lecture seule. La session s'ouvre à la première visite de l'onglet et se ferme avec la page. */

const root = document.getElementById('event-viewer');
if (!root) throw new Error('loco: observateur d’événements absent');

const tr = window.t || ((s, v) => Object.keys(v || {}).reduce((o, k) => o.split('%(' + k + ')s').join(v[k]), s));
const LANG = ({ en: 'en-US', es: 'es-ES' })[document.documentElement.lang] || 'fr-FR';
const LABELS = JSON.parse(root.dataset.logs || '{}');
const $ = sel => root.querySelector(sel);
const logSel = $('[data-ev-log]'), hoursSel = $('[data-ev-hours]'), textIn = $('[data-ev-text]');
const levelsBox = $('[data-ev-levels]'), auditBox = $('[data-ev-audit]'), rows = $('[data-ev-rows]');
const statusEl = $('[data-ev-status]'), emptyEl = $('[data-ev-empty]'), moreBtn = $('[data-ev-more]'), refreshBtn = $('[data-ev-refresh]');
const LEVEL = { 1: ['err', tr('Critique')], 2: ['err', tr('Erreur')], 3: ['warn', tr('Avertissement')], 4: ['', tr('Information')], 5: ['', tr('Détails')] };
const AUDIT = { failure: ['warn', tr('Échec de l’audit')], success: ['ok', tr('Succès de l’audit')] };

let session = null, started = false, next = 0, generation = 0;
const dec = new TextDecoder();
const esc = s => String(s).replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;').replace(/"/g, '&quot;');
function setStatus(text, kind = '') { statusEl.textContent = text; statusEl.className = 'aside small ' + (kind === 'err' ? 'err-text' : 'muted'); }
const when = ts => new Date(ts * 1000).toLocaleString(LANG, { day: '2-digit', month: 'short', year: 'numeric', hour: '2-digit', minute: '2-digit', second: '2-digit' });
const security = () => logSel.value === 'Security';

function filters() {
  const levels = [...levelsBox.querySelectorAll('input:checked')].map(i => Number(i.value));
  const audit = auditBox.querySelector('input:checked');
  const text = textIn.value.trim();
  const out = { log: logSel.value, hours: Number(hoursSel.value), max: 100 };
  if (security()) out.audit = audit ? audit.value : ''; else out.levels = levels;
  // « 4625 » seul : un numéro d'événement ; sinon du texte cherché dans le message et la source.
  if (/^\d{1,5}$/.test(text)) out.event_id = Number(text); else if (text) out.text = text;
  return out;
}

function row(e) {
  const [cls, label] = security() && e.audit ? AUDIT[e.audit] : (LEVEL[e.level] || LEVEL[4]);
  const tr_ = document.createElement('tr');
  tr_.className = 'ev-row';
  tr_.tabIndex = 0;
  tr_.dataset.record = e.record;
  tr_.innerHTML = '<td class="nowrap mono small">' + esc(when(e.time)) + '</td>' +
    '<td class="nowrap" data-label="' + esc(tr('Niveau')) + '"><span class="st' + (cls ? ' ' + cls : '') + '">' + esc(label) + '</span></td>' +
    // Comme l'observateur de Windows : « DistributedCOM » plutôt que « Microsoft-Windows-DistributedCOM » ; le nom complet en infobulle.
    '<td class="ev-src" data-label="' + esc(tr('Source')) + '" title="' + esc(e.source || '') + '">' + esc((e.source || '—').replace(/^Microsoft-Windows-/, '')) + '</td>' +
    '<td class="num mono" data-label="' + esc(tr('N°')) + '">' + esc(e.id) + '</td>' +
    '<td class="ev-msg">' + esc((e.message || '').split('\n')[0] || '—') + '</td>';
  tr_.addEventListener('click', () => toggle(tr_, e));
  tr_.addEventListener('keydown', ev => { if (ev.key === 'Enter' || ev.key === ' ') { ev.preventDefault(); toggle(tr_, e); } });
  return tr_;
}

// Détail d'un événement sous sa ligne : message complet, utilisateur, tâche, processus, et le XML d'origine replié.
async function toggle(line, e) {
  const open = line.nextElementSibling && line.nextElementSibling.classList.contains('ev-detail');
  if (open) { line.nextElementSibling.remove(); line.classList.remove('open'); return; }
  line.classList.add('open');
  const detail = document.createElement('tr');
  detail.className = 'ev-detail';
  detail.innerHTML = '<td colspan="5"><pre class="ev-text">' + esc(e.message || '—') + '</pre><p class="muted small">' + esc(tr('Chargement…')) + '</p></td>';
  line.after(detail);
  try {
    const { data } = await session.request('detail', { log: logSel.value, record: e.record });
    const d = JSON.parse(dec.decode(data));
    const facts = [[tr('Utilisateur'), d.user], [tr('Tâche'), d.task], [tr('Processus'), d.process || ''], [tr('Ordinateur'), d.computer], [tr('Enregistrement'), e.record]]
      .filter(([, v]) => v !== '' && v != null).map(([k, v]) => '<span><b>' + esc(k) + '</b> ' + esc(v) + '</span>').join('');
    detail.firstChild.innerHTML = '<pre class="ev-text">' + esc(d.message || e.message || '—') + '</pre><div class="ev-facts small">' + facts + '</div>' +
      (d.xml ? '<details class="ev-xml"><summary>' + esc(tr('XML de l’événement')) + '</summary><pre class="mono small">' + esc(d.xml) + '</pre></details>' : '');
  } catch (err) {
    detail.firstChild.querySelector('p').textContent = err.message;
  }
}

async function load(append = false) {
  if (!session || !session.running) return;
  const mine = ++generation;
  const query = filters();
  if (append && next) query.before = next;
  if (!append) { rows.innerHTML = ''; next = 0; }
  moreBtn.hidden = true; emptyEl.hidden = true; refreshBtn.disabled = true;
  setStatus(tr('Lecture du journal…'));
  try {
    const { header, data } = await session.request('query', query);
    if (mine !== generation) return;                       // une autre recherche est partie entre-temps
    const events = JSON.parse(dec.decode(data) || '[]');
    const frag = document.createDocumentFragment();
    events.forEach(e => frag.appendChild(row(e)));
    rows.appendChild(frag);
    next = header.next || 0;
    moreBtn.hidden = !header.more;
    const shown = rows.querySelectorAll('.ev-row').length;
    emptyEl.hidden = shown > 0;
    const count = shown === 1 ? tr('1 événement') : tr('%(n)s événements', { n: shown.toLocaleString(LANG) });
    setStatus(header.partial ? count + ' · ' + tr('recherche arrêtée après %(s)s événements parcourus : « Événements plus anciens » continue.', { s: Number(header.scanned).toLocaleString(LANG) })
      : count);
  } catch (err) {
    if (mine === generation) setStatus(err.message, 'err');
  } finally { if (mine === generation) refreshBtn.disabled = false; }
}

async function start() {
  if (started) return;
  started = true;
  setStatus(tr('Ouverture de la session…'));
  try {
    // Module versionné comme les autres fichiers statiques (gardés sept jours en cache) : jamais un ancien transport.
    const { openRelaySession } = await import(root.dataset.relay);
    session = await openRelaySession({ sessionUrl: root.dataset.sessionUrl, csrf: root.dataset.csrf, kind: 'events', link: root.dataset.link, t: tr,
      hold: on => window.locoHold && window.locoHold('events', on),
      onClosed: text => { setStatus(text + ' ' + tr('Rouvrez l’onglet pour reprendre.'), 'err'); started = false; refreshBtn.disabled = false; } });
    const { header } = await session.request('hello');
    logSel.innerHTML = '';
    (header.logs || []).forEach(l => {
      const o = document.createElement('option');
      o.value = l.name;
      o.textContent = (LABELS[l.name] || l.name) + (l.enabled === false ? ' (' + tr('désactivé') + ')' : '');
      logSel.appendChild(o);
    });
    root.querySelector('[data-ev-filters]').hidden = false;
    auditBox.hidden = !security(); levelsBox.hidden = security();
    load();
  } catch (err) { started = false; setStatus(err.message, 'err'); }
}

levelsBox.addEventListener('change', () => load());
auditBox.addEventListener('change', () => load());
logSel.addEventListener('change', () => { auditBox.hidden = !security(); levelsBox.hidden = security(); load(); });
hoursSel.addEventListener('change', () => load());
let typing = null;
textIn.addEventListener('input', () => { clearTimeout(typing); typing = setTimeout(() => load(), 500); });
refreshBtn.addEventListener('click', () => { if (session && session.running) load(); else start(); });
moreBtn.addEventListener('click', () => load(true));

// La session s'ouvre à la première visite de l'onglet (app.js bascule la classe « on » du panneau).
const panel = root.closest('.tab-panel');
const watch = () => { if (!panel || panel.classList.contains('on')) start(); };
if (panel) new MutationObserver(watch).observe(panel, { attributes: true, attributeFilter: ['class'] });
watch();
window.addEventListener('pagehide', () => { if (session) session.close(true); });
