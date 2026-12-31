/* Session relayée vers l'agent d'un poste (même transport que le gestionnaire de fichiers) : requêtes et réponses en
   trames [u32 en-tête][u32 données] + en-tête JSON + données, portées par les échanges HTTPS de /fleet/session/<id>/io
   (ou le canal persistant quand le serveur l'offre). Aucune adresse ni aucun jeton de poste dans le navigateur. */
const enc = new TextEncoder(), dec = new TextDecoder();
const bytes = s => { const raw = atob(s), out = new Uint8Array(raw.length); for (let i = 0; i < raw.length; i++) out[i] = raw.charCodeAt(i); return out; };
const base64 = d => { let out = ''; for (let i = 0; i < d.length; i += 8192) out += String.fromCharCode(...d.subarray(i, i + 8192)); return btoa(out); };

export class RefusedError extends Error {}

export async function openRelaySession({ sessionUrl, csrf, kind, link, hold, onClosed, t }) {
  const tr = t || (s => s);
  const response = await fetch(sessionUrl, { method: 'POST', body: new URLSearchParams({ csrf, kind }), credentials: 'same-origin',
    headers: { 'X-Requested-With': 'fetch' } });
  if (!response.ok) {
    const body = await response.json().catch(() => null);
    throw new RefusedError((body && body.error) || (response.status === 409 ? tr('Agent trop ancien ou trop de sessions ouvertes.')
      : tr('Ouverture refusée (%(status)s).').split('%(status)s').join(response.status)));
  }
  const info = await response.json(), { io } = info;
  let running = true, inputSeq = 0, outputAck = 0, queue = new Uint8Array(0), pending = null, inFlight = false;
  let failures = 0, quiet = 0, timer = null, nextId = 1, inbuf = new Uint8Array(0), channel = null, pushed = [];
  const waiting = new Map();
  if (hold) hold(true);

  const schedule = (delay = 0) => { if (!running || inFlight) return; clearTimeout(timer); timer = setTimeout(poll, delay); };
  function frame(header) {
    const hb = enc.encode(JSON.stringify(header)), out = new Uint8Array(8 + hb.length), view = new DataView(out.buffer);
    view.setUint32(0, hb.length); view.setUint32(4, 0); out.set(hb, 8);
    return out;
  }
  function feed(chunk) {
    const merged = new Uint8Array(inbuf.length + chunk.length); merged.set(inbuf); merged.set(chunk, inbuf.length); inbuf = merged;
    while (inbuf.length >= 8) {
      const view = new DataView(inbuf.buffer, inbuf.byteOffset, inbuf.byteLength), hlen = view.getUint32(0), dlen = view.getUint32(4);
      if (inbuf.length < 8 + hlen + dlen) break;
      let header;
      try { header = JSON.parse(dec.decode(inbuf.subarray(8, 8 + hlen))); } catch { stop(tr('Réponse du poste illisible.')); return; }
      const data = inbuf.slice(8 + hlen, 8 + hlen + dlen); inbuf = inbuf.slice(8 + hlen + dlen);
      const w = waiting.get(header.id);
      if (!w) continue;
      waiting.delete(header.id);
      if (header.ok) w.resolve({ header, data }); else w.reject(new Error(header.error || tr('Opération refusée par le poste.')));
    }
  }
  function absorb(d) {
    if (pending && d.ack >= pending.seq) pending = null;
    for (const p of d.packets) { if (p.seq <= outputAck) continue; feed(bytes(p.data)); outputAck = p.seq; }
    if (d.state === 'closed' && !d.packets.length) { stop(d.error || tr('Session fermée.')); return false; }
    return true;
  }
  async function poll() {
    if (!running || inFlight) return;
    inFlight = true; let busy = false;
    try {
      while (pushed.length) { const d = pushed.shift(); if (!d) continue; busy = busy || d.packets.length > 0; if (!absorb(d)) return; }
      if (!pending && queue.length) { const chunk = queue.subarray(0, 64 * 1024); queue = queue.slice(chunk.length); pending = { seq: ++inputSeq, data: base64(chunk) }; }
      const body = new URLSearchParams({ csrf, ack: String(outputAck) });
      if (pending) { body.set('seq', String(pending.seq)); body.set('data', pending.data); }
      const { status, data: d } = await (channel ? channel.exchange(body, 20000) : fetch(io, { method: 'POST', body, credentials: 'same-origin',
        headers: { 'X-Requested-With': 'fetch' }, signal: AbortSignal.timeout(20000) }).then(async r => ({ status: r.status, data: r.ok ? await r.json() : null })));
      if ([401, 403, 404, 409, 413].includes(status)) { stop(tr('Session indisponible ou accès révoqué.'), true); return; }
      if (status !== 200) throw new Error('HTTP ' + status);
      failures = 0; busy = busy || d.packets.length > 0;
      if (!absorb(d)) return;
    } catch (e) {
      if (++failures >= 10) { stop(tr('Connexion au serveur interrompue.'), true); return; }
    } finally { inFlight = false; }
    if (!running) return;
    if (busy || pending || queue.length || pushed.length || waiting.size) { quiet = 0; schedule(waiting.size && !busy ? 120 : 0); }
    else if (channel && channel.live) schedule(15000);
    else schedule(++quiet < 20 ? 150 : 600);
  }
  function stop(text, notify = false) {
    if (!running) return;
    running = false; clearTimeout(timer);
    if (channel) { channel.close(); channel = null; }
    waiting.forEach(w => w.reject(new Error(text || tr('Session fermée.')))); waiting.clear();
    if (hold) hold(false);
    if (onClosed) onClosed(text || tr('Session fermée.'));
    if (notify) close();
  }
  function close(beacon = false) {
    const data = new URLSearchParams({ csrf, close: '1' });
    if (beacon) navigator.sendBeacon(io, data);
    else fetch(io, { method: 'POST', body: data, credentials: 'same-origin', headers: { 'X-Requested-With': 'fetch' }, keepalive: true }).catch(() => {});
  }
  if (link) import(link).then(m => { if (running) channel = m.relayLink(io, d => { pushed.push(d); schedule(); }); }).catch(() => { /* HTTPS seul */ });
  poll();
  return {
    info,
    get running() { return running; },
    request(op, extra = {}) {
      if (!running) return Promise.reject(new Error(tr('Session fermée.')));
      const id = nextId++;
      return new Promise((resolve, reject) => {
        waiting.set(id, { resolve, reject });
        const f = frame(Object.assign({ id, op }, extra)), merged = new Uint8Array(queue.length + f.length);
        merged.set(queue); merged.set(f, queue.length); queue = merged; quiet = 0; schedule();
      });
    },
    close(beacon = false) { if (running) { stop(tr('Session fermée.')); close(beacon); } },
  };
}
