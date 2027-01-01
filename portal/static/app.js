/* loco — interactions du portail, sans dépendance. */
(function () {
  "use strict";

  var $ = function (sel, root) { return (root || document).querySelector(sel); };
  var $$ = function (sel, root) { return Array.prototype.slice.call((root || document).querySelectorAll(sel)); };

  // Traductions : t(texte) renvoie la version de la langue de la page (textes fournis par le portail).
  var I18N = {};
  try { I18N = JSON.parse(($("#i18n-js") || {}).textContent || "{}"); } catch (e) { I18N = {}; }
  var t = function (text, values) {
    var out = I18N[text] || text;
    if (values) Object.keys(values).forEach(function (k) { out = out.split("%(" + k + ")s").join(values[k]); });
    return out;
  };
  window.t = t;

  function appLogo(img) {
    if (img.matches && img.matches("img[data-app-logo]")) {
      img.parentNode.classList.toggle("has-logo", img.complete && img.naturalWidth > 0);
    }
  }
  document.addEventListener("load", function (e) { appLogo(e.target); }, true);
  document.addEventListener("error", function (e) { appLogo(e.target); }, true);
  $$("img[data-app-logo]").forEach(appLogo);

  if (!window.matchMedia("(prefers-reduced-motion: reduce)").matches) {
    $$("#fleet-table .res-bar .fill").forEach(function (bar) {
      if (bar.animate) bar.animate([{ transform: "scaleX(0)" }, { transform: "scaleX(1)" }],
        { duration: 520, easing: "cubic-bezier(.2,.7,.3,1)" });
    });
  }

  /* ---------------------------------------------------------------- navigation */

  var navGroups = $$(".nav-group");
  function openNav(group, open) {
    if (open) navGroups.forEach(function (other) { if (other !== group) openNav(other, false); });
    group.open = open;
    $("summary", group).setAttribute("aria-expanded", String(open));
  }
  navGroups.forEach(function (group) {
    var summary = $("summary", group);
    summary.addEventListener("click", function (e) {
      e.preventDefault();
      openNav(group, !group.open);
    });
    var hoverTimer;
    group.addEventListener("pointerenter", function (e) {
      if (e.pointerType !== "mouse") return;
      clearTimeout(hoverTimer);
      hoverTimer = setTimeout(function () { openNav(group, true); }, 90);        // petit délai : pas d'ouverture au survol fugace
    });
    group.addEventListener("pointerleave", function (e) {
      if (e.pointerType !== "mouse") return;
      clearTimeout(hoverTimer);
      hoverTimer = setTimeout(function () { if (!group.contains(document.activeElement)) openNav(group, false); }, 220);   // grâce : on tolère le trajet en diagonale
    });
    group.addEventListener("focusout", function () {
      setTimeout(function () { if (!group.contains(document.activeElement)) openNav(group, false); }, 0);
    });
    group.addEventListener("keydown", function (e) {
      if (e.key === "Escape" && group.open) {
        e.preventDefault();
        openNav(group, false);
        summary.focus();
      } else if (e.key === "ArrowDown" && e.target === summary) {
        e.preventDefault();
        openNav(group, true);
        $(".nav-panel a", group).focus();
      }
    });
    group.addEventListener("toggle", function () { summary.setAttribute("aria-expanded", String(group.open)); });
  });
  document.addEventListener("pointerdown", function (e) {
    navGroups.forEach(function (group) { if (!group.contains(e.target)) openNav(group, false); });
  });

  // Sur un petit écran, la barre tient toujours sur sa ligne : elle se resserre par étapes (voir .nav.fit-* du CSS),
  // mesurées dans la fenêtre réelle — le nombre de menus et la longueur des libellés varient selon le compte et la langue.
  (function (nav) {
    if (!nav) return;
    var levels = ["fit-1", "fit-2", "fit-3"];
    var fit = function () {
      levels.forEach(function (c) { nav.classList.remove(c); });
      for (var i = 0; i < levels.length && nav.scrollWidth > nav.clientWidth + 1; i++) nav.classList.add(levels[i]);
    };
    fit();
    window.addEventListener("resize", fit);
    if (document.fonts && document.fonts.ready) document.fonts.ready.then(fit);
  })($(".top .nav"));

  /* ---------------------------------------------------------------- formats */

  var LANG = document.documentElement.lang || "fr";
  var UNITS = LANG === "fr" ? ["o", "Ko", "Mo", "Go", "To"] : ["B", "KB", "MB", "GB", "TB"];
  // L'unité suivante dès mille (999,9 Mo au plus, puis 0,98 Go) : jamais « 1021,9 Mo ». Comme util.human côté serveur.
  function bytes(n) {
    n = Number(n) || 0;
    var i = 0;
    while (n >= 999.95 && i < UNITS.length - 1) { n /= 1024; i++; }
    var num = n.toFixed(n < 10 ? 2 : 1);
    return (i === 0 ? String(Math.round(n)) : LANG === "en" ? num : num.replace(".", ",")) + " " + UNITS[i];
  }
  window.lrBytes = bytes;

  function get(obj, path) {
    return path.split(".").reduce(function (o, k) { return o == null ? undefined : o[k]; }, obj);
  }

  // Couleur de niveau d'une jauge ou d'une courbe qui porte ses seuils (data-warn, data-err) : normale, orange, rouge.
  function level(el, v) {
    if (!el || !el.dataset || !el.dataset.err) return;
    var err = v >= Number(el.dataset.err), warn = !err && v >= Number(el.dataset.warn);
    el.classList.toggle("err", err);
    el.classList.toggle("warn", warn);
  }

  // Met à jour les éléments [data-bind] à partir d'un objet JSON (actualisation en direct).
  function bind(data) {
    $$("[data-bind]").forEach(function (el) {
      var v = get(data, el.dataset.bind);
      if (v === undefined) return;
      switch (el.dataset.fmt) {
        case "bytes": el.textContent = bytes(v); break;
        case "pct": el.textContent = Math.round(v) + " %"; break;
        case "meter":
          el.style.width = Math.max(0, Math.min(100, v)) + "%";
          level(el.parentNode, v);
          break;
        case "service":
          el.className = "st " + (v ? "ok" : "err");
          el.textContent = v ? t("actif") : t("arrêté");
          break;
        default: el.textContent = typeof v === "number" ? v.toLocaleString(LANG === "en" ? "en-US" : "fr-FR") : v;
      }
    });
  }
  window.lrBind = bind;

  /* ---------------------------------------------------------------- thème */

  /* Apparence : thème, accent, transparence et fond. Connecté → enregistré sur le compte (POST, dé-rebondi) ;
     déconnecté (page de connexion) → mémorisé dans le navigateur. Le menu rapide et la fenêtre « Apparence »
     partagent ce contrôleur ; theme.js a déjà appliqué l'apparence avant l'affichage. */
  (function () {
    var root = document.documentElement;
    var ap = $("#appearance-dialog");
    var isUser = function () { return root.dataset.appearance === "user"; };
    function readAlpha(value) {
      var alpha = parseInt(value, 10);
      return alpha >= 0 && alpha <= 100 ? alpha : 100;
    }

    function applyAlpha(a) {
      a = readAlpha(a);
      if (a < 100) { root.dataset.alpha = a; root.style.setProperty("--surface-alpha", (a / 100).toFixed(2)); }
      else { delete root.dataset.alpha; root.style.removeProperty("--surface-alpha"); }
    }
    function current() {
      return { theme: root.dataset.theme || "oled", accent: root.dataset.accent || "neutral",
               alpha: readAlpha(root.dataset.alpha), bg: root.dataset.bg || "" };
    }
    function setBg(v) { if (v) root.dataset.bg = v; else delete root.dataset.bg; }

    function sync() {
      var c = current();
      $$("[data-set-theme]").forEach(function (b) { b.setAttribute("aria-checked", b.dataset.setTheme === c.theme); });
      $$("[data-set-accent]").forEach(function (b) { b.setAttribute("aria-checked", b.dataset.setAccent === c.accent); });
      $$("[data-set-bg]").forEach(function (b) { b.setAttribute("aria-checked", b.dataset.setBg === c.bg); });
      $$("[data-preset]").forEach(function (b) {
        b.setAttribute("aria-checked", b.dataset.theme === c.theme && b.dataset.accent === c.accent &&
          readAlpha(b.dataset.alpha) === c.alpha && (b.dataset.bg || "") === c.bg);
      });
      if (ap) {
        var range = ap.querySelector("[data-set-alpha]");
        if (range) { range.value = c.alpha; range.style.setProperty("--range-pct", c.alpha + "%"); }
        var lbl = ap.querySelector("[data-alpha-val]"); if (lbl) lbl.textContent = c.alpha + " %";
      }
      syncLogin();
    }

    // Bouton « Appliquer à la connexion » (droit de configurer le serveur) : inutile si l'écran de connexion a déjà
    // cette apparence, impossible avec une image personnelle, servie seulement à son compte.
    function loginState(name) {
      $$("[data-login-state]", ap).forEach(function (p) { p.classList.toggle("hidden", p.dataset.loginState !== name); });
    }
    function syncLogin() {
      var btn = ap && ap.querySelector("[data-apply-login]");
      if (!btn) return;
      var c = current(), l = {};
      try { l = JSON.parse(ap.dataset.login); } catch (err) { /* rien à comparer */ }
      var same = c.theme === l.theme && c.accent === l.accent && c.alpha === l.alpha && c.bg === l.bg, personal = c.bg === "u";
      btn.disabled = same || personal;
      loginState(personal ? "personal" : same ? "same" : "apply");
    }

    var saveTimer = null, saving = Promise.resolve();
    function sendNow() {
      saveTimer = null;
      var c = current(), fd = new FormData();
      fd.append("csrf", ap ? ap.dataset.csrf : "");
      fd.append("theme", c.theme); fd.append("accent", c.accent);
      fd.append("alpha", c.alpha); fd.append("bg", c.bg);
      saving = fetch("/account/appearance", { method: "POST", body: fd, credentials: "same-origin" }).catch(function () {});
      return saving;
    }
    // Enregistrement en attente (dé-rebondi) envoyé tout de suite, ou celui déjà parti attendu : avant un rechargement
    // de la page, qui sinon pourrait arriver au serveur avant lui et montrer l'apparence d'avant.
    function flushSave() {
      if (!saveTimer) return saving;
      clearTimeout(saveTimer);
      return sendNow();
    }
    function persist() {
      var c = current();
      if (isUser()) {
        clearTimeout(saveTimer);
        saveTimer = setTimeout(sendNow, 250);
      } else {
        try {
          localStorage.setItem("lr-theme", c.theme); localStorage.setItem("lr-accent", c.accent);
          localStorage.setItem("lr-alpha", String(c.alpha)); localStorage.setItem("lr-bg", c.bg);
        } catch (err) { /* navigation privée */ }
      }
    }

    function apply(c, save) {
      if (c.theme) root.dataset.theme = c.theme;
      if (c.accent) root.dataset.accent = c.accent;
      if ("bg" in c) setBg(c.bg);
      if ("alpha" in c) applyAlpha(c.alpha);
      sync();
      if (save !== false) persist();
    }
    sync();

    function mine(show) {
      $$("[data-bg-mine]").forEach(function (b) { b.classList.toggle("hidden", !show); });
      $$("[data-bg-remove]").forEach(function (b) { b.classList.toggle("hidden", !show); });
    }
    function removeBg() {
      var fd = new FormData(); fd.append("csrf", ap ? ap.dataset.csrf : "");
      fetch("/account/appearance/background/remove", { method: "POST", body: fd, credentials: "same-origin" }).catch(function () {});
      mine(false);
      root.style.removeProperty("--bg-personal-image");
      if (current().bg === "u") apply({ bg: "" }); else sync();
    }

    document.addEventListener("click", function (e) {
      var el = e.target.closest("[data-set-theme],[data-set-accent],[data-set-bg],[data-preset],[data-reset],[data-bg-remove],[data-open-appearance]");
      if (!el) return;
      if (el.hasAttribute("data-open-appearance")) {
        e.preventDefault();
        var menu = el.closest("details.menu"); if (menu) menu.removeAttribute("open");
        if (ap) { ap.showModal(); sync(); }
        return;
      }
      if (el.dataset.setTheme) apply({ theme: el.dataset.setTheme });
      else if (el.dataset.setAccent) apply({ accent: el.dataset.setAccent });
      else if (el.hasAttribute("data-set-bg")) {
        var nb = el.dataset.setBg, patch = { bg: nb };
        // Choisir une photo alors que les panneaux sont opaques : on rend le fond visible (transparence douce).
        if ((nb.indexOf("w:") === 0 || nb === "u" || nb === "c") && current().alpha === 100) patch.alpha = 85;
        apply(patch);
      }
      else if (el.hasAttribute("data-preset")) apply({ theme: el.dataset.theme, accent: el.dataset.accent, alpha: readAlpha(el.dataset.alpha), bg: el.dataset.bg || "" });
      else if (el.hasAttribute("data-reset")) {
        var def = { theme: "oled", accent: "neutral", alpha: 100, bg: "" };
        try { if (ap && ap.dataset.default) def = JSON.parse(ap.dataset.default); } catch (e) { /* défaut de repli */ }
        apply(def);
      }
      else if (el.hasAttribute("data-bg-remove")) removeBg();
    });

    if (ap) {
      var range = ap.querySelector("[data-set-alpha]");
      if (range) range.addEventListener("input", function () {
        applyAlpha(this.value);
        var lbl = ap.querySelector("[data-alpha-val]"); if (lbl) lbl.textContent = this.value + " %";
        this.style.setProperty("--range-pct", this.value + "%");
        persist();
      });
      var applyLogin = ap.querySelector("[data-apply-login]");
      if (applyLogin) applyLogin.addEventListener("click", function () {
        var c = current(), fd = new FormData();
        fd.append("csrf", ap.dataset.csrf); fd.append("theme", c.theme); fd.append("accent", c.accent);
        fd.append("alpha", c.alpha); fd.append("bg", c.bg);
        fetch(this.dataset.url, { method: "POST", body: fd, credentials: "same-origin" })
          .then(function (r) { if (!r.ok) throw new Error(r.status); return r.json(); })
          .then(function (look) { ap.dataset.login = JSON.stringify(look); syncLogin(); })
          .catch(function () { loginState("failed"); });
      });
      var upload = ap.querySelector("[data-bg-upload]"), msg = ap.querySelector("[data-bg-msg]");
      if (upload) upload.addEventListener("change", function () {
        var file = this.files && this.files[0]; this.value = ""; if (!file) return;
        if (msg) { msg.classList.remove("err"); msg.textContent = t("Envoi…"); }
        var fd = new FormData(); fd.append("csrf", ap.dataset.csrf); fd.append("background", file);
        fetch("/account/appearance/background", { method: "POST", body: fd, credentials: "same-origin" })
          .then(function (r) { return r.json().then(function (j) { return { ok: r.ok, j: j }; }, function () { return { ok: r.ok, j: {} }; }); })
          .then(function (res) {
            if (!res.ok) {
              if (msg) { msg.classList.add("err"); msg.textContent = res.j.error === "trop-grand" ? t("Image trop lourde (8 Mo maximum).") : t("Format d'image non reconnu (PNG, JPEG, GIF ou WebP)."); }
              return;
            }
            root.style.setProperty("--bg-personal-image", "url(" + JSON.stringify(res.j.background_url) + ")");
            mine(true);
            apply({ bg: "u", alpha: current().alpha === 100 ? 85 : current().alpha });
            if (msg) msg.textContent = "";
          })
          .catch(function () { if (msg) { msg.classList.add("err"); msg.textContent = t("Échec de l'envoi."); } });
      });

      // Logo d'un administrateur (pour lui seul) : il est dans l'en-tête et l'icône de l'onglet, la page est donc
      // rechargée, et la fenêtre rouverte.
      var logoMsg = ap.querySelector("[data-logo-msg]");
      var logoSend = function (fd, url) {
        fd.append("csrf", ap.dataset.csrf);
        if (logoMsg) { logoMsg.classList.remove("err"); logoMsg.textContent = t("Envoi…"); }
        fetch(url, { method: "POST", body: fd, credentials: "same-origin" })
          .then(function (r) { return r.json().then(function (j) { return { ok: r.ok, j: j }; }, function () { return { ok: r.ok, j: {} }; }); })
          .then(function (res) {
            if (!res.ok) {
              if (logoMsg) { logoMsg.classList.add("err"); logoMsg.textContent = res.j.error === "trop-grand" ? t("Logo trop lourd (2 Mo maximum).") : t("Format non reconnu (PNG, JPEG, GIF, WebP ou SVG)."); }
              return;
            }
            try { sessionStorage.setItem("loco-reopen-appearance", "1"); } catch (err) { /* navigation privée */ }
            flushSave().then(function () { location.reload(); });
          })
          .catch(function () { if (logoMsg) { logoMsg.classList.add("err"); logoMsg.textContent = t("Échec de l'envoi."); } });
      };
      ap.addEventListener("click", function (e) {
        var choice = e.target.closest("[data-set-logo]"), remove = e.target.closest("[data-logo-remove]");
        if (choice && choice.getAttribute("aria-checked") !== "true") {
          var fd = new FormData(); fd.append("logo", choice.dataset.setLogo); logoSend(fd, "/account/appearance/logo");
        } else if (remove) logoSend(new FormData(), "/account/appearance/logo/remove");
      });
      var logoUpload = ap.querySelector("[data-logo-upload]");
      if (logoUpload) logoUpload.addEventListener("change", function () {
        var file = this.files && this.files[0]; this.value = ""; if (!file) return;
        var fd = new FormData(); fd.append("logo", file); logoSend(fd, "/account/appearance/logo");
      });
      try {
        if (sessionStorage.getItem("loco-reopen-appearance")) { sessionStorage.removeItem("loco-reopen-appearance"); ap.showModal(); sync(); }
      } catch (err) { /* navigation privée */ }
    }
  })();

  /* ------------------------------------------------ avertissements qu'on peut fermer */
  // Reste masqué tant que le jeton ne change pas (ex. tant que le nombre d'échecs n'augmente pas).
  $$("[data-dismissible]").forEach(function (box) {
    var key = "lr-dismiss-" + box.dataset.dismissible, token = box.dataset.token || "1";
    try { if (localStorage.getItem(key) === token) { box.remove(); return; } } catch (err) { /* navigation privée */ }
    var btn = $("[data-dismiss]", box);
    if (btn) btn.addEventListener("click", function () {
      try { localStorage.setItem(key, token); } catch (err) { /* navigation privée */ }
      box.remove();
    });
  });

  /* ------------------------------------------------ test d'un canal d'alerte (page Alertes) */
  $$("[data-test-channel]").forEach(function (btn) {
    btn.addEventListener("click", function () {
      var form = btn.closest("form");
      var out = form.querySelector('[data-test-result="' + btn.dataset.testChannel + '"]');
      var data = new FormData(form);
      data.set("channel", btn.dataset.testChannel);
      btn.disabled = true;
      if (out) { out.textContent = ""; out.className = "test-result"; }
      fetch(btn.dataset.testUrl || "/alerts/test", { method: "POST", body: data }).then(function (r) { return r.json(); })
        .then(function (j) { if (out) { out.textContent = j.message; out.className = "test-result " + (j.ok ? "ok" : "err"); } })
        .catch(function () { if (out) { out.textContent = t("Envoi impossible."); out.className = "test-result err"; } })
        .finally(function () { btn.disabled = false; });
    });
  });

  /* ------------------------------------------------ vérification d'un fournisseur OpenID Connect (Annuaires et SSO) */
  $$("[data-sso-check]").forEach(function (btn) {
    var row = document.getElementById(btn.dataset.ssoCheck);
    if (!row) return;
    var out = row.querySelector("[data-check-out]");
    var run = function () {
      var data = new FormData();
      data.set("csrf", btn.dataset.csrf);
      btn.disabled = true;
      btn.classList.add("loading");
      row.hidden = false;
      out.textContent = t("Vérification en cours…");
      fetch(btn.dataset.url, { method: "POST", body: data })
        .then(function (r) { if (!r.ok) throw new Error(r.status); return r.text(); })
        .then(function (fragment) { out.innerHTML = fragment; })         /* rendu par le serveur, texte échappé */
        .catch(function () { out.textContent = t("Vérification impossible : rechargez la page et réessayez."); })
        .finally(function () { btn.disabled = false; btn.classList.remove("loading"); });
    };
    btn.addEventListener("click", run);
    if (btn.dataset.auto === "1") {
      history.replaceState(null, "", location.pathname);                 /* un rechargement ne relance pas la vérification */
      run();
    }
  });

  /* Envoi syslog : les réglages des postes n'apparaissent que si leurs journaux sont envoyés. */
  (function (devices) {
    if (!devices) return;
    var options = $("[data-syslog-options]");
    var sync = function () { options.hidden = !devices.checked; };
    devices.addEventListener("change", sync);
    sync();
  })($("[data-syslog-devices]"));

  /* ------------------------------------------------ test de la destination hors-site (page Système) */
  $$("[data-test-offsite]").forEach(function (btn) {
    btn.addEventListener("click", function () {
      var form = btn.closest("form");
      var out = form.querySelector("[data-offsite-result]");
      var data = new FormData(form);
      btn.disabled = true;
      if (out) { out.textContent = ""; out.className = "test-result"; }
      fetch("/system/offsite/test", { method: "POST", body: data }).then(function (r) { return r.json(); })
        .then(function (j) { if (out) { out.textContent = j.message; out.className = "test-result " + (j.ok ? "ok" : "err"); } })
        .catch(function () { if (out) { out.textContent = t("Envoi impossible."); out.className = "test-result err"; } })
        .finally(function () { btn.disabled = false; });
    });
  });

  /* ---------------------------------------------------------------- notifications */

  function toast(msg, kind) {
    var box = $(".toasts");
    var el = document.createElement("div");
    el.className = "toast " + (kind || "");
    el.textContent = msg;
    box.appendChild(el);
    var close = function () { el.classList.add("out"); setTimeout(function () { el.remove(); }, 200); };
    var timer = setTimeout(close, kind === "error" ? 8000 : 4000);
    el.addEventListener("click", function () { clearTimeout(timer); close(); });
  }
  window.lrToast = toast;
  $$("[data-flash]").forEach(function (el) { toast(el.dataset.flash, el.dataset.kind); });
  // Messages d'une action envoyée en arrière-plan qui a mené à une autre page : montrés à l'arrivée sur celle-ci.
  var CARRY_KEY = "loco-toasts";
  try {
    (JSON.parse(sessionStorage.getItem(CARRY_KEY) || "[]") || []).forEach(function (m) { toast(m[1], m[0]); });
    sessionStorage.removeItem(CARRY_KEY);
  } catch (e) { /* mémoire indisponible */ }
  function carryToasts(messages) {
    if (!messages || !messages.length) return;
    try { sessionStorage.setItem(CARRY_KEY, JSON.stringify(messages)); } catch (e) { /* idem : messages perdus */ }
  }

  /* ---------------------------------------------------------------- copie */

  function copyText(text) {
    if (navigator.clipboard && window.isSecureContext) return navigator.clipboard.writeText(text);
    var ta = document.createElement("textarea");
    ta.value = text; ta.style.position = "fixed"; ta.style.opacity = "0";
    document.body.appendChild(ta); ta.select();
    try { document.execCommand("copy"); } finally { document.body.removeChild(ta); }
    return Promise.resolve();
  }
  document.addEventListener("click", function (e) {
    var btn = e.target.closest(".copy");
    if (!btn) return;
    copyText($("code", btn.parentElement).textContent.trim()).then(function () {
      btn.classList.add("done"); btn.textContent = t("Copié");
      setTimeout(function () { btn.classList.remove("done"); btn.textContent = t("Copier"); }, 1500);
    });
  });

  /* ---------------------------------------------------------------- onglets */

  document.addEventListener("click", function (e) {
    var b = e.target.closest(".tabs [data-tab]");
    if (!b) return;
    var tabs = b.closest(".tabs");
    $$("[data-tab]", tabs).forEach(function (x) { x.setAttribute("aria-selected", x === b); });
    var scope = tabs.parentElement;
    $$("[data-panel]", scope).forEach(function (p) {
      var up = p.parentElement.closest("[data-panel]");
      if (up && scope.contains(up)) return;     // panneau d'un groupe d'onglets imbriqué : il garde son état
      p.classList.toggle("on", p.dataset.panel === b.dataset.tab);
    });
    if (b.dataset.cmd && tabs.dataset.target) $(tabs.dataset.target).textContent = b.dataset.cmd;
    // Onglet mémorisé dans l'adresse : conservé lors du rechargement automatique de la page.
    if (tabs.hasAttribute("data-hash")) history.replaceState(null, "", "#" + b.dataset.tab);
  });
  // Onglet désigné par l'adresse (#onglet) : au chargement et quand l'adresse change sur la même page.
  function tabFromHash() {
    $$(".tabs[data-hash]").forEach(function (tabs) {
      var wanted = location.hash.slice(1), b = wanted && $('[data-tab="' + wanted.replace(/[^a-z0-9-]/gi, "") + '"]', tabs);
      if (b && b.getAttribute("aria-selected") !== "true") b.click();
    });
  }
  tabFromHash();
  window.addEventListener("hashchange", tabFromHash);

  /* ---------------------------------------------------------------- filtres appliqués au choix */

  // Formulaire de filtres (GET) : l'adresse ne garde que les champs remplis (« ?compte=marie » et non « &q= »).
  function go(form) {
    var params = new URLSearchParams();
    new FormData(form).forEach(function (v, k) { if (v !== "") params.append(k, v); });
    var query = params.toString();
    location.href = (form.getAttribute("action") || location.pathname) + (query ? "?" + query : "");
  }

  document.addEventListener("change", function (e) {
    if (!e.target.matches("select[data-autosubmit], input[type=checkbox][data-autosubmit], input[type=radio][data-autosubmit], input[type=file][data-autosubmit]")) return;
    if (e.target.type === "file" && !e.target.files.length) return;    // sélection annulée
    var form = e.target.form;
    // Formulaire GET d'une page à onglets : rester sur l'onglet ouvert (#windows, #debian…).
    if (form.hasAttribute("data-keep-hash")) form.action = form.action.split("#")[0] + location.hash;
    if (form.dataset.confirm) {
      // Confirmation d'abord : l'interrupteur reprend son état, la page affichera le nouveau après validation.
      if (e.target.type === "checkbox") e.target.checked = !e.target.checked;
      form.requestSubmit();
    } else if (form.hasAttribute("data-clean")) go(form);
    else if (form.hasAttribute("data-ajax")) form.requestSubmit();    // submit() ne déclencherait pas l'envoi en fond
    else form.submit();
  });

  /* ---------------------------------------------------------------- menus « Plus » */

  document.addEventListener("click", function (e) {
    $$("details.menu[open]").forEach(function (m) {
      if (!m.contains(e.target)) m.open = false;
      // Après le traitement du clic (envoi du formulaire, confirmation) : le menu se referme.
      else if (e.target.closest(".menu-item")) setTimeout(function () { m.open = false; }, 0);
    });
  });
  document.addEventListener("keydown", function (e) {
    if (e.key === "Escape") $$("details.menu[open]").forEach(function (m) { m.open = false; $("summary", m).focus(); });
  });

  // Menu « ⋮ » d'une ligne (tableaux, gestionnaire de fichiers) : ouvert dans la couche supérieure du navigateur, il
  // n'est plus rogné par le tableau qui défile ni poussé hors de l'écran ; il se place sous son bouton, au-dessus faute
  // de place dessous, et toujours dans la largeur de l'écran. Il suit la page qui défile et se ferme s'il en sort.
  // Navigateur sans « popover » : le menu garde sa place habituelle, sous le bouton.
  var POPOVER = typeof HTMLElement.prototype.showPopover === "function";
  function placeRowMenu(menu) {
    var list = $(":scope > .menu-list", menu), button = $(":scope > summary", menu);
    if (!list || !button || !list.matches(":popover-open")) return;
    var r = button.getBoundingClientRect(), vw = document.documentElement.clientWidth, vh = window.innerHeight;
    if (r.bottom < 0 || r.top > vh) { menu.open = false; return; }
    var w = list.offsetWidth, h = list.offsetHeight, edge = 8, gap = 6;
    var top = r.bottom + gap;
    if (top + h > vh - edge && r.top - gap - h >= edge) top = r.top - gap - h;
    list.style.left = Math.max(edge, Math.min(r.right - w, vw - w - edge)) + "px";
    list.style.top = Math.max(edge, Math.min(top, vh - h - edge)) + "px";
  }
  document.addEventListener("toggle", function (e) {
    var menu = e.target;
    if (!POPOVER || !menu.matches || !menu.matches("details.row-menu")) return;
    var list = $(":scope > .menu-list", menu);
    if (!list) return;
    if (menu.open) {
      list.setAttribute("popover", "manual");
      try { list.showPopover(); } catch (err) { return; }
      placeRowMenu(menu);
    } else if (list.matches(":popover-open")) {
      list.hidePopover();
    }
  }, true);
  var placing = 0;
  function placeOpenMenus() {
    if (placing) return;
    placing = requestAnimationFrame(function () { placing = 0; $$("details.row-menu[open]").forEach(placeRowMenu); });
  }
  window.addEventListener("scroll", placeOpenMenus, true);
  window.addEventListener("resize", placeOpenMenus);

  /* ---------------------------------------------------------------- brancher un poste Linux */

  // Commande composée à partir des choix (système, ce que loco fournit, EPEL, autorité à importer).
  $$("[data-setup]").forEach(function (box) {
    if (!$("#cmd-setup")) return;      // composeur de la page Paquets uniquement (évite toute collision d'attribut)
    var FLAGS = { apt: { repos: "--no-proxy", cache: "--cache-only" }, rpm: { repos: "--no-cache", cache: "--no-local" } };
    var update = function () {
      var os = ($('input[name="setup_os"]:checked', box) || {}).value || "apt";
      var mode = ($('input[name="setup_mode"]:checked', box) || {}).value || "full";
      var epel = $('input[name="setup_epel"]', box), trust = $('input[name="setup_trust"]', box);
      var epelRow = $("[data-setup-epel]", box);
      if (epelRow) epelRow.hidden = os !== "rpm" || mode === "remove";
      var args = [];
      if (trust && trust.checked && mode !== "remove") args.push("--trust-ca");
      if (mode === "remove") args.push("--remove");
      else if (FLAGS[os][mode]) args.push(FLAGS[os][mode]);
      if (os === "rpm" && epel && epel.checked && mode !== "remove") args.push("--epel");
      var base = trust && trust.checked && mode !== "remove" && box.dataset.http ? box.dataset.http : box.dataset.https;
      $("#cmd-setup").textContent = "curl -fsSL " + base + (os === "rpm" ? "/rpm/setup.sh" : "/linux/setup.sh") +
        " | sudo sh" + (args.length ? " -s -- " + args.join(" ") : "");
      $$("[data-setup-hint]", box).forEach(function (h) { h.hidden = h.dataset.setupHint !== os; });
    };
    box.addEventListener("change", update);
    update();
  });

  /* ---------------------------------------------------------------- lignes cliquables */

  // Listes (parc, scripts, déploiements, groupes) : toute la ligne ouvre l'élément, sauf les commandes qu'elle contient.
  // Le clic est écouté sur le document : les lignes remplacées par l'actualisation en place restent cliquables.
  function rowLinks(root) {
    $$("table[data-row-links] tbody tr", root).forEach(function (row) {
      if ($("a.host, a.strong-link", row)) row.classList.add("row-link");
    });
  }
  rowLinks(document);
  document.addEventListener("click", function (e) {
    var row = e.target.closest && e.target.closest("tr.row-link");
    if (!row) return;
    var link = $("a.host, a.strong-link", row);
    if (!link || e.defaultPrevented || e.target.closest("a, button, input, select, textarea, label, summary, details, form")) return;
    if (window.getSelection && String(window.getSelection())) return;      // sélection de texte : ne pas naviguer
    if (e.ctrlKey || e.metaKey || e.button === 1) window.open(link.href, "_blank"); else link.click();
  });
  // Après une actualisation en place : ce qui doit être refait sur les zones remplacées (sélection, lignes…).
  var afterRefresh = [rowLinks];

  /* ------------------------------------------- actualisation automatique : jamais sous les doigts */

  // Ce qui suspend l'actualisation automatique de la page, par raison (sélection en cours, direct de la supervision…) :
  // lever l'une ne lève pas les autres.
  var holds = {};
  function hold(reason, on) {
    if (on) holds[reason] = true; else delete holds[reason];
    if (Object.keys(holds).length) document.body.dataset.noReload = "1"; else delete document.body.dataset.noReload;
  }
  window.locoHold = hold;                          // pour les autres scripts de la page (gestionnaire de fichiers)
  // Un volet <details> ouvert ou fermé par la personne (pas par la page) garde son état : repéré au clic sur son résumé.
  document.addEventListener("click", function (e) {
    var s = e.target.closest && e.target.closest("summary");
    if (s && s.parentElement && s.parentElement.tagName === "DETAILS") s.parentElement.dataset.userToggled = "1";
  }, true);
  var detailsKey = function (d) { return d.id || d.dataset.key || d.dataset.pkg || ""; };
  // La personne est en train de faire quelque chose dans root : fenêtre ou menu ouverts, saisie, texte sélectionné, cases
  // cochées ou champs modifiés (et pas encore envoyés), volet ouvert qu'on ne saurait pas rouvrir après coup.
  function userBusy(root) {
    root = root || document;
    // Menu de navigation ouvert : il ne compte que pour un rechargement complet (une zone actualisée ne le referme pas).
    if ($("dialog[open]") || (root === document && $(".nav-group[open]"))) return true;
    if ($("details.menu[open], details.row-menu[open]", root) || (root.matches && root.matches("details.menu[open]"))) return true;
    // Saisie en cours : champ de texte, liste ou zone éditable qui a le focus (une case cochée ou un bouton, non).
    var active = document.activeElement;
    var typing = active && (/^(TEXTAREA|SELECT)$/.test(active.tagName) || active.isContentEditable ||
      (active.tagName === "INPUT" && !/^(checkbox|radio|button|submit|reset|image|file|range|color|hidden)$/.test(active.type)));
    if (typing && root.contains(active)) return true;
    var sel = window.getSelection && window.getSelection();
    if (sel && String(sel).trim() && sel.anchorNode && root.contains(sel.anchorNode)) return true;
    if ($$("details[open][data-user-toggled]", root).some(function (d) { return !detailsKey(d); })) return true;
    return $$("input, textarea, select", root).some(function (f) {
      if (f.type === "hidden" || f.disabled || !f.offsetParent || f.closest("dialog:not([open])")) return false;
      if (f.matches("[data-select], [data-select-all]")) return false;     // postes cochés de Mon parc : la page les garde
      if (f.type === "checkbox" || f.type === "radio") return f.checked !== f.defaultChecked;
      if (f.tagName === "SELECT") return $$("option", f).some(function (o) { return o.selected !== o.defaultSelected; });
      return f.type !== "file" && f.value !== f.defaultValue;
    });
  }
  // Volets ouverts ou fermés par la personne, retrouvés après un rechargement de la même page.
  var OPEN_KEY = "loco-open:" + location.pathname;
  function rememberOpen() {
    var state = {};
    $$("details[data-user-toggled]").forEach(function (d) { var k = detailsKey(d); if (k) state[k] = d.open; });
    try { sessionStorage.setItem(OPEN_KEY, JSON.stringify(state)); } catch (e) { /* mémoire indisponible */ }
  }
  function restoreOpen(root, state) {
    if (!state) {
      try { state = JSON.parse(sessionStorage.getItem(OPEN_KEY) || "null"); sessionStorage.removeItem(OPEN_KEY); } catch (e) { state = null; }
    }
    if (!state) return;
    $$("details", root).forEach(function (d) {
      var k = detailsKey(d);
      if (k && Object.prototype.hasOwnProperty.call(state, k)) { d.open = state[k]; d.dataset.userToggled = "1"; }
    });
  }
  restoreOpen(document);
  // Rechargement automatique, seulement si personne n'est en train d'agir sur la page. Faux s'il est remis à plus tard :
  // l'appelant réessaie à son relevé suivant. Ce qui retient la page (hold : direct de la supervision, sélection,
  // gestionnaire de fichiers…) ne retient que ce rechargement complet : l'actualisation en place de ses zones continue.
  function guardedReload() {
    if (document.body.dataset.noReload || userBusy(document)) return false;
    hardReload();
    return true;
  }
  // Rechargement voulu (la personne vient d'agir) : volets ouverts retrouvés, défilement rendu par le navigateur.
  function hardReload() {
    rememberOpen();
    window.location.reload();
  }
  // Demande d'actualisation (une action vient de finir…) : en place quand la page le sait (voir plus bas), sinon rechargement.
  var requestRefresh = guardedReload;
  // Actualisation en place, sans attendre, après une action de la personne (null : la page ne sait que se recharger).
  var refreshInPlace = null;

  /* ------------------------------------------------ sélection de postes + mise à jour groupée (Mon parc) */
  var selBar = $("[data-select-bar]");
  if (selBar) {
    var selTable = $("#fleet-table"), selAll = $("[data-select-all]");
    var selBoxes = function () { return $$("[data-select]", selTable); };
    var selChecked = function () { return selBoxes().filter(function (b) { return b.checked; }); };
    // La sélection suit le changement de page et de filtre : elle est gardée pour l'onglet, jusqu'à l'envoi ou « Désélectionner ».
    var SEL_KEY = "loco-fleet-selection", selKept = [];
    try { selKept = JSON.parse(sessionStorage.getItem(SEL_KEY)) || []; } catch (e) { /* mémoire indisponible : sélection de la page seule */ }
    selBoxes().forEach(function (b) { b.checked = selKept.indexOf(b.dataset.id) >= 0; });
    var selSync = function () {
      var boxes = selBoxes(), here = boxes.map(function (b) { return b.dataset.id; }), shown = selChecked().length;
      selKept = selKept.filter(function (id) { return here.indexOf(id) < 0; }).concat(selChecked().map(function (b) { return b.dataset.id; }));
      try { sessionStorage.setItem(SEL_KEY, JSON.stringify(selKept)); } catch (e) { /* idem */ }
      var n = selKept.length, away = n - shown;
      selBar.hidden = n === 0;
      hold("selection", n > 0);                    // pas de rechargement complet pendant une sélection (en place : cases gardées)
      var c = $("[data-select-count]"); if (c) c.textContent = n;
      var noun = $("[data-select-noun]"); if (noun) noun.textContent = n === 1 ? noun.dataset.one : noun.dataset.many;
      var far = $("[data-select-elsewhere]"); if (far) far.textContent = away ? t("dont %(n)s hors de cette page", { n: away }) : "";
      if (selAll) { selAll.checked = shown > 0 && shown === boxes.length; selAll.indeterminate = shown > 0 && shown < boxes.length; }
    };
    selTable.addEventListener("change", function (e) { if (e.target.matches("[data-select]")) selSync(); });
    if (selAll) selAll.addEventListener("change", function () { selBoxes().forEach(function (b) { b.checked = selAll.checked; }); selSync(); });
    afterRefresh.push(function () { selBoxes().forEach(function (b) { b.checked = selKept.indexOf(b.dataset.id) >= 0; }); selSync(); });
    var selClear = $("[data-select-clear]");
    if (selClear) selClear.addEventListener("click", function () { selKept = []; selBoxes().forEach(function (b) { b.checked = false; }); selSync(); });
    $$("[data-select-submit]", selBar).forEach(function (selSubmit) { selSubmit.addEventListener("click", function () {
      var ids = selKept.slice();
      if (!ids.length) return;
      var menu = selSubmit.closest("details"); if (menu) menu.open = false;     // action du menu « Plus » : le menu se referme
      // Sans texte de confirmation (rechercher les mises à jour), l'action part tout de suite.
      (selSubmit.dataset.confirm ? confirmDialog(selSubmit.dataset.confirm, selSubmit.dataset.confirmText, selSubmit.dataset.confirmOk)
                                 : Promise.resolve(true)).then(function (ok) {
        if (!ok) return;
        var data = new FormData();
        data.set("csrf", selSubmit.dataset.csrf);
        ids.forEach(function (id) { data.append("ids", id); });
        if (selSubmit.hasAttribute("data-reboot")) data.set("reboot", "1");      // « Mettre à jour puis redémarrer si nécessaire »
        if (selSubmit.dataset.scope) data.set("scope", selSubmit.dataset.scope);      // « Mettre à jour système », « Mettre à jour logiciels »
        selSubmit.disabled = true; selSubmit.classList.add("loading");
        // En arrière-plan : la liste se met à jour en place (défilement gardé), les messages s'affichent en notifications.
        fetch(selSubmit.dataset.action, { method: "POST", body: data, credentials: "same-origin", headers: { "X-Loco-Toasts": "1" } })
          .then(function (r) { if (!r.ok) throw new Error(r.status); return r.json(); })
          .then(function (d) {
            selKept = [];
            selBoxes().forEach(function (b) { b.checked = false; });
            selSync();
            selSubmit.disabled = false; selSubmit.classList.remove("loading");
            if (!refreshInPlace) { carryToasts(d && d.messages); window.location.reload(); return; }
            ((d && d.messages) || []).forEach(function (m) { toast(m[1], m[0]); });
            refreshInPlace();
          })
          .catch(function () { selSubmit.disabled = false; selSubmit.classList.remove("loading"); toast(t("Action impossible."), "error"); });
      });
    }); });
    selSync();
  }

  /* Photo de profil : l'image est envoyée dès qu'elle est choisie (pas de bouton séparé). */
  $$("[data-avatar-input]").forEach(function (input) {
    input.addEventListener("change", function () { if (input.files && input.files.length && input.form) input.form.submit(); });
  });

  /* Encadrés d'information orange : « ne plus afficher », gardé par compte. La clé est l'empreinte du texte (stable tant
     que le message ne change pas) ; aucun gabarit à modifier. Les boîtes déjà masquées par ce compte sont retirées. */
  var notesHolder = $("#notes-dismissed");
  if (notesHolder) {
    var notesDismissed, notesCsrf = notesHolder.dataset.csrf || "";
    try { notesDismissed = JSON.parse(notesHolder.textContent) || []; } catch (e) { notesDismissed = []; }
    var noteKey = function (el) {
      var s = (el.textContent || "").replace(/\s+/g, " ").trim().slice(0, 400), h = 5381, i;
      for (i = 0; i < s.length; i++) { h = (((h << 5) + h) + s.charCodeAt(i)) >>> 0; }
      return "n" + h.toString(36);
    };
    var enhanceNotes = function () {
      $$(".note.warn").forEach(function (el) {
        if (el.dataset.noteDone || el.hasAttribute("data-no-dismiss")) return;
        el.dataset.noteDone = "1";
        var key = noteKey(el);
        if (notesDismissed.indexOf(key) >= 0) { el.remove(); return; }
        var btn = document.createElement("button");
        btn.type = "button"; btn.className = "note-dismiss"; btn.title = t("Ne plus afficher"); btn.setAttribute("aria-label", t("Ne plus afficher"));
        btn.innerHTML = '<svg viewBox="0 0 24 24" width="14" height="14" fill="none" stroke="currentColor" stroke-width="2" aria-hidden="true"><path d="M6 6l12 12M18 6 6 18"/></svg>';
        btn.addEventListener("click", function () {
          el.remove();
          if (notesDismissed.indexOf(key) < 0) notesDismissed.push(key);
          var fd = new FormData(); fd.set("csrf", notesCsrf); fd.set("key", key);
          fetch("/account/dismiss", { method: "POST", body: fd }).catch(function () { /* au pire, réapparaît au rechargement */ });
        });
        el.classList.add("note-dismissable");
        el.appendChild(btn);
      });
    };
    enhanceNotes();
    afterRefresh.push(enhanceNotes);
  }

  /* Recherche de postes côté serveur (la liste est paginée) : envoi à la pause de frappe, le curseur reste dans le champ. */
  $$("[data-search-form]").forEach(function (form) {
    var input = $("input[type=search]", form), wait = null;
    var send = function () {
      clearTimeout(wait);
      try { sessionStorage.setItem("loco-fleet-typing", "1"); } catch (e) { /* le champ perd seulement le focus */ }
      form.submit();
    };
    input.addEventListener("input", function () { clearTimeout(wait); wait = setTimeout(send, 350); });
    form.addEventListener("submit", function () { clearTimeout(wait); });
    try {
      if (sessionStorage.getItem("loco-fleet-typing")) {
        sessionStorage.removeItem("loco-fleet-typing");
        input.focus();
        input.setSelectionRange(input.value.length, input.value.length);
      }
    } catch (e) { /* idem */ }
  });

  /* ---------------------------------------------------------------- aller à une page (Ctrl+K) */

  var cmdk = $("#cmdk");
  if (cmdk) {
    var cmdkInput = $("input", cmdk);
    var cmdkList = $(".cmdk-list", cmdk);
    var cmdkPages = null, cmdkHits = [], cmdkCurrent = 0;
    var cmdkFold = function (text) { return text.normalize("NFD").replace(/[\u0300-\u036f]/g, "").toLowerCase(); };
    var cmdkCollect = function () {
      var seen = {};
      cmdkPages = [];
      var add = function (a, group) {
        var href = a.getAttribute("href");
        if (!href || href.charAt(0) === "#" || seen[href]) return;
        seen[href] = true;
        var title = ($("strong", a) || a).textContent.replace(/\s+/g, " ").trim();
        var sub = $("small", a);
        cmdkPages.push({ href: href, title: title, sub: sub ? sub.textContent.trim() : group, key: cmdkFold(title + " " + group + " " + (sub ? sub.textContent : "")) });
      };
      $$(".nav > a").forEach(function (a) { add(a, "Navigation"); });
      $$(".nav-group").forEach(function (g) {
        var label = $(".nav-long", g) || $("summary span", g);
        $$(".nav-panel a", g).forEach(function (a) { add(a, label ? label.textContent : ""); });
      });
      var extra = $("#cmdk-links");
      if (extra) $$("a", extra.content).forEach(function (a) { add(a, a.dataset.group || ""); });
      $$(".userbox a").forEach(function (a) { add(a, "Mon compte"); });
    };
    var cmdkDevicesDone = false;
    var cmdkLoadDevices = function () {               // postes du parc, ajoutés à la palette une seule fois
      if (cmdkDevicesDone) return;
      cmdkDevicesDone = true;
      var url = cmdk.dataset.devices;
      if (!url || !cmdkPages) return;
      fetch(url, { headers: { "X-Requested-With": "fetch" } }).then(function (r) {
        return r.ok ? r.json() : null;
      }).then(function (data) {
        if (!data || !data.devices) return;
        var group = t("Mon parc");
        data.devices.forEach(function (d) {
          if (!d.href) return;
          cmdkPages.push({ href: d.href, title: d.title, sub: d.sub || group,
                           key: cmdkFold(d.title + " " + (d.sub || "") + " " + group) });
        });
        if (cmdk.open) cmdkRender();
      }).catch(function () {});
    };
    var cmdkRender = function () {
      var words = cmdkFold(cmdkInput.value).split(/\s+/).filter(Boolean);
      cmdkHits = cmdkPages.filter(function (p) { return words.every(function (w) { return p.key.indexOf(w) >= 0; }); });
      cmdkCurrent = Math.min(cmdkCurrent, Math.max(cmdkHits.length - 1, 0));
      cmdkList.textContent = "";
      cmdkHits.forEach(function (p, i) {
        var a = document.createElement("a");
        a.className = "cmdk-item" + (i === cmdkCurrent ? " on" : "");
        a.href = p.href;
        a.setAttribute("role", "option");
        a.setAttribute("aria-selected", String(i === cmdkCurrent));
        var strong = document.createElement("strong"); strong.textContent = p.title;
        var s = document.createElement("span"); s.textContent = p.sub;
        a.appendChild(strong); a.appendChild(s);
        a.addEventListener("mousemove", function () { if (cmdkCurrent !== i) { cmdkCurrent = i; cmdkRender(); } });
        cmdkList.appendChild(a);
      });
      if (!cmdkHits.length) {
        var none = document.createElement("div");
        none.className = "cmdk-empty";
        none.textContent = t("Aucune page ne correspond.");
        cmdkList.appendChild(none);
      }
      var on = $(".cmdk-item.on", cmdkList);
      if (on) on.scrollIntoView({ block: "nearest" });
    };
    var cmdkOpen = function () {
      if (cmdk.open) return;
      if (!cmdkPages) cmdkCollect();
      cmdkLoadDevices();
      cmdkInput.value = "";
      cmdkCurrent = 0;
      cmdkRender();
      cmdk.showModal();
      cmdkInput.focus();
    };
    $$("[data-cmdk]").forEach(function (b) { b.addEventListener("click", cmdkOpen); });
    cmdkInput.addEventListener("input", function () { cmdkCurrent = 0; cmdkRender(); });
    cmdkInput.addEventListener("keydown", function (e) {
      if (e.key === "ArrowDown" || e.key === "ArrowUp") {
        e.preventDefault();
        if (cmdkHits.length) { cmdkCurrent = (cmdkCurrent + (e.key === "ArrowDown" ? 1 : cmdkHits.length - 1)) % cmdkHits.length; cmdkRender(); }
      } else if (e.key === "Enter") {
        e.preventDefault();
        if (cmdkHits[cmdkCurrent]) window.location.href = cmdkHits[cmdkCurrent].href;
      }
    });
    cmdk.addEventListener("click", function (e) { if (e.target === cmdk) cmdk.close(); });   // clic hors de la fenêtre
    document.addEventListener("keydown", function (e) {
      if ((e.ctrlKey || e.metaKey) && !e.altKey && e.key.toLowerCase() === "k") {
        e.preventDefault();
        if (cmdk.open) cmdk.close(); else cmdkOpen();
        return;
      }
      // « / » : champ de recherche de la page, sauf pendant une saisie.
      var typing = e.target.closest && e.target.closest("input, textarea, select, [contenteditable], .remote-display");
      if (e.key === "/" && !typing && !e.ctrlKey && !e.metaKey && !e.altKey && !$("dialog[open]")) {
        var search = $$("main input[type=search]").filter(function (i) { return i.offsetParent !== null; })[0];
        if (search) { e.preventDefault(); search.focus(); search.select(); }
      }
    });
  }

  /* ---------------------------------------------------------------- confirmation */

  function confirmDialog(title, text, okLabel, risky) {
    return new Promise(function (resolve) {
      var dlg = $("#confirm");
      $("h2", dlg).textContent = title;
      $(".dlg-b p", dlg).textContent = text || "";
      $("[data-ok]", dlg).textContent = okLabel || t("Confirmer");
      // Rouge réservé aux actions destructrices ou perturbantes ; les autres confirmations restent un bouton principal.
      var danger = risky === true || /^(Supprimer|Retirer|Vider|Oublier|Abandonner|Annuler|Redémarrer|Réinitialiser|Révoquer|Fermer|Delete|Remove|Empty|Forget|Abandon|Cancel|Restart|Reboot|Reset|Revoke|Close|Vaciar|Eliminar|Quitar|Retirar|Revocar|Cerrar)/.test(okLabel || "");
      $("[data-ok]", dlg).classList.toggle("danger", danger);
      $("[data-ok]", dlg).classList.toggle("primary", !danger);
      var answered = false;
      var done = function (v) { if (answered) return; answered = true; dlg.close(); resolve(v); };
      $("[data-ok]", dlg).onclick = function () { done(true); };
      $("[data-cancel]", dlg).onclick = function () { done(false); };
      dlg.onclose = function () { done(false); };
      dlg.showModal();
    });
  }
  window.lrConfirm = confirmDialog;

  /* ---------------------------------------------------------------- formulaires */

  // L'adresse visée est-elle la page affichée (au # près) ?
  function samePage(target) {
    var u;
    try { u = new URL(target, location.href); } catch (e) { return false; }
    return u.origin === location.origin && u.pathname === location.pathname && u.search === location.search;
  }
  // Action réussie. Retour sur cette même page : elle se met à jour sans se recharger (défilement, onglet et volets
  // gardés) et ses messages s'affichent en notifications — en place si l'action venait d'une partie actualisable de la
  // page (zone [data-refresh]), sinon par un rechargement qui garde la position (l'action a pu changer ce qu'aucune zone
  // ne couvre : réglages, listes fixes). Une autre page : on y va, ses messages s'affichent en arrivant.
  function landed(target, messages, inZone) {
    if (samePage(target)) {
      var hash = new URL(target, location.href).hash;
      if (hash && hash !== location.hash) history.replaceState(null, "", hash);
      if (refreshInPlace && inZone) {
        tabFromHash();
        refreshInPlace();
        (messages || []).forEach(function (m) { toast(m[1], m[0]); });
        return;
      }
      carryToasts(messages);
      hardReload();
      return;
    }
    carryToasts(messages);
    window.location.href = target;
  }
  // Messages d'une page HTML reçue au bout d'une redirection (route qui ne répond pas en JSON) : base.html les y a écrits.
  function flashesIn(html) {
    var out = [], re = /<span hidden data-flash="([^"]*)" data-kind="([^"]*)"><\/span>/g, m, box = document.createElement("textarea");
    while ((m = re.exec(html))) { box.innerHTML = m[1]; out.push([m[2], box.value]); }
    return out;
  }

  function send(form, btn) {
    // Un envoi à la fois par formulaire : un second clic (ou Entrée) pendant l'envoi ne relance rien.
    if (form.dataset.sending) return;
    form.dataset.sending = "1";
    var prog = $(".progress", form);
    var hasFile = $$('input[type="file"]', form).some(function (i) { return i.files && i.files.length; });
    if (btn) btn.classList.add("loading");
    var xhr = new XMLHttpRequest();
    // A field named "action" shadows the form's action property. Le bouton envoyé peut viser une autre adresse
    // (formaction) et porter sa propre valeur (name/value), comme lors d'un envoi classique.
    var action = new URL((btn && btn.getAttribute("formaction")) || form.getAttribute("action") || window.location.href, location.href).href;
    xhr.open("POST", action);
    xhr.setRequestHeader("X-Requested-With", "fetch");
    xhr.setRequestHeader("X-Loco-Toasts", "1");      // messages de l'action rendus dans la réponse (voir carry_messages)
    xhr.responseType = "text";
    if (prog && hasFile) {
      prog.classList.add("on");
      xhr.upload.onprogress = function (ev) {
        if (!ev.lengthComputable) return;
        var p = Math.round(100 * ev.loaded / ev.total);
        $(".meter > i", prog).style.width = p + "%";
        $("[data-pct]", prog).textContent = p + " %";
        $("[data-size]", prog).textContent = bytes(ev.loaded) + " / " + bytes(ev.total);
      };
    }
    var settle = function () { delete form.dataset.sending; delete form.dataset.confirmed; if (btn) btn.classList.remove("loading"); };
    var fail = function (msg) { settle(); toast(msg, "error"); };
    xhr.onload = function () {
      var text = xhr.responseText || "", r = null;
      try { r = JSON.parse(text); } catch (e) { r = null; }
      // Où l'action ramène : {redirect} (formulaires de loco), sinon la page atteinte en suivant une redirection.
      var followed = xhr.responseURL && xhr.responseURL.split("#")[0] !== action.split("#")[0] ? xhr.responseURL : "";
      var target = xhr.status < 400 && ((r && r.redirect) || followed);
      if (!target) {
        fail(xhr.status === 400 ? t("Session expirée : rechargez la page.") : t("Erreur %(status)s.", { status: xhr.status }));
        return;
      }
      var messages = r ? r.messages || [] : flashesIn(text), inZone = !!form.closest("[data-refresh]");
      settle();
      if (samePage(target)) {
        // Les champs d'une zone reviennent à l'état du serveur (comme après un rechargement) ; un mot de passe ne reste pas.
        if (inZone || $('input[type="password"]', form)) form.reset();
        // Fenêtre d'où part l'envoi (autour du formulaire, ou dans le formulaire autour du bouton) : refermée.
        var dlg = (btn && btn.closest("dialog")) || form.closest("dialog");
        if (dlg && dlg.open) dlg.close();
      }
      landed(target, messages, inZone);
    };
    xhr.onerror = function () { fail(t("Le serveur ne répond pas.")); };
    var data;
    try { data = btn && btn.form === form ? new FormData(form, btn) : new FormData(form); }
    catch (e) { data = new FormData(form); if (btn && btn.name) data.append(btn.name, btn.value); }   // navigateur sans submitter
    xhr.send(data);
  }

  document.addEventListener("submit", function (e) {
    var form = e.target;
    var btn = e.submitter || $("button:not([type=button])", form);
    // Confirmation demandée par le formulaire, ou par le bouton qui l'envoie (action d'un menu de ligne).
    var asker = btn && btn.dataset && btn.dataset.confirm ? btn : form.dataset.confirm ? form : null;
    if (asker && !form.dataset.confirmed) {
      e.preventDefault();
      confirmDialog(asker.dataset.confirm, asker.dataset.confirmText, asker.dataset.confirmOk).then(function (ok) {
        if (!ok) return;
        form.dataset.confirmed = "1";
        if (form.hasAttribute("data-ajax")) send(form, btn);
        else if (btn && btn.form === form && form.requestSubmit) form.requestSubmit(btn);   // même bouton : formaction, valeur
        else form.submit();
      });
      return;
    }
    if (!form.hasAttribute("data-ajax")) delete form.dataset.confirmed;     // confirmation valable pour cet envoi seulement
    if (form.hasAttribute("data-ajax")) { e.preventDefault(); send(form, btn); }
    else if (form.hasAttribute("data-clean")) { e.preventDefault(); go(form); }
    else if (btn) btn.classList.add("loading");
    // Formulaire qui renvoie un fichier (installateur) : la page reste ; on ferme la fenêtre et on la recharge.
    if (form.hasAttribute("data-download")) {
      setTimeout(function () {
        if (btn) btn.classList.remove("loading");
        var dlg = form.closest("dialog");
        if (dlg && dlg.open) dlg.close();
        location.reload();
      }, 2000);
    }
  });

  /* ---------------------------------------------------------------- dépôt de fichiers */

  $$(".drop").forEach(function (drop) {
    var input = $('input[type="file"]', drop);
    var list = $(".files", drop);
    // Le champ natif (libellés dans la langue du navigateur) laisse place à une consigne et un bouton.
    var ui = document.createElement("div");
    var hint = document.createElement("span");
    var pick = document.createElement("button");
    ui.className = "drop-ui";
    hint.textContent = input.multiple ? t("Déposez les fichiers ici ou") : t("Déposez le fichier ici ou");
    pick.type = "button";
    pick.className = "btn sm";
    pick.textContent = t("Parcourir…");
    pick.addEventListener("click", function () { input.click(); });
    ui.appendChild(hint);
    ui.appendChild(pick);
    drop.insertBefore(ui, input);
    drop.classList.add("enhanced");
    var show = function () {
      list.textContent = Array.prototype.map.call(input.files, function (f) { return f.name + "  " + bytes(f.size); }).join("\n");
    };
    drop.addEventListener("dragover", function (e) { e.preventDefault(); drop.classList.add("over"); });
    drop.addEventListener("dragleave", function () { drop.classList.remove("over"); });
    drop.addEventListener("drop", function (e) {
      e.preventDefault(); drop.classList.remove("over");
      if (e.dataTransfer.files.length) { input.files = e.dataTransfer.files; show(); }
    });
    input.addEventListener("change", show);
  });

  /* ---------------------------------------------------------------- fenêtres */
  // Fenêtre à rouvrir au chargement (saisie refusée par le serveur : on la retrouve telle quelle).
  $$("dialog[data-open-on-load]").forEach(function (d) { d.showModal(); });

  document.addEventListener("click", function (e) {
    var open = e.target.closest("[data-open]");
    if (open) {
      var dlg = $(open.dataset.open);
      if (open.dataset.app) fillEdit(dlg, JSON.parse(open.dataset.app));
      if (open.dataset.fill) fillForm(dlg, JSON.parse(open.dataset.fill));
      var menu = open.closest("details.menu, details.row-menu");
      if (menu) menu.open = false;                 // fenêtre ouverte depuis un menu : le menu se referme
      dlg.showModal();
      var first = $("input[type=text], input[type=url]", dlg);
      if (first) first.focus();
      return;
    }
    var close = e.target.closest("[data-close]");
    if (close) close.closest("dialog").close();
  });

  // Fenêtre partagée par plusieurs lignes : champs et textes repris de data-fill (clé -> champ du formulaire ou [data-fill-text]).
  function fillForm(dlg, values) {
    var form = $("form", dlg);
    Object.keys(values).forEach(function (k) {
      if (form && form.elements[k]) form.elements[k].value = values[k];
      $$('[data-fill-text="' + k + '"]', dlg).forEach(function (el) { el.textContent = values[k]; });
    });
  }

  function fillEdit(dlg, app) {
    var form = $("form", dlg);
    form.setAttribute("action", form.dataset.base.replace("__slug__", app.slug));
    $("[data-title]", dlg).textContent = app.name;
    ["name", "version", "args", "url", "kind", "detect"].forEach(function (k) { if (form.elements[k]) form.elements[k].value = app[k] || ""; });
    $("[data-file]", dlg).textContent = app.filename ? app.filename + "  sha256:" + app.sha256.slice(0, 16) : "";
    $('input[type="file"]', form).value = "";
    $(".files", form).textContent = "";
    appFormState(form);
  }

  // Ajout / modification d'un logiciel : type déduit du lien ou du fichier, rappel des arguments silencieux d'un exe.
  var KINDS = { exe: "exe", msi: "msi", msu: "msu", ps1: "ps1" };
  function appFormState(form) {
    var el = form.elements;
    var file = el.file && el.file.files && el.file.files[0];
    var source = file ? file.name : (el.url && el.url.value) || "";
    var ext = (source.split(/[?#]/)[0].match(/\.([a-z0-9]+)$/i) || [])[1];
    ext = ext ? ext.toLowerCase() : "";
    var chosen = el.kind.value && el.kind.value !== "auto" ? el.kind.value : "";
    var kind = chosen || KINDS[ext] || (ext ? "file" : "");
    var badge = $("[data-kind-badge]", form);
    badge.textContent = "";
    if (kind && !chosen) {
      badge.appendChild(document.createTextNode(t("Type détecté :") + " "));
      var b = document.createElement("b"); b.textContent = kind; badge.appendChild(b);
      if (kind === "file") badge.appendChild(document.createTextNode(" " + t("(copié tel quel sur le poste)")));
    }
    var needsArgs = kind === "exe" && !el.args.value.trim();
    var warn = $("[data-args-warn]", form);
    if (warn) warn.hidden = !needsArgs;
    var adv = $("[data-adv]", form);
    if (adv && needsArgs && !adv.dataset.touched) adv.open = true;
    var summary = $("[data-adv-summary]", form);
    if (summary) summary.textContent = (chosen || t("type automatique")) + " · " +
      (el.args.value.trim() ? el.args.value.trim() : needsArgs ? t("arguments à renseigner") : t("arguments par défaut"));
  }
  $$("form[data-app-form]").forEach(function (form) {
    ["input", "change"].forEach(function (type) { form.addEventListener(type, function () { appFormState(form); }); });
    var adv = $("[data-adv]", form);
    if (adv) $("summary", adv).addEventListener("click", function () { adv.dataset.touched = "1"; });
    appFormState(form);
  });

  /* ---------------------------------------------------------------- filtre */

  // Écoute déléguée : le champ et ses lignes peuvent arriver après le chargement (onglet chargé à son ouverture) ou être
  // remplacés par l'actualisation en place ; le filtre tapé est réappliqué aux lignes actualisées.
  var filterRows = function (input) {
    var q = input.value.trim().toLowerCase();
    var shown = 0;
    $$(input.dataset.filter).forEach(function (row) {
      var hit = !q || (row.dataset.search || row.textContent).toLowerCase().indexOf(q) >= 0;
      row.classList.toggle("hidden", !hit);
      var note = row.nextElementSibling;
      if (note && note.classList.contains("note-row")) note.classList.toggle("hidden", !hit);
      if (hit) shown++;
    });
    var empty = input.dataset.empty && $(input.dataset.empty);
    if (empty) empty.classList.toggle("hidden", shown > 0);
  };
  document.addEventListener("input", function (e) { if (e.target.matches && e.target.matches("[data-filter]")) filterRows(e.target); });
  var refilter = function () { $$("[data-filter]").forEach(function (input) { if (input.value) filterRows(input); }); };
  // Filtre déjà rempli (lien depuis la vue d'ensemble) : appliqué au chargement, comme une saisie.
  $$("[data-filter]").forEach(function (input) { if (input.value) input.dispatchEvent(new Event("input", { bubbles: true })); });

  /* ------------------------------------------------- paquets : recherche + pastilles */

  var filterPkgs = function (box) {
    var search = $("input[type=search]", box), chip = $("[data-chip].on", box), empty = box.dataset.empty ? $(box.dataset.empty) : null;
    var q = (search ? search.value : "").trim().toLowerCase(), mode = chip ? chip.dataset.chip : "all", shown = 0;
    $$(box.dataset.pkgs + " tbody tr").forEach(function (row) {
      var okText = !q || (row.dataset.search || row.textContent).toLowerCase().indexOf(q) >= 0;
      var okChip = mode === "all" || !!row.dataset[mode];   // pastille « x » : lignes data-x
      var hit = okText && okChip;
      row.classList.toggle("hidden", !hit);
      if (hit) shown++;
    });
    if (empty) empty.classList.toggle("hidden", shown > 0);
  };
  document.addEventListener("input", function (e) {
    var box = e.target.matches && e.target.matches("input[type=search]") && e.target.closest("[data-pkgs]");
    if (box) filterPkgs(box);
  });
  document.addEventListener("click", function (e) {
    var chip = e.target.closest && e.target.closest("[data-pkgs] [data-chip]");
    if (!chip) return;
    var box = chip.closest("[data-pkgs]");
    $$("[data-chip]", box).forEach(function (c) {
      c.classList.toggle("on", c === chip);
      c.setAttribute("aria-pressed", String(c === chip));
    });
    filterPkgs(box);
  });
  var refilterPkgs = function () {
    $$("[data-pkgs]").forEach(function (box) {
      var search = $("input[type=search]", box), chip = $("[data-chip].on", box);
      if ((search && search.value) || (chip && chip.dataset.chip !== "all")) filterPkgs(box);
    });
  };
  afterRefresh.push(refilter, refilterPkgs);

  /* ---------------------------------------------------------------- sélection des logiciels */

  var selbar = $(".selbar");
  if (selbar) {
    // Sur fond photo, le flou de la feuille (backdrop-filter de main) sert de repère aux éléments fixes : dedans, la barre
    // se calerait sur le bas de la feuille, et non sur celui de l'écran.
    document.body.appendChild(selbar);
    var base = selbar.dataset.base;
    var all = $("#pick-all");
    var boxes = function () { return $$("input.pick:not(:disabled)"); };
    var refresh = function () {
      var picked = boxes().filter(function (c) { return c.checked; });
      picked.forEach(function (c) { c.closest("tr").classList.add("sel"); });
      boxes().filter(function (c) { return !c.checked; }).forEach(function (c) { c.closest("tr").classList.remove("sel"); });
      var slugs = picked.map(function (c) { return c.value; });
      // Déployer, grouper et la commande PowerShell ne concernent que les logiciels prêts ; retirer, tous les cochés.
      var ready = picked.filter(function (c) { return c.dataset.ready; }).map(function (c) { return c.value; });
      var removing = $("[data-remove-selected]", selbar);
      if (removing) {
        var holder = $("[data-slugs]", removing);
        holder.textContent = "";
        slugs.forEach(function (slug) {
          var field = document.createElement("input");
          field.type = "hidden"; field.name = "slug"; field.value = slug;
          holder.appendChild(field);
        });
        removing.dataset.confirm = slugs.length > 1 ? t("Retirer %(num)s logiciels du catalogue ?", { num: slugs.length }) : t("Retirer ce logiciel du catalogue ?");
      }
      $(".count", selbar).textContent = slugs.length > 1 ? t("%(num)s sélectionnés", { num: slugs.length }) : t("%(num)s sélectionné", { num: slugs.length });
      $("code", selbar).textContent = "irm '" + base + ready.join(",") + "' | iex";
      $(".cmd", selbar).hidden = !ready.length;
      ["data-deploy-selected", "data-group-selected"].forEach(function (attribute) {
        var link = $("[" + attribute + "]", selbar);
        if (!link) return;
        if (!link.dataset.base) link.dataset.base = link.getAttribute("href");
        var destination = new URL(link.dataset.base, window.location.href);
        ready.forEach(function (slug) { destination.searchParams.append("app", slug); });
        link.href = destination.href;
        link.hidden = !ready.length;
      });
      selbar.classList.toggle("on", slugs.length > 0);
      if (all) all.checked = slugs.length > 0 && slugs.length === boxes().length;
    };
    document.addEventListener("change", function (e) { if (e.target.classList.contains("pick")) refresh(); });
    if (all) all.addEventListener("change", function () { boxes().forEach(function (c) { if (!c.closest("tr").classList.contains("hidden")) c.checked = all.checked; }); refresh(); });
    $("[data-clear]", selbar).addEventListener("click", function () { boxes().forEach(function (c) { c.checked = false; }); refresh(); });
    refresh();
  }

  /* ---------------------------------------------------------------- modèles de formulaire */

  // Liste de modèles : l'option choisie remplit les champs du formulaire (data-fill = {nom du champ: valeur}).
  document.addEventListener("change", function (e) {
    if (!e.target.matches("select[data-preset]")) return;
    var option = e.target.selectedOptions[0], form = e.target.form;
    if (!option || !option.dataset.fill || !form) return;
    var values = JSON.parse(option.dataset.fill);
    Object.keys(values).forEach(function (name) { var field = form.elements[name]; if (field) field.value = values[name]; });
  });

  /* ---------------------------------------------------------------- fonctionnalités */

  // Confirmation précise : ce qui est activé, ce qui est coupé, et ce qui l'est avec par dépendance ; rien à confirmer
  // quand rien ne change. Composée à l'envoi, juste avant la fenêtre de confirmation commune (qui écoute plus haut).
  $$("[data-feature-form]").forEach(function (form) {
    var title = form.dataset.confirm;
    form.addEventListener("submit", function () {
      if (form.dataset.confirmed) return;
      var boxes = $$("input[type=checkbox][role=switch]:not(:disabled)", form);
      var on = [], off = [], offKeys = [], service = false;
      boxes.forEach(function (box) {
        if (box.checked === box.defaultChecked) return;
        (box.checked ? on : off).push(box.dataset.label);
        if (!box.checked) offKeys.push(box.name);
        if (box.hasAttribute("data-service")) service = true;
      });
      var also = boxes.filter(function (box) {
        return box.checked && (box.dataset.depends || "").split(",").some(function (k) { return k && offKeys.indexOf(k) >= 0; });
      }).map(function (box) { return box.dataset.label; });
      if (!on.length && !off.length) { delete form.dataset.confirm; return; }
      var text = [];
      if (on.length) text.push(t("Activer : %(list)s.", { list: on.join(", ") }));
      if (off.length) text.push(t("Couper : %(list)s. Leurs pages et leurs API sont aussitôt refusées ; leurs données sont gardées.", { list: off.join(", ") }));
      if (also.length) text.push(t("Coupées aussi, car elles en dépendent : %(list)s.", { list: also.join(", ") }));
      if (service) text.push(t("Les services réseau correspondants sont arrêtés ou relancés."));
      form.dataset.confirm = title;
      form.dataset.confirmText = text.join(" ");
    });
  });

  /* ---------------------------------------------------------------- partages de fichiers */

  // Taille limite au curseur ou au clavier, dessinée sur la barre de la partition choisie (segment « nouveau ») ;
  // dossier proposé d'après le nom, comme le serveur le choisira s'il reste vide.
  var GIB = 1073741824;
  var shareSlug = function (text) {
    return (text || "").normalize("NFKD").replace(/[^\x00-\x7f]/g, "").toLowerCase()
      .replace(/[^a-z0-9]+/g, "-").replace(/^-+|-+$/g, "").slice(0, 63);
  };
  $$("[data-share-form]").forEach(function (form) {
    var range = $("[data-share-range]", form), size = $("[data-share-size]", form);
    if (!range || !size) return;
    var chosen = function () { return $("[data-share-mount]:checked", form); };
    var bounds = function () {
      var m = chosen();
      var room = m ? Number(m.dataset.available) : Number(range.dataset.available || 0) + Number(range.dataset.current || 0);
      range.max = String(Math.max(1, Math.floor(room / GIB), Number(size.value) || 1));
    };
    var out = $("[data-share-out]", form);
    var draw = function () {
      if (out) out.textContent = (Number(size.value) || 0) + " " + t("Go");
      $$("[data-share-preview]", form).forEach(function (r) { r.setAttribute("width", "0"); });
      var m = chosen(), box = m && m.closest(".share-choice"), bar = box && $("[data-share-preview]", box);
      if (!bar) return;
      var width = 1000 * (Number(size.value) || 0) * GIB / Number(bar.dataset.total);
      bar.setAttribute("width", String(Math.max(0, Math.min(width, 1000 - Number(bar.dataset.start)))));
    };
    range.addEventListener("input", function () { size.value = range.value; draw(); });
    size.addEventListener("input", function () {
      if (Number(size.value) > Number(range.max)) range.max = size.value;
      range.value = size.value;
      draw();
    });
    // Dossier que loco créera : dossier des partages de la partition choisie, puis le nom du partage sans accent.
    var name = $("[data-share-name]", form), dest = $("[data-share-dest]", form);
    var where = function () {
      var m = chosen();
      if (dest && m) dest.textContent = m.dataset.base + "/" + (shareSlug(name && name.value) || dest.dataset.empty);
    };
    $$("[data-share-mount]", form).forEach(function (m) {
      m.addEventListener("change", function () { bounds(); draw(); where(); });
    });
    if (name) name.addEventListener("input", where);
    bounds();
    draw();
    where();
  });

  // Nouvel utilisateur Samba : un compte loco (liste) ou un utilisateur Samba seul (identifiant) ; le champ de l'autre
  // choix est désactivé, donc pas envoyé.
  $$("[data-share-user]").forEach(function (form) {
    var pick = function () {
      var kind = ($("[data-share-kind]:checked", form) || {}).value;
      [["loco", "[data-kind-loco]"], ["samba", "[data-kind-samba]"]].forEach(function (pair) {
        var box = $(pair[1], form);
        if (!box) return;
        box.hidden = kind !== pair[0];
        $$("input, select", box).forEach(function (field) { field.disabled = kind !== pair[0]; });
      });
    };
    $$("[data-share-kind]", form).forEach(function (r) { r.addEventListener("change", pick); });
    pick();
  });

  /* ---------------------------------------------------------------- mot de passe (Mon compte) */

  // Règles vérifiées en direct (les mêmes que le serveur) et affichage du mot de passe à la demande.
  $$("[data-password-form]").forEach(function (form) {
    var fresh = $("input[name=new]", form), confirm = $("input[name=confirm]", form);
    var min = Number(form.dataset.min) || 12, user = (form.dataset.username || "").toLowerCase();
    var check = function () {
      var v = fresh.value, rules = {
        length: v.length >= min,
        username: !!v && (!user || v.toLowerCase().indexOf(user) < 0),
        variety: new Set(v).size >= 5,
        match: !!v && v === confirm.value
      };
      $$("[data-rule]", form).forEach(function (li) { li.classList.toggle("ok", rules[li.dataset.rule]); });
    };
    fresh.addEventListener("input", check); confirm.addEventListener("input", check); check();
  });
  // Afficher / masquer : bouton œil sur chaque champ de mot de passe (ajouté ici, pour toutes les pages).
  var EYE = '<svg class="eye" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true" focusable="false"><path d="M2 12s3.5-7 10-7 10 7 10 7-3.5 7-10 7S2 12 2 12Z"/><circle cx="12" cy="12" r="3"/></svg>' +
            '<svg class="eye-off" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true" focusable="false"><path d="M10.6 5.1A10.4 10.4 0 0 1 12 5c6.5 0 10 7 10 7a17 17 0 0 1-2.2 3.2M6.6 6.6C3.7 8.4 2 12 2 12s3.5 7 10 7c1.7 0 3.2-.4 4.5-1.1M9.9 9.9a3 3 0 0 0 4.2 4.2M2 2l20 20"/></svg>';
  window.lrEyeIcons = EYE;
  $$('input[type="password"]').forEach(function (input) {
    var wrap = input.parentElement;
    if (!wrap.classList.contains("password-field")) {
      wrap = document.createElement("span"); wrap.className = "password-field";
      input.parentNode.insertBefore(wrap, input); wrap.appendChild(input);
    }
    if ($(".reveal", wrap)) return;
    var b = document.createElement("button");
    b.type = "button"; b.className = "reveal"; b.innerHTML = EYE;
    b.setAttribute("aria-pressed", "false"); b.setAttribute("aria-label", t("Afficher le mot de passe")); b.title = t("Afficher le mot de passe");
    wrap.appendChild(b);
  });
  // Générer un mot de passe façon KeePass : longueur et types de caractères choisis dans les options du générateur
  // (retenues par le navigateur), au moins un caractère de chaque type coché, tirage uniforme sans biais de modulo
  // (aléa du navigateur) ; affiché en clair.
  var PW_SETS = {upper: "ABCDEFGHIJKLMNOPQRSTUVWXYZ", lower: "abcdefghijklmnopqrstuvwxyz", digits: "0123456789",
                 special: "!#$%&()*+,-./:;<=>?@[]^_{|}~"};
  var PW_AMBIGUOUS = "O0oIl1|";
  var PW_DEFAULTS = {length: 20, upper: true, lower: true, digits: true, special: true, unambiguous: true};
  function pwOptions() {
    var o = Object.assign({}, PW_DEFAULTS);
    try { Object.assign(o, JSON.parse(localStorage.getItem("loco.pwgen") || "{}")); } catch (e) { /* réglages par défaut */ }
    o.length = Math.min(64, Math.max(8, parseInt(o.length, 10) || PW_DEFAULTS.length));
    return o;
  }
  function pwPools(o) {
    return ["upper", "lower", "digits", "special"].filter(function (k) { return o[k]; }).map(function (k) {
      return o.unambiguous ? PW_SETS[k].split("").filter(function (c) { return PW_AMBIGUOUS.indexOf(c) < 0; }).join("") : PW_SETS[k];
    });
  }
  function pwIndex(n) {                       // entier uniforme dans [0, n) : les tirages au-delà du dernier multiple de n sont rejetés
    var limit = Math.floor(4294967296 / n) * n, buf = new Uint32Array(1);
    do { crypto.getRandomValues(buf); } while (buf[0] >= limit);
    return buf[0] % n;
  }
  function randomPassword(o) {
    o = o || pwOptions();
    var pools = pwPools(o);
    if (!pools.length) pools = [PW_SETS.lower];
    var all = pools.join(""), out = pools.map(function (pool) { return pool[pwIndex(pool.length)]; });
    while (out.length < o.length) out.push(all[pwIndex(all.length)]);
    for (var i = out.length - 1; i > 0; i--) { var j = pwIndex(i + 1), c = out[i]; out[i] = out[j]; out[j] = c; }
    return out.join("");
  }
  function pwBits(o) { var n = pwPools(o).join("").length; return n ? Math.round(o.length * Math.log2(n)) : 0; }
  function pwPanelRead(panel) {
    var o = {};
    $$("[data-gen-opt]", panel).forEach(function (i) { o[i.dataset.genOpt] = i.type === "checkbox" ? i.checked : +i.value; });
    return o;
  }
  function pwPanelShow(panel, o) {
    $$("[data-gen-opt]", panel).forEach(function (i) {
      if (i.type === "checkbox") i.checked = !!o[i.dataset.genOpt]; else i.value = o[i.dataset.genOpt];
    });
    $("[data-gen-length]", panel).textContent = o.length;
    var q = $("[data-gen-quality]", panel), bits = pwBits(o);
    q.textContent = "";
    q.className = "pw-gen-q" + (!bits ? "" : bits < 64 ? " weak" : bits < 90 ? " fair" : " strong");
    if (!bits) { q.textContent = t("Cochez au moins un type de caractères."); return; }
    var level = document.createElement("b");
    level.textContent = bits < 64 ? t("faible") : bits < 90 ? t("correcte") : bits < 128 ? t("forte") : t("très forte");
    q.append(t("Force estimée : %(bits)s bits", {bits: bits}) + " · ", level);
  }
  function fillGenerated(input, button) {
    var eye = $(".reveal", input.parentElement);
    input.value = randomPassword();
    input.dataset.generated = "1";
    input.type = "text";
    if (eye) { eye.setAttribute("aria-pressed", "true"); eye.title = t("Masquer le mot de passe"); eye.setAttribute("aria-label", eye.title); }
    if (button) { button.classList.remove("spun"); void button.offsetWidth; button.classList.add("spun"); }
    input.dispatchEvent(new Event("input", {bubbles: true}));
  }
  $$(".pw-gen").forEach(function (panel) { pwPanelShow(panel, pwOptions()); });
  document.addEventListener("input", function (e) {
    var opt = e.target.closest && e.target.closest("[data-gen-opt]");
    if (!opt) {
      // Saisi au clavier : ce n'est plus un mot de passe généré, les options ne le remplacent plus.
      if (e.isTrusted && e.target.matches && e.target.matches("input[data-pw-rules]")) e.target.dataset.generated = "0";
      return;
    }
    var panel = opt.closest(".pw-gen"), o = pwPanelRead(panel);
    try { localStorage.setItem("loco.pwgen", JSON.stringify(o)); } catch (err) { /* navigation privée */ }
    $$(".pw-gen").forEach(function (other) { pwPanelShow(other, o); });       // même réglage dans chaque fenêtre
    var input = document.getElementById(panel.dataset.genFor);
    if (input && input.dataset.generated === "1" && pwBits(o)) fillGenerated(input, null);   // aperçu, comme KeePass
  });
  document.addEventListener("click", function (e) {
    var toggle = e.target.closest("[data-gen-toggle]");
    if (!toggle) return;
    var panel = document.getElementById(toggle.dataset.genToggle), open = panel.hidden;
    panel.hidden = !open;
    toggle.setAttribute("aria-expanded", open ? "true" : "false");
  });
  function checkPwRule(input) {
    var rule = document.getElementById(input.getAttribute("aria-describedby") || "");
    if (!rule) return;
    var v = input.value, form = input.form;
    var user = (input.dataset.pwUser || (form && form.username ? form.username.value : "")).trim().toLowerCase();
    var ok = v.length >= +input.dataset.pwRules && new Set(v).size >= 5 && !(user && v.toLowerCase().indexOf(user) >= 0);
    rule.classList.toggle("ok", !!v && ok);
    rule.classList.toggle("bad", !!v && !ok);
    rule.textContent = !v ? (input.dataset.pwEmpty || t("Vide : un mot de passe sera généré à la création")) :
      ok ? t("Mot de passe valide") : t("%(n)s caractères minimum, sans le nom du compte", {n: input.dataset.pwRules});
  }
  $$("input[data-pw-rules]").forEach(function (input) {
    var update = function () { checkPwRule(input); };
    input.addEventListener("input", update);
    if (input.form && input.form.username) input.form.username.addEventListener("input", update);
    update();
  });
  document.addEventListener("click", function (e) {
    var b = e.target.closest("[data-generate]");
    if (!b) return;
    var input = document.getElementById(b.dataset.generate);
    fillGenerated(input, b);
    input.focus(); input.select();
  });
  // Réinitialiser le mot de passe d'un compte : une seule fenêtre, remplie pour le compte choisi (choisir ou générer).
  document.addEventListener("click", function (e) {
    var b = e.target.closest("[data-reset-account]"), dlg = $("#reset-account");
    if (!b || !dlg) return;
    var form = $("form", dlg), input = $("#reset-password", dlg), sso = b.dataset.sso === "1", eye = $(".reveal", input.parentElement);
    form.setAttribute("action", b.dataset.resetAccount);
    $("[data-reset-name]", dlg).textContent = b.dataset.name;
    $("[data-reset-local]", dlg).hidden = sso; $("[data-reset-sso]", dlg).hidden = !sso;
    $("[data-reset-ok]", dlg).hidden = sso; $("[data-reset-ok-sso]", dlg).hidden = !sso;
    input.value = ""; input.type = "password"; input.dataset.generated = "0"; input.dataset.pwUser = b.dataset.name;
    if (eye) { eye.setAttribute("aria-pressed", "false"); eye.title = t("Afficher le mot de passe"); eye.setAttribute("aria-label", eye.title); }
    $('input[type="checkbox"][name="must_change"]', dlg).checked = true;
    checkPwRule(input);
    dlg.showModal();
    input.focus();
  });
  /* ---------------------------------------------------------------- choix conditionnels et planification */

  // [data-show-for="nom:v1 v2"] : visible (et ses champs envoyés) seulement si le bouton radio « nom » coché vaut v1 ou v2.
  function syncSwitches(form) {
    // Choix qui change la destination du formulaire (nouveau dépôt APT ou RPM).
    var target = form.querySelector("input[data-action]:checked");
    if (target) form.setAttribute("action", target.dataset.action);
    $$("[data-show-for]", form).forEach(function (el) {
      var spec = el.dataset.showFor.split(":"), checked = form.querySelector('input[name="' + spec[0] + '"]:checked');
      var on = !!checked && spec[1].split(" ").indexOf(checked.value) >= 0;
      el.hidden = !on;
      $$("input, select, textarea", el).forEach(function (i) { i.disabled = !on; });
    });
    var alt = form.dataset.altWhen;                // formulaire à deux issues (exécuter maintenant / planifier)
    if (alt) {
      var parts = alt.split(":"), picked = form.querySelector('input[name="' + parts[0] + '"]:checked');
      var on2 = !!picked && picked.value === parts[1];
      ["confirm", "confirmText", "confirmOk"].forEach(function (k) {
        if (form.dataset[k + "Base"] === undefined) form.dataset[k + "Base"] = form.dataset[k] || "";
        form.dataset[k] = on2 ? form.dataset[k + "Alt"] : form.dataset[k + "Base"];
      });
      $$("[data-alt]", form).forEach(function (b) {
        var label = $("[data-label]", b) || b;
        if (b.dataset.base === undefined) b.dataset.base = label.textContent;
        label.textContent = on2 ? b.dataset.alt : b.dataset.base;
      });
    }
    $$("[data-planner]", form).forEach(renderPlanner);
  }
  var EN = LANG === "en";
  var DAYS_FR = EN ? ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]
                   : ["lundi", "mardi", "mercredi", "jeudi", "vendredi", "samedi", "dimanche"];
  var MONTHS_FR = EN ? ["January", "February", "March", "April", "May", "June", "July", "August", "September", "October", "November", "December"]
                     : ["janvier", "février", "mars", "avril", "mai", "juin", "juillet", "août", "septembre", "octobre", "novembre", "décembre"];
  function ordinal(n) {
    if (!EN) return n === 1 ? "1er" : String(n);
    var s = n % 100 >= 11 && n % 100 <= 13 ? "th" : ({ 1: "st", 2: "nd", 3: "rd" })[n % 10] || "th";
    return n + s;
  }
  function pad2(n) { return (n < 10 ? "0" : "") + n; }
  function dayIndex(d) { return (d.getDay() + 6) % 7; }        // lundi = 0, comme côté serveur
  function joinFr(a) { return a.length < 2 ? a.join("") : a.slice(0, -1).join(", ") + (EN ? " and " : " et ") + a[a.length - 1]; }
  function whenFr(d) {
    var year = d.getFullYear() !== new Date().getFullYear() ? " " + d.getFullYear() : "", hm = pad2(d.getHours()) + ":" + pad2(d.getMinutes());
    if (EN) return DAYS_FR[dayIndex(d)] + ", " + MONTHS_FR[d.getMonth()] + " " + d.getDate() + (year ? "," + year : "") + " at " + hm;
    return DAYS_FR[dayIndex(d)] + " " + ordinal(d.getDate()) + " " + MONTHS_FR[d.getMonth()] + year + " à " + hm;
  }
  function plannerState(box) {
    var rec = box.querySelector('input[name="recurrence"]:checked'), date = box.querySelector('input[name="start_date"]').value;
    var time = box.querySelector('input[name="at_time"]').value;
    return { rec: rec ? rec.value : "once", date: date, time: time, monthday: parseInt(box.querySelector('select[name="monthday"]').value, 10),
             days: $$('input[name="weekdays"]:checked', box).map(function (i) { return parseInt(i.value, 10); }) };
  }
  // Même calcul que schedules.next_occurrence : première occurrence strictement après maintenant.
  function nextRun(st) {
    if (!/^\d{4}-\d{2}-\d{2}$/.test(st.date) || !/^\d{2}:\d{2}$/.test(st.time)) return null;
    var p = st.date.split("-").map(Number), h = st.time.split(":").map(Number), now = new Date();
    var start = new Date(p[0], p[1] - 1, p[2]), at = function (d) { return new Date(d.getFullYear(), d.getMonth(), d.getDate(), h[0], h[1]); };
    if (st.rec === "once") { var once = at(start); return once > now ? once : null; }
    var day = start > now ? start : new Date(now.getFullYear(), now.getMonth(), now.getDate());
    if (st.rec === "monthly") {
      for (var m = 0; m < 25; m++) {
        var y = day.getFullYear(), mo = day.getMonth() + m, last = new Date(y, mo + 1, 0).getDate();
        var c = at(new Date(y, mo, Math.min(st.monthday, last)));
        if (c > now && c >= start) return c;
      }
      return null;
    }
    var allowed = st.rec === "weekly" ? st.days : [0, 1, 2, 3, 4, 5, 6];
    for (var o = 0; o < 8; o++) {
      var d = new Date(day.getFullYear(), day.getMonth(), day.getDate() + o), w = at(d);
      if (allowed.indexOf(dayIndex(d)) >= 0 && w > now) return w;
    }
    return null;
  }
  function describeFr(st) {
    var at = st.time;
    if (st.rec === "once") { var p = st.date.split("-").map(Number), h = st.time.split(":").map(Number); return t("Le %(when)s", { when: whenFr(new Date(p[0], p[1] - 1, p[2], h[0], h[1])) }); }
    if (st.rec === "daily") return t("Chaque jour à %(at)s", { at: at });
    if (st.rec === "weekly") {
      var days = st.days.slice().sort();
      if (days.length === 7) return t("Chaque jour à %(at)s", { at: at });
      if (days.join() === "0,1,2,3,4") return t("Du lundi au vendredi à %(at)s", { at: at });
      if (days.join() === "5,6") return t("Le week-end à %(at)s", { at: at });
      return t("Chaque %(days)s à %(at)s", { days: joinFr(days.map(function (d) { return DAYS_FR[d]; })), at: at });
    }
    if (st.monthday === 31) return t("Le dernier jour de chaque mois à %(at)s", { at: at });
    return t("Le %(day)s de chaque mois à %(at)s", { day: ordinal(st.monthday), at: at });
  }

  function renderPlanner(box) {
    var st = plannerState(box), out = $("[data-summary]", box), text = $("span", out), label = $("[data-date-label]", box);
    if (label) label.textContent = st.rec === "once" ? t("Date") : t("À partir du");
    var next = st.rec === "weekly" && !st.days.length ? null : nextRun(st);
    out.classList.toggle("warn", !next);
    if (st.rec === "weekly" && !st.days.length) text.textContent = t("Choisissez au moins un jour de la semaine.");
    else if (!st.date || !st.time) text.textContent = t("Indiquez une date et une heure.");
    else text.textContent = describeFr(st) + (next ? (st.rec === "once" ? "" : " · " + t("prochaine exécution : %(when)s", { when: whenFr(next) })) : " · " + t("cet instant est déjà passé"));
  }
  // Écoute déléguée : un formulaire remplacé par l'actualisation en place garde ses choix conditionnels.
  var switched = function (form) { return form && (form.querySelector("[data-show-for], [data-planner], [data-alt-when]") || form.dataset.altWhen) ? form : null; };
  $$("form").forEach(function (form) { if (switched(form)) syncSwitches(form); });
  document.addEventListener("change", function (e) { var form = switched(e.target.closest && e.target.closest("form")); if (form) syncSwitches(form); });
  document.addEventListener("input", function (e) {
    var form = e.target.closest && e.target.closest("[data-planner]") && switched(e.target.closest("form"));
    if (form) syncSwitches(form);
  });
  afterRefresh.push(function (zone) {
    $$("form", zone).concat(zone.closest("form") || []).forEach(function (form) { if (switched(form)) syncSwitches(form); });
  });

  document.addEventListener("click", function (e) {
    var b = e.target.closest(".reveal");
    if (!b) return;
    var input = $("input", b.parentElement), show = input.type === "password", label = show ? t("Masquer le mot de passe") : t("Afficher le mot de passe");
    input.type = show ? "text" : "password";
    b.setAttribute("aria-pressed", String(show)); b.setAttribute("aria-label", label); b.title = label;
  });

  /* ---------------------------------------------------------------- membres d'un groupe */

  // Compteur des cases cochées (groupes, préparation d'un déploiement) et lignes cochées seules (éditeur de groupe).
  function syncPicked() {
    $$("[data-checked-count]").forEach(function (el) {
      el.textContent = $$(el.dataset.checkedCount).filter(function (c) { return c.checked; }).length;
    });
    $$("#group-members input[type=checkbox]").forEach(function (c) { c.closest("tr").classList.toggle("picked", c.checked); });
  }
  document.addEventListener("change", function (e) {
    if (e.target.matches("input[type=checkbox], input[type=radio]")) syncPicked();
    if (e.target.matches("[data-only-checked]")) $(e.target.dataset.onlyChecked).classList.toggle("only-picked", e.target.checked);
  });
  if ($("[data-checked-count]")) syncPicked();

  /* ---------------------------------------------------------------- jauges */

  var widths = function (root) {
    $$("[data-width]", root).forEach(function (el) { el.style.width = Math.max(0, Math.min(100, Number(el.dataset.width))) + "%"; });
  };
  widths(document);
  afterRefresh.push(widths);

  /* ---------------------------------------------------------------- actualisation en direct */

  // Requête d'actualisation qui abandonne au bout de ms : un serveur qui ne répond pas ne doit pas figer le suivi en direct.
  function timedFetch(url, options, ms) {
    if (!window.AbortController) return fetch(url, options);
    var ctrl = new AbortController(), timer = setTimeout(function () { ctrl.abort(); }, ms || 20000);
    options = Object.assign({}, options, { signal: ctrl.signal });
    return fetch(url, options).then(function (r) { clearTimeout(timer); return r; }, function (e) { clearTimeout(timer); throw e; });
  }

  // every : en millisecondes, ou fonction qui le donne à chaque relevé (rythme qui change en cours de route).
  function poll(url, every, fn) {
    var busy = false;
    var tick = function () {
      if (document.hidden || busy) return;
      busy = true;
      timedFetch(url, { headers: { "X-Requested-With": "fetch" }, credentials: "same-origin" })
        .then(function (r) { if (r.status === 401) { window.location.reload(); throw new Error("401"); } if (!r.ok) throw new Error(r.status); return r.json(); })
        .then(fn).catch(function () {}).then(function () { busy = false; });
    };
    var plan = function () { setTimeout(function () { tick(); plan(); }, typeof every === "function" ? every() : every); };
    plan();
    document.addEventListener("visibilitychange", function () { if (!document.hidden) tick(); });   // retour sur l'onglet
    window.addEventListener("pageshow", function (e) { if (e.persisted) tick(); });              // bouton Précédent / Suivant
    return tick;
  }

  // Texte sûr dans un élément comme dans un attribut entre guillemets.
  function esc(s) {
    return String(s).replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;").replace(/"/g, "&quot;").replace(/'/g, "&#39;");
  }

  // Journal Windows Update : remplace les lignes, en signalant les nouvelles.
  function renderWuLog(d) {
    var body = $("#wu-log"), none = $("#wu-none");
    var known = {};
    Array.prototype.forEach.call(body.rows, function (r) { known[r.dataset.key] = 1; });
    body.innerHTML = d.recent.map(function (r) {
      var key = r.time + r.client + r.file;
      var file = r.file.length > 70 ? r.file.slice(0, 70) + "…" : r.file;
      var who = r.name ? '<span>' + esc(r.name) + '</span><span class="sub mono">' + esc(r.client) + (r.shared ? ' · ' + esc(t('adresse partagée (NAT)')) : '') + '</span>'
                       : '<span class="mono">' + esc(r.client) + '</span>';
      var source = r.source === "cache" ? '<span class="st ok">cache</span>' : '<span class="st">' + esc(r.source) + '</span>';
      return '<tr' + (known[key] ? "" : ' class="new"') + ' data-key="' + esc(key) + '">' +
        '<td class="mono muted nowrap">' + esc(r.time) + '</td><td class="nowrap">' + who + '</td>' +
        '<td><span class="mono">' + esc(file) + '</span><span class="sub">' + esc(r.host) + '</span></td>' +
        '<td class="num nowrap">' + (r.size ? bytes(r.size) : "—") + '</td>' +
        '<td class="nowrap" title="' + esc(r.cache) + '">' + source + '</td></tr>';
    }).join("");
    none.classList.toggle("hidden", d.recent.length > 0);
  }

  // Catalogue Windows : progression des téléchargements, rechargement quand un état change.
  function renderApps(d) {
    var changed = false;
    d.apps.forEach(function (a) {
      var row = $('[data-slug="' + a.slug + '"]');
      if (!row) return;
      if (row.dataset.status !== a.status) { changed = true; return; }
      var el = $("[data-progress]", row);
      if (!el || !a.progress.done) return;
      el.textContent = a.progress.total
        ? t("téléchargement %(pct)s %%", { pct: Math.round(100 * a.progress.done / a.progress.total) }).replace("%%", "%")
        : t("téléchargement %(size)s", { size: bytes(a.progress.done) });
    });
    if (changed) guardedReload();
  }

  // Opération de l'appliance : journal en direct, rechargement à la fin (le portail redémarre pendant
  // une mise à jour : les requêtes échouent quelques secondes, l'actualisation reprend ensuite).
  function renderJob(d) {
    var log = $("#job-log");
    var bottom = log.scrollHeight - log.scrollTop - log.clientHeight < 40;
    log.textContent = d.log || t("Journal vide.");
    if (bottom) log.scrollTop = log.scrollHeight;
    if (d.state !== "queued" && d.state !== "running") window.location.reload();
  }

  // Réseau en direct (vue d'ensemble) : débit calculé entre deux relevés des compteurs de l'interface, courbe des
  // 2 dernières minutes avec une échelle commune aux deux sens pour qu'ils restent comparables.
  var net = $("[data-net]");
  if (net) {
    var SPAN = 60, EVERY = 2000, samples = [], previous = null;
    var cells = $$("[data-net-dir]", net), sparks = $$("[data-spark]", net);
    // La courbe survit à un rechargement ou à un aller-retour dans le portail, tant que la mesure reste récente.
    var kept = {};
    try { kept = JSON.parse(sessionStorage.getItem("loco-net")) || {}; } catch (e) { /* mémoire indisponible : courbe vide */ }
    samples = (kept.samples || []).filter(function (p) { return Date.now() - p.at < SPAN * EVERY; });
    var bits = function (v) {
      var units = ["bit/s", "kbit/s", "Mbit/s", "Gbit/s"], i = 0;
      while (v >= 1000 && i < units.length - 1) { v /= 1000; i++; }
      var s = i === 0 ? String(Math.round(v)) : v < 10 ? v.toFixed(2) : v < 100 ? v.toFixed(1) : String(Math.round(v));
      return (LANG === "en" ? s : s.replace(".", ",")) + " " + units[i];
    };
    var note = function (cell, dir) {
      var peak = Math.max.apply(null, samples.map(function (p) { return p[dir] || 0; }));
      $("[data-net-note]", cell).textContent = t("pic sur %(s)s s : %(rate)s", { s: Math.round(samples.length * EVERY / 1000), rate: bits(peak) });
    };
    var step = 120 / (SPAN - 1);
    // Tracé d'une série : points du plus ancien au plus récent, calés à droite ; l'aire descend jusqu'à la base.
    var trace = function (svg, key, top) {
      var points = [];
      samples.forEach(function (p, i) {
        if (p[key] == null) return;
        points.push([(120 - (samples.length - 1 - i) * step).toFixed(2), (38 - 34 * Math.min(p[key], top) / top).toFixed(2)]);
      });
      var line = points.map(function (p, i) { return (i ? "L" : "M") + p[0] + " " + p[1]; }).join(" ");
      $(".line", svg).setAttribute("d", line);
      $(".area", svg).setAttribute("d", points.length > 1 ? line + " L" + points[points.length - 1][0] + " 39 L" + points[0][0] + " 39 Z" : "");
    };
    var render = function () {
      var last = samples[samples.length - 1];
      if (last.rx != null) {
        var top = Math.max(1000, Math.max.apply(null, samples.map(function (p) { return Math.max(p.rx || 0, p.tx || 0); })));
        cells.forEach(function (cell) {
          var dir = cell.dataset.netDir;
          trace(cell, dir, top);
          $("[data-net-value]", cell).textContent = bits(last[dir]);
          if (!cell.dataset.hover) note(cell, dir);
        });
      }
      // Processeur et mémoire : échelle fixe de 0 à 100 %, couleur selon le dernier niveau, chiffre mis à jour avec la courbe.
      sparks.forEach(function (svg) {
        var key = svg.dataset.spark, v = last[key];
        trace(svg, key, 100);
        if (v == null) return;
        level(svg, v);
        var figure = $('[data-fmt="pct"]', svg.closest(".server-cell"));
        if (figure) figure.textContent = Math.round(v) + " %";
      });
    };
    cells.forEach(function (cell) {
      var svg = $(".net-spark", cell), dir = cell.dataset.netDir;
      svg.addEventListener("mousemove", function (e) {
        if (!samples.length) return;
        var box = svg.getBoundingClientRect();
        var back = Math.round((box.right - e.clientX) / box.width * (SPAN - 1));
        var p = samples[Math.max(0, samples.length - 1 - back)];
        if (p[dir] == null) return;
        cell.dataset.hover = "1";
        $("[data-net-note]", cell).textContent = t("il y a %(s)s s : %(rate)s", { s: Math.round((Date.now() - p.at) / 1000), rate: bits(p[dir]) });
      });
      svg.addEventListener("mouseleave", function () { delete cell.dataset.hover; if (samples.length) note(cell, dir); });
    });
    var sample = function () {
      if (document.hidden) return;
      fetch(net.dataset.net, { headers: { "X-Requested-With": "fetch" }, credentials: "same-origin" })
        .then(function (r) { if (!r.ok) throw new Error(r.status); return r.json(); })
        .then(function (d) {
          $("[data-net-off]", net).classList.toggle("hidden", d.available);
          $(".net-cells", net).classList.toggle("hidden", !d.available);
          if (d.available) {
            $("[data-net-iface]", net).textContent = d.iface;
            if (kept.iface && kept.iface !== d.iface) samples = [];
            kept.iface = d.iface;
          }
          if (previous && d.t > previous.t) {
            var dt = d.t - previous.t, point = { at: Date.now() };
            if (d.available && previous.available && d.iface === previous.iface) {
              point.rx = Math.max(0, (d.rx - previous.rx) * 8 / dt);
              point.tx = Math.max(0, (d.tx - previous.tx) * 8 / dt);
            }
            // Processeur : part du temps non inactif entre deux relevés des compteurs ; mémoire : part occupée.
            if (d.cpu && previous.cpu && d.cpu[0] > previous.cpu[0]) {
              point.cpu = Math.max(0, Math.min(100, 100 * (1 - (d.cpu[1] - previous.cpu[1]) / (d.cpu[0] - previous.cpu[0]))));
            }
            if (typeof d.mem === "number") point.mem = d.mem;
            if (point.rx != null || point.cpu != null || point.mem != null) {
              samples.push(point);
              if (samples.length > SPAN) samples.shift();
              try { sessionStorage.setItem("loco-net", JSON.stringify({ iface: kept.iface, samples: samples })); } catch (e) { /* idem */ }
              render();
            }
          }
          previous = d;
        })
        .catch(function () {});
    };
    if (samples.length) render();
    sample();
    setTimeout(sample, 1000);
    setInterval(sample, EVERY);
    document.addEventListener("visibilitychange", function () { if (!document.hidden) { previous = null; sample(); } });
  }

  /* ---------------------------------------------------------------- supervision en direct */
  // Tant que l'onglet Supervision est visible, la page signale qu'elle regarde (l'agent envoie alors un relevé toutes
  // les 2 s) et trace les 3 dernières minutes. Onglet quitté ou fenêtre cachée : plus aucune demande.
  // Portée propre : tout app.js partage une seule fonction, et d'autres blocs déclarent aussi « tick », « start »…
  if ($("[data-live]")) (function (liveBox) {
    var SPAN = 180, X0 = 64, X1 = 1080, Y0 = 12, Y1 = 164;
    var panel = liveBox.closest("[data-panel]"), stateEl = $("[data-live-state]", liveBox);
    var svg = $(".live-chart", liveBox), tip = $(".live-tip", liveBox), cross = $(".live-cross", liveBox);
    var pts = [], since = 0, timer = null, started = 0, offset = 0;
    var lang = document.documentElement.lang || "fr";
    var UNITS = lang === "en" ? ["B", "KB", "MB", "GB", "TB"] : lang === "es" ? ["B", "KB", "MB", "GB", "TB"] : ["o", "Ko", "Mo", "Go", "To"];
    var human = function (n) {
      n = Number(n) || 0;
      for (var i = 0; i < UNITS.length; i++) {
        if (n < 999.95 || i === UNITS.length - 1) {
          if (!i) return Math.round(n) + " " + UNITS[0];
          var text = n < 10 ? n.toFixed(2) : n.toFixed(1);
          return (lang === "en" ? text : text.replace(".", ",")) + " " + UNITS[i];
        }
        n /= 1024;
      }
    };
    var serverNow = function () { return Date.now() / 1000 + offset; };
    var xOf = function (at, now) { return X0 + (X1 - X0) * (1 - (now - at) / SPAN); };
    var yOf = function (v) { return Y1 - (Y1 - Y0) * Math.min(100, Math.max(0, v)) / 100; };
    var render = function () {
      var now = serverNow(), ends = [];
      ["cpu", "mem"].forEach(function (key) {
        var line = $('[data-live-line="' + key + '"]', liveBox), end = $('[data-live-end="' + key + '"]', liveBox);
        var shown = pts.filter(function (p) { return p[key] != null && now - p.at <= SPAN; });
        line.setAttribute("points", shown.map(function (p) { return xOf(p.at, now).toFixed(1) + "," + yOf(p[key]).toFixed(1); }).join(" "));
        var last = shown[shown.length - 1];
        end.hidden = !last;
        if (last) { $("span", end).textContent = Math.round(last[key]) + " %"; ends.push({ el: end, y: yOf(last[key]) }); }
      });
      ends.sort(function (a, b) { return a.y - b.y; });
      for (var i = 1; i < ends.length; i++) if (ends[i].y - ends[i - 1].y < 15) ends[i].y = ends[i - 1].y + 15;   // jamais superposées
      ends.forEach(function (e) { e.el.style.top = (e.y - 8) + "px"; });
    };
    var tile = function (key, html) { var el = $('[data-live-v="' + key + '"]'); if (el) el.innerHTML = html; };
    var tiles = function (p) {
      if (p.cpu != null) tile("cpu", Math.round(p.cpu) + "<small> %</small>");
      if (p.mem != null) tile("mem", Math.round(p.mem) + "<small> %</small>");
      if (p.net_rx != null) tile("net_rx", "↓ " + human(p.net_rx) + "/s");
      if (p.net_tx != null) tile("net_tx", "↑ " + human(p.net_tx) + "/s " + t("envoyés"));
    };
    var status = function () {
      var last = pts.length ? pts[pts.length - 1].at : 0, fresh = serverNow() - last < 8;
      stateEl.classList.toggle("on", fresh);
      stateEl.classList.toggle("off", !fresh && Date.now() - started > 15000);
      stateEl.textContent = fresh ? t("en direct · toutes les 2 s") : Date.now() - started > 15000
        ? t("le poste ne répond pas en direct (agent antérieur à 2.71) : courbes toutes les 2 min ci-dessous")
        : t("connexion au poste…");
    };
    var visible = function () { return !document.hidden && panel && panel.classList.contains("on"); };
    var tick = function () {
      if (!visible()) { stop(); return; }
      fetch(liveBox.dataset.live + "?since=" + since, { headers: { "X-Requested-With": "fetch" }, credentials: "same-origin" })
        .then(function (r) { if (!r.ok) throw new Error(r.status); return r.json(); })
        .then(function (d) {
          offset = d.now - Date.now() / 1000;
          d.points.forEach(function (p) { pts.push(p); since = p.at; });
          pts = pts.filter(function (p) { return d.now - p.at <= SPAN + 4; });
          if (pts.length) tiles(pts[pts.length - 1]);
          render(); status();
        })
        .catch(function () { status(); });
    };
    var stop = function () {
      if (!timer) return;
      clearInterval(timer[0]); clearInterval(timer[1]); timer = null;
      hold("live", false);
    };
    var start = function () {
      if (timer) return;
      started = Date.now();
      hold("live", true);                          // pas de rechargement de la page pendant le direct
      tick();
      timer = [setInterval(tick, 2000), setInterval(function () { render(); status(); }, 500)];   // défilement continu
    };
    var check = function () { if (visible()) start(); else stop(); };
    document.addEventListener("click", function (e) { if (e.target.closest(".tabs [data-tab]")) setTimeout(check, 0); });
    document.addEventListener("visibilitychange", check);
    setTimeout(check, 0);
    // Survol : réticule et valeurs du relevé le plus proche.
    svg.addEventListener("mousemove", function (e) {
      var box = svg.getBoundingClientRect(), vx = (e.clientX - box.left) / box.width * 1200, now = serverNow();
      var best = null;
      pts.forEach(function (p) { var d = Math.abs(xOf(p.at, now) - vx); if (now - p.at <= SPAN && (!best || d < best.d)) best = { p: p, d: d }; });
      if (!best || best.d > 40) { tip.hidden = true; cross.style.opacity = 0; return; }
      var x = xOf(best.p.at, now);
      cross.setAttribute("x1", x); cross.setAttribute("x2", x); cross.style.opacity = 1;
      var parts = [t("il y a %(s)s s", { s: Math.max(0, Math.round(now - best.p.at)) })];
      if (best.p.cpu != null) parts.push(t("Processeur") + " " + Math.round(best.p.cpu) + " %");
      if (best.p.mem != null) parts.push(t("Mémoire") + " " + Math.round(best.p.mem) + " %");
      if (best.p.net_rx != null) parts.push("↓ " + human(best.p.net_rx) + "/s ↑ " + human(best.p.net_tx) + "/s");
      tip.textContent = parts.join(" · ");
      tip.hidden = false;
      tip.style.left = Math.min(box.width - tip.offsetWidth - 4, Math.max(0, e.clientX - box.left + 12)) + "px";
    });
    svg.addEventListener("mouseleave", function () { tip.hidden = true; cross.style.opacity = 0; });
  })($("[data-live]"));

  /* ---------------------------------------------------------------- avancement d'une opération du serveur */
  // Barre en haut de « Mises à jour du serveur » : étape et pourcentage lus dans le journal de l'opération (toutes
  // les 2 s), durée écoulée chaque seconde. Pendant la mise à jour de loco, le portail redémarre : la barre l'annonce
  // et la page se recharge dès qu'il répond de nouveau.
  if ($("[data-job-progress]")) (function (box) {
    var stepEl = $("[data-op-step]", box), pctEl = $("[data-op-pct]", box), timeEl = $("[data-op-elapsed]", box);
    var noteEl = $("[data-op-note]", box), fill = $("[data-op-fill]", box), bar = $(".op-bar", box);
    var elapsed = Number(timeEl.dataset.elapsed) || 0, failures = 0, done = false, baseNote = noteEl.textContent;
    var duration = function (s) {
      var m = Math.floor(s / 60);
      return m ? t("%(m)s min %(s)s s", { m: m, s: s % 60 }) : t("%(s)s s", { s: s });
    };
    var showTime = function () { timeEl.textContent = duration(elapsed); };
    showTime();
    setInterval(function () { if (!done) { elapsed++; showTime(); } }, 1000);
    var apply = function (p) {
      if (p.elapsed != null) elapsed = p.elapsed;
      stepEl.textContent = p.step || "";
      var known = p.pct != null;
      bar.classList.toggle("indeterminate", !known);
      if (known) { fill.style.width = p.pct + "px"; bar.setAttribute("aria-valuenow", p.pct); pctEl.textContent = p.pct + " %"; }
      else { fill.style.width = ""; bar.removeAttribute("aria-valuenow"); pctEl.textContent = ""; }
    };
    var tick = function () {
      if (done || document.hidden) return;
      fetch(box.dataset.jobProgress, { headers: { "X-Requested-With": "fetch" }, credentials: "same-origin" })
        .then(function (r) { if (!r.ok) throw new Error(r.status); return r.json(); })
        .then(function (d) {
          if (failures) { noteEl.textContent = baseNote; failures = 0; }
          apply(d.progress || {});
          if (d.state !== "queued" && d.state !== "running") {
            done = true;
            setTimeout(function () { window.location.reload(); }, 1200);
          }
        })
        .catch(function () {
          // Portail injoignable : redémarrage de fin d'installation (ou réseau) ; on réessaie sans rien perdre.
          if (++failures === 1) noteEl.textContent = t("Le portail redémarre pour terminer l'installation… reconnexion automatique.");
          bar.classList.add("indeterminate");
        });
    };
    setInterval(tick, 2000);
  })($("[data-job-progress]"));

  var operations = $("[data-operations]");
  if (operations) {
    poll(operations.dataset.operations, 3000, function (d) {
      if (d.signature !== operations.dataset.signature) guardedReload();
    });
  }
  /* ---------------------------------------------------------------- caches (Windows Update, APT, RPM…) */
  // Contenu d'un cache listé en direct : /cache/state renvoie l'index publié par l'agent root.
  // Lire l'index est gratuit (aucune analyse) ; seules l'ouverture, « Actualiser » et une purge demandent une analyse.
  $$("[data-cache]").forEach(function (panel) {
    var area = panel.dataset.cache, csrf = panel.dataset.csrf, canPurge = panel.dataset.canPurge === "1";
    var rows = $("[data-cache-rows]", panel), note = $("[data-cache-state]", panel);
    var sum = $("[data-cache-sum]", panel), bar = $("[data-cache-bar]", panel), filter = $("[data-cache-filter]", panel);
    var more = $("[data-cache-more]", panel), broken = $("[data-cache-incomplete]", panel);
    var current = [], loaded = false, count = 0, shownCount = 0, expanded = false;
    var LIMIT = 5;    // n'afficher que les 5 plus récents, le reste se déplie
    var del = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M4 7h16M10 11v6M14 11v6M6 7l1 12a2 2 0 0 0 2 2h6a2 2 0 0 0 2-2l1-12M9 7V4h6v3"/></svg>';
    // Code renvoyé par l'agent -> libellé « à quoi le fichier correspond » (traduit à l'initialisation).
    var KIND = { "win-update": t("Mise à jour Windows"), "win-defender": t("Définitions Microsoft Defender"),
                 "win-edge": t("Microsoft Edge"), "win-office": t("Microsoft Office"), "win-image": t("Image Windows"),
                 "repo": t("Métadonnées du dépôt"), "flatpak": t("Objet Flatpak") };

    function setNote(msg) { note.textContent = msg; note.hidden = !msg; }

    function row(e) {
      var tr = document.createElement("tr");
      tr.innerHTML = '<td><strong class="cache-name"></strong><span class="sub mono cache-file"></span></td>' +
        '<td class="mono muted hide-sm cache-ctx"></td><td class="num nowrap cache-size"></td>' +
        '<td class="muted nowrap hide-sm cache-at"></td>' +
        (canPurge ? '<td class="right"><button type="button" class="btn icon sm ghost danger" data-cache-del="' + esc(e.id) + '">' + del + '</button></td>' : "");
      var label = KIND[e.kind] || "";
      $(".cache-name", tr).textContent = label || e.name || "—";
      $(".cache-file", tr).textContent = label ? (e.name || "") : "";    // nom de fichier en second, sous le libellé
      $(".cache-ctx", tr).textContent = e.context || "";
      $(".cache-size", tr).textContent = bytes(e.bytes);
      if (e.parts > 1) $(".cache-size", tr).title = t("%(n)s fragments", { n: e.parts });
      $(".cache-at", tr).textContent = e.at || "";
      if (canPurge) { var b = $("[data-cache-del]", tr); b.title = t("Supprimer du cache"); b.setAttribute("aria-label", t("Supprimer du cache")); }
      return tr;
    }

    function render() {
      var q = (filter && filter.value || "").trim().toLowerCase();
      var matches = current.filter(function (e) { return !q || (e.name + " " + e.context).toLowerCase().indexOf(q) >= 0; });
      rows.textContent = "";
      matches.slice(0, expanded ? matches.length : LIMIT).forEach(function (e) { rows.appendChild(row(e)); });
      // Déplié : la liste devient une zone à hauteur bornée (défilement interne) pour garder « Réduire » à portée.
      panel.classList.toggle("expanded", expanded && matches.length > LIMIT);
      if (more) {
        if (matches.length > LIMIT) { more.hidden = false; more.textContent = expanded ? t("Réduire la liste") : t("Afficher les %(n)s autres", { n: matches.length - LIMIT }); }
        else more.hidden = true;
      }
      // Cache vide : l'en-tête du tableau s'efface et la phrase prend la forme d'un état vide (icône, explication).
      panel.classList.toggle("is-empty", loaded && count === 0);
      if (!loaded) setNote(t("Analyse du cache…"));
      else if (count === 0) setNote(t("Le cache est vide : il se remplira au premier téléchargement d’un poste branché sur loco."));
      else if (matches.length === 0) setNote(t("Aucun fichier ne correspond."));
      else if (shownCount < count) setNote(t("Les %(n)s objets les plus récents ; le reste du cache n'est pas listé.", { n: shownCount }));
      else setNote("");
    }

    function apply(d) {
      var info = d && d[area];
      if (!info || !info.present) {
        loaded = true; current = []; count = 0; if (sum) sum.hidden = true; if (bar) bar.hidden = true;
        panel.classList.add("is-empty");
        setNote(info ? t("Le cache est vide : il se remplira au premier téléchargement d’un poste branché sur loco.") : t("Cache indisponible."));
        return;
      }
      loaded = true; current = info.entries || []; count = info.count || 0; shownCount = info.shown || current.length;
      if (sum) { sum.hidden = false; sum.textContent = count + " " + (count === 1 ? t("fichier") : t("fichiers")) + " · " + bytes(info.bytes || 0); }
      if (bar) bar.hidden = count === 0;
      // Objets dont il manque des tranches : le poste qui les reprend casse son téléchargement, ils valent d'être jetés.
      if (broken) {
        broken.hidden = !info.incomplete;
        broken.textContent = info.incomplete === 1 ? t("Jeter 1 objet incomplet") : t("Jeter les %(n)s objets incomplets", { n: info.incomplete });
      }
      render();
    }

    function load(scan) {
      fetch("/cache/state?areas=" + area + (scan ? "&scan=1" : ""), { headers: { "X-Requested-With": "fetch" }, credentials: "same-origin" })
        .then(function (r) { return r.json(); }).then(apply).catch(function () {});
    }

    function purge(body, title, text, ok) {
      confirmDialog(title, text, ok).then(function (yes) {
        if (!yes) return;
        var data = new FormData(); data.set("csrf", csrf); data.set("area", area);
        Object.keys(body).forEach(function (k) { data.set(k, body[k]); });
        fetch("/cache/purge", { method: "POST", body: data, headers: { "X-Requested-With": "fetch" }, credentials: "same-origin" })
          // Échec : on montre la raison donnée par le serveur (jeton périmé, droit manquant) plutôt qu'un message vague.
          .then(function (r) { return r.json().catch(function () { return {}; }).then(function (j) { if (!r.ok) throw new Error(j.error || r.status); return j; }); })
          .then(function () { setNote(t("Analyse du cache…")); [500, 1600, 3000].forEach(function (ms) { setTimeout(function () { load(false); }, ms); }); })
          .catch(function (e) { toast(t("La purge du cache a échoué.") + (e && e.message ? " " + e.message : ""), "error"); });
      });
    }

    if (filter) filter.addEventListener("input", function () { expanded = false; render(); });
    if (more) more.addEventListener("click", function () { expanded = !expanded; render(); });
    var refresh = $("[data-cache-refresh]", panel);
    if (refresh) refresh.addEventListener("click", function () { if (loaded) setNote(t("Analyse du cache…")); load(true); [1500, 3000].forEach(function (ms) { setTimeout(function () { load(false); }, ms); }); });
    if (canPurge) panel.addEventListener("click", function (e) {
      var d = e.target.closest("[data-cache-del]");
      if (d) { purge({ id: d.dataset.cacheDel }, t("Supprimer ce fichier du cache ?"), t("Il repart du serveur d'origine à la prochaine demande d'un poste. Rien n'est perdu côté postes."), t("Supprimer")); return; }
      if (e.target.closest("[data-cache-clear]")) { purge({ all: "1" }, t("Vider tout le cache ?"), t("Tous les fichiers en cache sont supprimés. Ils seront retéléchargés à la demande ; rien n'est perdu côté postes."), t("Vider le cache")); return; }
      if (e.target.closest("[data-cache-incomplete]")) purge({ incomplete: "1" }, t("Jeter les objets incomplets ?"), t("Le cache n'a qu'une partie de ces fichiers : un poste qui les reprend plus tard casse son téléchargement. Ils repartiront entiers à la prochaine demande."), t("Jeter"));
    });

    load(true);
    [1300, 2800, 5000].forEach(function (ms) { setTimeout(function () { load(false); }, ms); });
    poll("/cache/state?areas=" + area, 10000, apply);
  });

  /* ---------------------------------------------------------------- composeur d'enrôlement */
  // On coche ce que le poste reçoit (gestion / dépôt / cache) ; la commande à lancer est générée en direct.
  $$("[data-composer]").forEach(function (box) {
    var os = box.dataset.composer;
    var out = $("[data-composer-out]", box);
    var all = $("[data-cap-all]", box);
    var caps = $$("[data-cap]", box).filter(function (c) { return c.dataset.cap !== "first"; });
    var first = $('[data-cap="first"]', box);
    function on(id) { var c = $('[data-cap="' + id + '"]', box); return !!(c && c.checked); }

    function steps() {
      var s = [];
      if (os === "windows") {
        if (on("manage")) s.push({ label: t("Installer l'agent"), cmd: box.dataset.agent, prompt: "PS>" });
        if (on("wu")) s.push({ label: t("Rediriger Windows Update"), cmd: box.dataset.wu, prompt: "PS>" });
        return s;
      }
      var m = on("manage"), r = on("repo"), c = on("cache"), fst = first && first.checked && box.dataset.http;
      if (m && r && c && box.dataset.full) {    // paquet complet : agent + dépôt + cache en une commande
        s.push({ label: t("Agent, dépôt et cache"), cmd: fst && box.dataset.fullHttp ? box.dataset.fullHttp : box.dataset.full });
        return s;
      }
      if (m) s.push({ label: t("Installer l'agent"), cmd: fst && box.dataset.agentHttp ? box.dataset.agentHttp : box.dataset.agent });
      if (r || c) {
        var fl = [];
        if (r && !c) fl.push("--no-proxy");
        if (c && !r) fl.push("--cache-only");
        if (fst) fl.push("--trust-ca");
        var host = fst ? box.dataset.http : box.dataset.base;
        s.push({ label: r && c ? t("Dépôt et cache") : (r ? t("Dépôt loco") : t("Cache des mises à jour")),
                 cmd: "curl -fsSL " + host + box.dataset.setupPath + " | sudo sh" + (fl.length ? " -s -- " + fl.join(" ") : "") });
      }
      return s;
    }

    function dim() {    // griser la ligne dont l'interrupteur est éteint (comme la page Fonctionnalités)
      $$(".feature-row", box).forEach(function (row) {
        var input = $("input[type=checkbox]", row);
        if (input) row.classList.toggle("off", !input.checked);
      });
    }

    function render() {
      dim();
      var s = steps();
      out.textContent = "";
      if (!s.length) {
        var p = document.createElement("p"); p.className = "hint"; p.textContent = t("Cochez au moins une option.");
        out.appendChild(p); return;
      }
      s.forEach(function (step, i) {
        if (s.length > 1) {
          var lab = document.createElement("span"); lab.className = "cmd-label";
          lab.textContent = (i + 1) + ". " + step.label; out.appendChild(lab);
        }
        var div = document.createElement("div"); div.className = "cmd";
        var code = document.createElement("code"); code.setAttribute("data-prompt", step.prompt || "#"); code.textContent = step.cmd;
        var btn = document.createElement("button"); btn.type = "button"; btn.className = "copy"; btn.textContent = t("Copier");
        div.appendChild(code); div.appendChild(btn); out.appendChild(div);
      });
    }

    function syncAll() { if (all) all.checked = caps.every(function (c) { return c.checked; }); }
    box.addEventListener("change", function (e) {
      if (e.target === all) caps.forEach(function (c) { c.checked = all.checked; });
      else if (e.target.dataset.cap && e.target.dataset.cap !== "first") syncAll();
      render();
    });
    syncAll(); render();
  });

  /* Liste des paquets d'une mise à jour, réécrite en direct (installés, en cours, en échec) — cf. macro pkg_progress. */
  function renderPkg(id, items, counts) {
    var box = document.querySelector('[data-pkg="' + id + '"]');
    if (!box || !items || !items.length) return;
    box.hidden = false;
    var c = $(".pkg-counts", box);
    if (c && counts) {
      c.textContent = "";
      [["ok", counts.ok, counts.ok > 1 ? t("%(n)s installés", { n: counts.ok }) : t("%(n)s installé", { n: counts.ok })],
       ["err", counts.failed, t("%(n)s en échec", { n: counts.failed })],
       ["run", counts.running, t("%(n)s en cours", { n: counts.running })]].forEach(function (part) {
        if (!part[1]) return;
        var chip = document.createElement("span");
        chip.className = "pkg-c " + part[0];
        chip.textContent = part[2];
        c.appendChild(chip);
      });
    }
    var ul = $(".pkg-items", box);
    if (ul) {
      ul.textContent = "";
      items.forEach(function (it) {
        var li = document.createElement("li");
        li.className = "pkg-" + it.state;
        li.textContent = it.name;
        ul.appendChild(li);
      });
    }
  }

  /* Listes de paquets dépliées ou repliées à la main : gardées quand la page se recharge pendant une vague de mises à jour. */
  (function () {
    var folded = {};
    try { folded = JSON.parse(sessionStorage.getItem("loco-pkg") || "{}"); } catch (e) { folded = {}; }
    $$(".pkg-progress[data-pkg]").forEach(function (d) { if (d.dataset.pkg in folded) d.open = folded[d.dataset.pkg]; });
    document.addEventListener("toggle", function (e) {
      var d = e.target;
      if (!d.matches || !d.matches(".pkg-progress[data-pkg]")) return;
      folded[d.dataset.pkg] = d.open;
      try { sessionStorage.setItem("loco-pkg", JSON.stringify(folded)); } catch (err) { /* stockage indisponible */ }
    }, true);
  })();

  /* ------------------------------------------- liste à cocher (Wazuh) : tout cocher, compteur, bouton actif */
  $$("[data-pick-form]").forEach(function (form) {
    var boxes = function () { return $$("input[data-pick]:not(:disabled)", form); };
    // Deux cases « tout cocher » : l'en-tête du tableau, et la barre du bas sur téléphone (tableau en cartes, sans en-tête).
    var alls = $$("[data-pick-all]", form), btn = $("[data-pick-submit]", form), count = $("[data-pick-count]", form);
    var sync = function () {
      var list = boxes(), n = list.filter(function (b) { return b.checked; }).length;
      if (count) count.textContent = n;
      if (btn) btn.disabled = !n;
      alls.forEach(function (all) { all.checked = n > 0 && n === list.length; all.indeterminate = n > 0 && n < list.length; });
    };
    form.addEventListener("change", function (e) {
      if (alls.indexOf(e.target) >= 0) boxes().forEach(function (b) { b.checked = e.target.checked; });
      sync();
    });
    sync();
    afterRefresh.push(function (zone) { if (form.contains(zone)) sync(); });   // lignes remplacées en place
  });

  /* ------------------------------------------- Sauvegardes › Proxmox : machines cochées */
  (function () {
    var sync = function (form) {
      var boxes = $$("input[name=vmid]:not(:disabled)", form), n = boxes.filter(function (b) { return b.checked; }).length;
      var all = $("[data-check-all]", form);
      $$("[data-pick-count]", form).forEach(function (c) { c.textContent = n; });
      $$("[data-pick-submit]", form).forEach(function (b) { b.disabled = !n; });
      if (all) { all.checked = n > 0 && n === boxes.length; all.indeterminate = n > 0 && n < boxes.length; }
    };
    document.addEventListener("change", function (e) {
      var form = e.target.closest && e.target.closest("[data-pick]");
      if (!form) return;
      if (e.target.matches("[data-check-all]")) $$("input[name=vmid]:not(:disabled)", form).forEach(function (b) { b.checked = e.target.checked; });
      sync(form);
    });
    $$("[data-pick]").forEach(sync);
    afterRefresh.push(function (zone) { $$("[data-pick]", zone).forEach(sync); });
  })();

  /* ------------------------------------------- mises à jour d'un poste : sélection et avancement en direct */
  (function () {
    // Écoute déléguée : l'onglet des mises à jour peut être remplacé par l'actualisation en place.
    var sync = function () {
      var form = $("[data-update-select]");
      if (!form) { hold("updates", false); return; }
      var list = $$("input[name=only], input[name=only_flatpak], input[name=only_software]", form), n = list.filter(function (b) { return b.checked; }).length;
      var all = $("[data-check-all]", form), btn = $("[data-select-submit]", form), count = $("[data-select-count]", form);
      if (count) count.textContent = n;
      if (btn) btn.disabled = !n;
      if (all) { all.checked = n > 0 && n === list.length; all.indeterminate = n > 0 && n < list.length; }
      // Choix en cours : pas d'actualisation automatique de la fiche (elle effacerait les cases cochées).
      hold("updates", n > 0);
    };
    document.addEventListener("change", function (e) {
      var form = e.target.closest && e.target.closest("[data-update-select]");
      if (!form) return;
      if (e.target.matches("[data-check-all]")) $$("input[name=only], input[name=only_flatpak], input[name=only_software]", form).forEach(function (b) { b.checked = e.target.checked; });
      sync();
    });
    sync();
    afterRefresh.push(sync);
    // Avancement des actions en cours, toutes les 2 s. Une action finie ou nouvelle : la fiche s'actualise (en place si
    // elle le sait), sans rien couper sous les doigts ; la liste des actions est relue à chaque fois (elle a pu être remplacée).
    var running = false, seen = [];
    var step = function () {
      var list = $("[data-progress]");
      if (!list || !$("[data-cmd]", list)) { running = false; return; }
      timedFetch(list.dataset.progress, { credentials: "same-origin", headers: { "X-Requested-With": "fetch" } })
        .then(function (r) { return r.ok ? r.json() : null; })
        .then(function (d) {
          if (!d) return setTimeout(step, 5000);
          var current = $("[data-progress]");
          if (!current || !d.commands.length || d.commands.some(function (c) { return !$('[data-cmd="' + c.id + '"]', current); })) {
            requestRefresh();
            return setTimeout(step, 2000);
          }
          var rows = {};
          $$("[data-update-row]").forEach(function (tr) { if (tr.dataset.updateRow) rows[tr.dataset.updateRow] = tr; });
          d.commands.forEach(function (c) {
            var item = $('[data-cmd="' + c.id + '"]', current);
            if (!item) return;
            var label = $("[data-cmd-label]", item), bar = $("[data-cmd-bar]", item);
            if (c.label && label) label.textContent = c.label.charAt(0).toLowerCase() + c.label.slice(1);
            if (bar && c.state === "running") bar.setAttribute("width", Math.max(1, c.percent || 0));
            renderPkg(c.id, c.items, c.counts);
            if (c.app && rows[c.app]) {
              if (seen.indexOf(c.app) < 0) seen.push(c.app);
              seen.forEach(function (name) {
                if (!rows[name]) return;
                rows[name].classList.toggle("upd-now", name === c.app);
                rows[name].classList.toggle("upd-done", name !== c.app);
              });
            }
          });
          setTimeout(step, 2000);
        })
        .catch(function () { setTimeout(step, 5000); });
    };
    var start = function () {
      if (running || !$("[data-progress] [data-cmd]")) return;
      running = true;
      setTimeout(step, 1000);
    };
    start();
    afterRefresh.push(start);
  })();

  /* Déroulé global des mises à jour du parc : barres et paquets en direct ; rechargement quand l'ensemble change.
     Toutes les 2 s tant qu'une mise à jour tourne, sinon toutes les 10 s. */
  (function (feed) {
    if (!feed) return;
    var step = function () {
      timedFetch(feed.dataset.updates, { credentials: "same-origin", headers: { "X-Requested-With": "fetch" } })
        .then(function (r) { return r.ok ? r.json() : null; })
        .then(function (d) {
          if (!d) return setTimeout(step, 10000);
          if (d.signature !== feed.dataset.signature) {
            if (guardedReload()) return;
            return setTimeout(step, 2000);         // la personne agit sur la page : nouvel essai au relevé suivant
          }
          d.running.forEach(function (c) {
            var item = $('[data-cmd="' + c.id + '"]', feed);
            if (!item) return;
            var label = $("[data-cmd-label]", item), bar = $("[data-cmd-bar]", item), pct = $("[data-cmd-pct]", item);
            if (c.label && label) label.textContent = c.label;
            if (bar && c.percent) bar.setAttribute("width", c.percent);
            if (pct && c.percent) pct.textContent = c.percent + " %";
            renderPkg(c.id, c.items, c.counts);
          });
          setTimeout(step, d.running.length ? 2000 : 10000);
        })
        .catch(function () { setTimeout(step, 10000); });
    };
    setTimeout(step, 2000);
  })($("[data-updates-feed]"));

  // Home Assistant : la fin de son journal, lue à l'ouverture du volet puis à la demande.
  $$("[data-hass-log]").forEach(function (box) {
    var out = $("[data-hass-log-text]", box), busy = false;
    var read = function () {
      if (busy) return;
      busy = true;
      out.textContent = t("Lecture du journal…");
      fetch(box.dataset.hassLog, { credentials: "same-origin", headers: { "X-Requested-With": "fetch" } })
        .then(function (r) { if (!r.ok) throw new Error(r.status); return r.json(); })
        .then(function (d) { out.textContent = d.log || t("Journal vide."); out.scrollTop = out.scrollHeight; })
        .catch(function () { out.textContent = t("Le journal n'a pas pu être lu."); })
        .then(function () { busy = false; });
    };
    box.addEventListener("toggle", function () { if (box.open) read(); });
    $("[data-hass-log-reload]", box).addEventListener("click", read);
  });

  /* ---------------------------------------------------------------- heures relatives qui avancent seules */
  // « vu il y a 3 min » (data-ago : l'instant, en secondes) recalculé dans le navigateur avec l'heure du serveur (data-now
  // de la page, puis celle de chaque actualisation) : il avance sans refaire la page. Même règle que fleet.ago_text ; au-delà
  // d'un jour, la date écrite par le serveur reste. data-ago-dev : le poste, dont le relevé apporte le dernier contact.
  var clockSkew = (function () { var n = Number(document.body.dataset.now); return n ? n - Date.now() / 1000 : 0; })();
  function agoText(at) {
    var minutes = Math.floor((Date.now() / 1000 + clockSkew - at) / 60);
    if (minutes < 1) return t("à l'instant");
    if (minutes < 60) return t("il y a %(n)s min", { n: minutes });
    if (minutes < 24 * 60) return t("il y a %(n)s h", { n: Math.floor(minutes / 60) });
    return null;
  }
  function tickAgo(root) {
    $$("[data-ago]", root).forEach(function (el) {
      var text = agoText(Number(el.dataset.ago));
      if (text === null) return;
      text = (el.dataset.agoPattern || "%(seen)s").replace("%(seen)s", text);
      if (el.textContent !== text) el.textContent = text;
    });
  }
  if ($("[data-ago]")) tickAgo(document);
  setInterval(function () { if (!document.hidden && $("[data-ago]")) tickAgo(document); }, 20000);
  document.addEventListener("visibilitychange", function () { if (!document.hidden) tickAgo(document); });
  window.addEventListener("pageshow", function (e) { if (e.persisted) tickAgo(document); });
  afterRefresh.push(tickAgo);

  /* ---------------------------------------------------------------- fusion fine du DOM */
  // Une zone prend sa nouvelle version sans être recréée : les éléments qui n'ont pas changé restent tels quels (focus,
  // défilement, animations en cours, écouteurs), seules les différences sont appliquées. Les lignes sont reconnues par une
  // clé (id, data-key, lien du poste, case à cocher…) plutôt que par leur rang : une ligne qui arrive en haut ne fait pas
  // passer l'état d'une ligne (case cochée, volet ouvert) à sa voisine. [data-morph-keep] : laissé tel quel.
  var KEY_ATTRS = ["data-key", "data-cmd", "data-refresh", "data-tab", "data-panel", "data-update-row", "data-pkg", "data-slug"];
  function morphKey(el) {
    if (el.nodeType !== 1) return "";
    if (el.id) return "#" + el.id;
    for (var i = 0; i < KEY_ATTRS.length; i++) {
      var k = el.getAttribute(KEY_ATTRS[i]);
      if (k) return el.tagName + "|" + KEY_ATTRS[i] + "=" + k;
    }
    if (el.tagName === "TR") {
      // Ligne sans clé propre : celle de son lien de poste, de sa case à cocher, ou d'un élément à clé qu'elle contient.
      var a = el.querySelector("a.host, a.strong-link");
      if (a) return "TR@" + a.getAttribute("href");
      var box = el.querySelector("input[type=checkbox][name][value]");
      if (box) return "TR=" + box.name + "=" + box.value;
      var inner = el.querySelector("[data-key], [data-cmd], [data-pkg]");
      if (inner) return "TR~" + (inner.getAttribute("data-key") || inner.getAttribute("data-cmd") || inner.getAttribute("data-pkg"));
    } else if (el.tagName === "INPUT" && (el.type === "checkbox" || el.type === "radio") && el.name) {
      return "IN=" + el.name + "=" + el.value;
    }
    return "";
  }
  // Ce que la page tient elle-même et qu'une nouvelle version venue du serveur ne défait pas : onglet affiché, pastille
  // choisie, volet ouvert ou fermé par la personne, fenêtre ouverte, jauges posées par le script, envoi en cours.
  var KEEP_CLASSES = ["loading", "upd-now", "upd-done"];
  function syncAttrs(from, to) {
    var keep = { "data-user-toggled": 1 }, i, name;
    if (from.tagName === "DIALOG" || (from.tagName === "DETAILS" && (from.hasAttribute("data-user-toggled") ||
        from.classList.contains("menu") || from.classList.contains("row-menu")))) keep.open = 1;
    if (from.hasAttribute("data-tab")) keep["aria-selected"] = 1;
    if (from.hasAttribute("data-chip")) keep["aria-pressed"] = 1;
    if (from.hasAttribute("data-width") || from.hasAttribute("data-bind")) keep.style = 1;
    if (from.hasAttribute("data-cmd-bar")) keep.width = 1;
    for (i = from.attributes.length - 1; i >= 0; i--) {
      name = from.attributes[i].name;
      if (name !== "class" && !keep[name] && !to.hasAttribute(name)) from.removeAttribute(name);
    }
    for (i = 0; i < to.attributes.length; i++) {
      name = to.attributes[i].name;
      if (name === "class" || keep[name]) continue;
      if (from.getAttribute(name) !== to.attributes[i].value) from.setAttribute(name, to.attributes[i].value);
    }
    var list = (to.getAttribute("class") || "").split(/\s+/).filter(Boolean), sticky = KEEP_CLASSES;
    if (from.classList.contains("tab-panel") || from.hasAttribute("data-chip")) {
      list = list.filter(function (c) { return c !== "on"; });
      sticky = sticky.concat("on");
    }
    sticky.forEach(function (c) { if (from.classList.contains(c) && list.indexOf(c) < 0) list.push(c); });
    var cls = list.join(" ");
    if ((from.getAttribute("class") || "") !== cls) { if (cls) from.setAttribute("class", cls); else from.removeAttribute("class"); }
  }
  function sameNode(a, b) {
    return a.nodeType === b.nodeType && (a.nodeType !== 1 || (a.tagName === b.tagName && (a.tagName !== "INPUT" || a.type === b.type)));
  }
  function morphChildren(from, to) {
    var keyOf = new Map(), byKey = new Map(), wanted = new Set(), c, k;
    for (c = from.firstChild; c; c = c.nextSibling) {
      k = morphKey(c);
      keyOf.set(c, k);
      if (k && !byKey.has(k)) byKey.set(k, c);
    }
    for (c = to.firstChild; c; c = c.nextSibling) { k = morphKey(c); if (k) wanted.add(k); }
    var kept = function (n) { return n.nodeType === 1 && n.hasAttribute("data-morph-keep"); };
    var cur = from.firstChild;
    for (var next = to.firstChild; next; next = next.nextSibling) {
      // Élément à clé qui n'existe plus : retiré tout de suite, pour que les suivants se retrouvent à leur rang.
      while (cur && keyOf.get(cur) && !wanted.has(keyOf.get(cur)) && !kept(cur)) { var dead = cur; cur = cur.nextSibling; from.removeChild(dead); }
      var key = morphKey(next), match = null;
      if (key) {
        match = byKey.get(key) || null;
        if (match) byKey.delete(key);
      } else if (cur && !keyOf.get(cur) && sameNode(cur, next)) {
        match = cur;
      }
      if (match) {
        if (match === cur) cur = cur.nextSibling; else from.insertBefore(match, cur);
        morphNode(match, next);
      } else {
        from.insertBefore(document.importNode(next, true), cur);
      }
    }
    while (cur) { var gone = cur; cur = cur.nextSibling; if (!kept(gone)) from.removeChild(gone); }
  }
  function morphNode(from, to) {
    if (from.nodeType !== 1) { if (from.nodeValue !== to.nodeValue) from.nodeValue = to.nodeValue; return; }
    if (from.hasAttribute("data-morph-keep")) return;
    syncAttrs(from, to);
    morphChildren(from, to);
  }

  /* ---------------------------------------------------------------- actualisation en direct */
  // Une page [data-poll] relève sa signature, ou la reçoit du serveur dès qu'elle change (canal /live/ws) ; quand elle
  // change, seules ses zones [data-refresh] sont redemandées (le serveur n'envoie qu'elles, en JSON) et fusionnées en place :
  // ni page blanche, ni retour en haut, ni menu refermé. Une zone où la personne agit (saisie, cases cochées, texte
  // sélectionné, menu ouvert) attend qu'elle ait fini, signalée par la pastille « Actualisation en pause » ; les autres
  // suivent. Une page sans zone, ou dont les zones ont changé (une apparaît ou disparaît), se recharge quand rien ne la
  // retient. Une erreur passagère (portail qui redémarre, réseau) ne recharge jamais la page sur une page d'erreur.
  (function (live) {
    if (!live) return;
    var kind = live.dataset.pollKind || (live.dataset.signature !== undefined ? "reload" : "");
    if (kind === "apps" && !$('tr[data-status="downloading"]')) return;
    var url = live.dataset.refreshUrl || live.dataset.poll;
    var zonesNow = function () { return $$("[data-refresh]"); };
    var zoneNamed = function (name) { return $('[data-refresh="' + name + '"]'); };
    var lazy = function (z) { return z.dataset.refresh.indexOf("lazy-") === 0; };
    var shown = function (z) { var p = z.closest("[data-panel]"); return !p || p.classList.contains("on"); };
    var busy = function (z) { return userBusy(z); };

    // Pastille « Actualisation en pause » : des zones (ou un rechargement) attendent ; elles suivent dès que la personne a
    // fini, ou tout de suite par « Mettre à jour ».
    var deferred = {}, reloadWanted = false, pill = null, retry = null;
    var paused = function () {
      var waiting = reloadWanted || Object.keys(deferred).length > 0;
      if (waiting && !pill) {
        pill = document.createElement("div");
        pill.className = "live-paused";
        pill.setAttribute("role", "status");
        pill.title = t("La page a changé : la partie où vous agissez (saisie, sélection, menu ouvert, cases cochées) attend que vous ayez fini.");
        var dot = document.createElement("span"), text = document.createElement("span"), go = document.createElement("button");
        dot.className = "st warn"; dot.setAttribute("aria-hidden", "true");
        text.textContent = t("Actualisation en pause");
        go.type = "button"; go.className = "linkbtn"; go.textContent = t("Mettre à jour");
        go.addEventListener("click", function () {
          if (reloadWanted) { hardReload(); return; }
          var names = Object.keys(deferred);
          deferred = {};
          paused();
          request(names, true);
        });
        pill.appendChild(dot); pill.appendChild(text); pill.appendChild(go);
        document.body.appendChild(pill);
      } else if (!waiting && pill) {
        pill.remove();
        pill = null;
      }
      if (waiting && !retry) {
        retry = setInterval(function () {
          if (reloadWanted) { guardedReload(); return; }
          var free = Object.keys(deferred).filter(function (n) { var z = zoneNamed(n); return !z || !busy(z); });
          if (!free.length) return;
          free.forEach(function (n) { delete deferred[n]; });
          paused();
          request(free);
        }, 1500);
      } else if (!waiting && retry) {
        clearInterval(retry);
        retry = null;
      }
    };
    var reloadLater = function (forced) {
      if (forced) { hardReload(); return; }
      if (!guardedReload()) { reloadWanted = true; paused(); }
    };

    // Lignes nouvelles ou modifiées : éclairées un instant. Ce qui fait l'état d'une ligne : son texte et ses voyants, sans ce
    // qui bouge à chaque contact ([data-quiet] : heure du dernier contact, jauges).
    // Même clé que pour la fusion : plusieurs conteneurs LXC peuvent pointer vers le même nœud Proxmox.
    var rowKey = function (row) { return $("a.host, a.strong-link", row) ? morphKey(row) : ""; };
    var shape = function (row) {
      var copy = row.cloneNode(true);
      $$("[data-quiet]", copy).forEach(function (q) { q.parentNode.removeChild(q); });
      // syncAttrs normalise les espaces (notamment « st » suivi d'un espace pour un voyant gris).
      var lights = $$(".st", copy).map(function (s) { return Array.from(s.classList).sort().join(" "); });
      return copy.textContent.replace(/\s+/g, " ") + "|" + lights.join(",");
    };
    var put = function (name, html, forced) {
      var z = zoneNamed(name);
      if (!z) return;
      if (!forced && busy(z)) { deferred[name] = 1; return; }
      delete deferred[name];
      var tpl = document.createElement("template");
      tpl.innerHTML = html;
      var next = tpl.content.firstElementChild;
      if (!next) return;
      var before = {};
      $$("tr", z).forEach(function (row) { var k = rowKey(row); if (k) before[k] = shape(row); });
      if (next.tagName !== z.tagName) {
        var fresh = document.importNode(next, true);
        z.parentNode.replaceChild(fresh, z);
        z = fresh;
      } else {
        syncAttrs(z, next);
        morphChildren(z, next);
      }
      afterRefresh.forEach(function (fn) { fn(z); });
      var lit = $$("tr", z).filter(function (row) { var k = rowKey(row); return k && before[k] !== shape(row); });
      if (lit.length) {
        lit.forEach(function (row) { row.classList.remove("changed"); });
        void z.offsetWidth;                          // l'animation repart même sur une ligne déjà éclairée
        lit.forEach(function (row) { row.classList.add("changed"); });
      }
    };

    // Zones redemandées : toutes (only = null), sauf les onglets lourds fermés, relus à leur ouverture ; ou celles nommées.
    // forced : la personne vient d'agir, ou le demande — rien n'attend.
    var inflight = false, queued = null, latest = null, again = null, backoff = 5000;
    var request = function (only, forced) {
      if (!zonesNow().length) { reloadLater(forced); return; }
      if (inflight) {
        queued = queued || { all: false, names: {}, forced: false };
        if (only) only.forEach(function (n) { queued.names[n] = 1; }); else queued.all = true;
        queued.forced = queued.forced || !!forced;
        return;
      }
      var list = only ? only.map(zoneNamed).filter(Boolean) : zonesNow().filter(function (z) {
        if (!lazy(z) || shown(z)) return true;
        if (!z.hasAttribute("data-lazy")) z.dataset.stale = "1";
        return false;
      });
      if (!list.length) return;
      var names = list.map(function (z) { return z.dataset.refresh; }).filter(function (n, i, all) { return all.indexOf(n) === i; });
      inflight = true;
      timedFetch(url, { credentials: "same-origin", headers: { "X-Requested-With": "refresh", "X-Loco-Zones": names.join(",") } }, 30000)
        .then(function (r) {
          if (r.redirected) throw new Error("reload");             // session finie : la page de connexion
          if (!r.ok) throw new Error("later");
          return r.json().catch(function () { throw new Error("reload"); });   // portail d'une autre version
        })
        .then(function (d) {
          if (d.now) clockSkew = d.now - Date.now() / 1000;
          var here = zonesNow().map(function (z) { return z.dataset.refresh; }).join(",");
          if (!d.names || d.names.join(",") !== here) throw new Error("reload");   // une zone apparaît ou disparaît
          names.forEach(function (n) { if (typeof d.zones[n] === "string") put(n, d.zones[n], forced); });
          if (!only && d.signature) live.dataset.signature = d.signature;
          reloadWanted = false;
          backoff = 5000;
          paused();
        })
        .catch(function (e) {
          if (e && e.message === "reload") { reloadLater(forced); return; }
          // Erreur passagère (portail qui redémarre, réseau) : nouvel essai bientôt, de plus en plus espacé, tant que la
          // page n'a pas rattrapé le dernier état annoncé par le serveur (il ne le redira pas s'il ne change plus).
          clearTimeout(again);
          again = setTimeout(function () { if (latest && latest !== live.dataset.signature) request(null); }, backoff);
          backoff = Math.min(backoff * 2, 30000);
        })
        .then(function () {
          inflight = false;
          if (queued) { var q = queued; queued = null; request(q.all ? null : Object.keys(q.names), q.forced); }
        });
    };
    if (zonesNow().length) {
      requestRefresh = function () { request(null); return true; };
      refreshInPlace = function () { request(null, true); };
    }

    // Signature relevée ou poussée : zones redemandées si elle a changé ; dernier contact des postes (« vu il y a ») tenu à
    // jour au passage, sans rien redemander.
    var check = function (d) {
      if (!d) return;
      if (d.now) clockSkew = d.now - Date.now() / 1000;
      if (d.seen) {
        $$("[data-ago-dev]").forEach(function (el) { var at = d.seen[el.dataset.agoDev]; if (at) el.dataset.ago = at; });
        tickAgo(document);
      }
      if (d.signature) latest = d.signature;
      if (d.signature && d.signature !== live.dataset.signature) request(null);
    };
    var handler = { status: function (d) { bind(d); check(d); }, wu: function (d) { bind(d); renderWuLog(d); }, apps: renderApps, job: renderJob,
                    reload: check }[kind];
    if (!handler) return;
    // Le serveur prévient (canal ouvert et vivant) : le relevé n'est plus qu'un filet de sécurité, espacé.
    var every = Number(live.dataset.pollEvery) || 10000, pushed = false;
    var tick = poll(live.dataset.poll, function () { return pushed && kind === "reload" ? Math.max(every, 60000) : every; }, handler);
    if (kind === "apps" || kind === "job") tick();
    if (kind === "job") { var log = $("#job-log"); log.scrollTop = log.scrollHeight; }

    // Canal poussé : la page dit quelle adresse elle relève, le serveur écrit {"signature", "seen"} dès que ça change. Canal
    // refusé (relais coupé, nginx d'avant 2.222) ou coupé (portail qui redémarre) : la page relève seule, à son rythme
    // normal, et retente de plus en plus loin. Onglet caché : canal fermé (le serveur ne relit plus la page pour rien, et
    // la fiche d'un poste ne garde pas son agent en éveil) ; rouvert à son retour, qui rapporte l'état du moment.
    var wait = 2000, socket = null, later = null;
    var connect = function () {
      clearTimeout(later);
      if (socket || document.hidden || !window.WebSocket || (kind !== "reload" && kind !== "status")) return;
      var ws, beat = null, opened = false;
      try { ws = new WebSocket(location.origin.replace(/^http/, "ws") + "/live/ws"); } catch (e) { return; }
      socket = ws;
      ws.onopen = function () {
        opened = true;
        ws.send(JSON.stringify({ watch: live.dataset.poll }));
        beat = setInterval(function () { if (ws.readyState === 1) ws.send("{}"); }, 25000);
      };
      ws.onmessage = function (e) {
        var d;
        try { d = JSON.parse(e.data); } catch (err) { return; }
        pushed = true;
        wait = 2000;
        check(d);
      };
      ws.onclose = function () {
        clearInterval(beat);
        if (socket === ws) { socket = null; pushed = false; }
        if (ws.dropped) return;
        later = setTimeout(connect, wait);
        wait = Math.min(wait * 2, opened ? 60000 : 600000);
      };
    };
    var drop = function () { if (socket) { socket.dropped = true; socket.close(); socket = null; pushed = false; } };
    document.addEventListener("visibilitychange", function () { if (document.hidden) drop(); else connect(); });
    window.addEventListener("pagehide", drop);
    connect();
    // Page rendue par le bouton Précédent ou Suivant (gardée en mémoire par le navigateur) : son contenu date de son
    // départ, et un redémarrage ou une mise à jour finis entre-temps y paraîtraient encore en cours. Elle se met à jour
    // tout de suite, zones redemandées et canal rouvert, sans attendre son prochain relevé.
    window.addEventListener("pageshow", function (e) {
      if (!e.persisted) return;
      if (zonesNow().length) request(null);
      connect();
    });

    // Onglets lourds (paquets, logiciels) : envoyés par le serveur à leur ouverture seulement, et relus à leur retour s'ils
    // ont changé entre-temps.
    var openLazy = function () {
      var names = zonesNow().filter(function (z) { return lazy(z) && shown(z) && (z.hasAttribute("data-lazy") || z.dataset.stale); })
                            .map(function (z) { return z.dataset.refresh; });
      if (names.length) request(names, true);
    };
    document.addEventListener("click", function (e) { if (e.target.closest && e.target.closest(".tabs [data-tab]")) setTimeout(openLazy, 0); });
    openLazy();
  })($("[data-poll]"));

  /* PWA : enregistre le service worker (installable + cache de la coque + repli hors-ligne). */
  if ("serviceWorker" in navigator) {
    window.addEventListener("load", function () {
      navigator.serviceWorker.register("/sw.js").catch(function () { /* contexte non sécurisé ou indisponible */ });
    });
  }
  // Retour d'un fournisseur SSO : la page intermédiaire enchaîne vers loco. Navigation partie de loco : le cookie de
  // session (SameSite=Strict) est envoyé, ce qu'une redirection depuis le fournisseur ne permettrait pas.
  (function () {
    var next = document.querySelector("[data-continue]");
    if (next) location.replace(next.getAttribute("data-continue"));
  })();

  // Accès MCP : préréglages des autorisations du formulaire (lecture seule, tout ce qui est permis, rien).
  (function () {
    document.addEventListener("click", function (e) {
      var btn = e.target.closest && e.target.closest("[data-mcp-preset]");
      if (!btn) return;
      var mode = btn.getAttribute("data-mcp-preset");
      btn.closest("form").querySelectorAll("input[name=tools]:not(:disabled)").forEach(function (box) {
        box.checked = mode === "all" || (mode === "read" && box.hasAttribute("data-read"));
      });
    });
  })();

  // Bouton « Copier » à côté d'un champ (URL de redirection SSO…).
  (function () {
    document.addEventListener("click", function (e) {
      var btn = e.target.closest && e.target.closest("[data-copy]");
      if (!btn) return;
      var field = btn.parentNode.querySelector("input, textarea");
      if (!field) return;
      var label = btn.textContent;
      var done = function () {
        btn.textContent = btn.getAttribute("data-copied") || label;
        setTimeout(function () { btn.textContent = label; }, 1500);
      };
      if (navigator.clipboard && window.isSecureContext) {
        navigator.clipboard.writeText(field.value).then(done, function () { field.select(); });
      } else {
        field.select();
        try { if (document.execCommand("copy")) done(); } catch (err) { /* sélection laissée à l'utilisateur */ }
      }
    });
  })();

  /* ---------------------------------------------------------------- application Android : connexion biométrique */

  // Pont de l'application Android d'administration (window.LocoAdmin, application 2.231 et après). Elle garde le mot de
  // passe chiffré sur l'appareil et ne l'ouvre qu'après la biométrie. Ici : on lui signale les formulaires envoyés
  // (connexion, nouveau mot de passe, déconnexion) — elle n'enregistre rien avant que la page suivante ait montré la
  // réussite —, on affiche le bouton de connexion par biométrie, et l'état de l'enregistrement dans Mon compte. Rien de
  // tout cela dans un navigateur, ni avec une application plus ancienne.
  (function () {
    var app = window.LocoAdmin;
    if (!app || typeof app.vaultState !== "function") return;
    var call = function (name) {
      try { return app[name].apply(app, Array.prototype.slice.call(arguments, 1)); } catch (e) { return ""; }
    };
    var json = function (text) { try { return JSON.parse(text || "null"); } catch (e) { return null; } };
    // Envois : écoutés en dernier (sur la fenêtre, à la remontée), pour ignorer un envoi qu'un autre script a arrêté.
    window.addEventListener("submit", function (e) {
      if (e.defaultPrevented) return;
      var form = e.target, field = function (name) { return form.querySelector('[name="' + name + '"]'); };
      var path = new URL(form.getAttribute("action") || location.href, location.href).pathname;
      if (path === "/logout") call("signedOut");
      else if (path === "/login" && field("username") && field("password")) call("signIn", field("username").value, field("password").value);
      else if (path === "/account" && field("new") && field("confirm"))
        call("passwordChanged", form.dataset.username || (field("username") && field("username").value) || "", field("new").value);
    });
    // L'application ne connaît la page affichée qu'une fois Android le lui a dit, parfois après les scripts de la page :
    // elle prévient par « locoadmin:ready » quand la page est chargée, et c'est seulement là qu'on l'interroge.
    var unlock = $("[data-app-unlock]"), vault = $("[data-app-vault]"), asked = false;
    // Connexion : le bouton, puis la biométrie demandée d'emblée (l'application décide : pas juste après une déconnexion,
    // ni deux fois de suite). Rien après un échec : c'est peut-être le mot de passe enregistré qui vient d'être refusé.
    var offerUnlock = function () {
      if (!unlock || asked || document.documentElement.getAttribute("data-app-login")) return;
      var saved = json(call("unlockState"));
      if (!saved || !saved.user) return;
      asked = true;
      $("[data-app-unlock-label]", unlock).textContent = unlock.getAttribute(saved.kind === "device" ? "data-device" : "data-biometric");
      $$("[data-app-unlock-user]").forEach(function (el) { el.textContent = saved.user; });
      $$("[data-app-shown]").forEach(function (el) { el.hidden = false; });
      unlock.addEventListener("click", function () { call("unlock", false); });
      call("unlock", true);
    };
    // Mon compte › Application Android : où en est l'enregistrement ; relu quand l'application le change.
    var renderVault = function () {
      if (!vault) return;
      var s = json(call("vaultState"));
      if (!s) return;
      var state = s.saved ? "saved" : s.capable ? (s.declined ? "declined" : "none") : (s.reason === "android" ? "old" : "unavailable");
      $$("[data-vault-state]", vault).forEach(function (el) { el.hidden = el.dataset.vaultState.split(" ").indexOf(state) < 0; });
      $$("[data-vault-kind]", vault).forEach(function (el) { el.hidden = !s.saved || el.dataset.vaultKind !== s.saved.kind; });
      $$("[data-vault-user]", vault).forEach(function (el) { el.textContent = s.saved ? s.saved.user : ""; });
      vault.hidden = false;
    };
    window.addEventListener("locoadmin:ready", function () { offerUnlock(); renderVault(); });
    window.addEventListener("locoadmin:vault", renderVault);
  })();
})();
