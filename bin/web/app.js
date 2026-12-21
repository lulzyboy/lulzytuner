"use strict";
// lulzytuner settings page. No framework: h() builds DOM nodes, every text goes through
// textContent (never innerHTML), so channel names off the air can't inject markup.

const $app = document.getElementById("app");
let CSRF = null, HOST = "", VERSION = "", timer = null;

// ------------------------------------------------------------------ helpers
function h(tag, attrs, ...kids) {
  const el = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs || {})) {
    if (v === null || v === undefined || v === false) continue;
    if (k.startsWith("on")) el.addEventListener(k.slice(2), v);
    else if (k === "class") el.className = v;
    else if (k === "value") el.value = v;
    else if (k === "checked") el.checked = !!v;
    else el.setAttribute(k, v === true ? "" : v);
  }
  for (const kid of kids.flat(Infinity)) {
    if (kid === null || kid === undefined || kid === false) continue;
    el.append(kid instanceof Node ? kid : document.createTextNode(String(kid)));
  }
  return el;
}

async function api(method, path, body) {
  const opt = { method, headers: {} };
  if (body !== undefined) { opt.headers["Content-Type"] = "application/json"; opt.body = JSON.stringify(body); }
  if (method !== "GET" && CSRF) opt.headers["X-CSRF"] = CSRF;
  const r = await fetch(path, opt);
  if (r.status === 401) { showLogin(); throw new Error("login required"); }
  let d;
  try { d = await r.json(); } catch { d = { error: "HTTP " + r.status }; }
  if (!r.ok && d.error) throw new Error(d.error);
  return d;
}

function toast(text, bad) {
  const t = h("div", { class: "toast" + (bad ? " bad" : "") }, text);
  document.body.append(t);
  setTimeout(() => t.remove(), bad ? 7000 : 3500);
}

// ------------------------------------------------------------------ login + shell
async function boot() {
  let s;
  try { s = await api("GET", "/api/session"); } catch (e) { $app.replaceChildren(h("p", { class: "pad" }, e.message)); return; }
  HOST = s.host; VERSION = s.version || "";
  if (!s.authed) return showLogin(s);
  CSRF = s.csrf;
  render();
}

function showLogin(s) {
  clearInterval(timer);
  CSRF = null;
  const pw = h("input", { type: "password", autocomplete: "current-password", autofocus: true });
  const msg = h("div");
  const go = async (e) => {
    e.preventDefault();
    msg.replaceChildren();
    try {
      const r = await api("POST", "/api/login", { password: pw.value });
      CSRF = r.csrf; boot();
    } catch (err) { msg.replaceChildren(h("div", { class: "msg bad" }, err.message)); }
  };
  $app.replaceChildren(h("div", { class: "login card" },
    h("h1", {}, "lulzytuner"), h("p", { class: "muted" }, HOST || (s && s.host) || ""),
    s && s.password_set === false ? h("div", { class: "msg warn" }, "No password set yet. On the server run:\n  sudo lulzytuner password") : null,
    h("form", { onsubmit: go }, h("label", { class: "f" }, "Password", pw), h("div", { style: "height:10px" }),
      h("button", { class: "b primary", type: "submit" }, "Log in")), msg));
  pw.focus();
}

function render() {
  const main = h("main");
  $app.replaceChildren(
    h("header", {}, h("h1", {}, "lulzytuner"), h("span", { class: "host" }, HOST + (VERSION ? " · " + VERSION : "")),
      h("div", { class: "right" }, h("button", { class: "b sm", onclick: async () => { await api("POST", "/api/logout"); showLogin(); } }, "Log out"))),
    main);
  main.replaceChildren(...pageTuners());
}

// ------------------------------------------------------------------ tuners
const SYSTEMS = [["dvbs2", "Satellite DVB-S2"], ["dvbs", "Satellite DVB-S"], ["dvbt2", "Terrestrial DVB-T2"], ["dvbt", "Terrestrial DVB-T"], ["dvbc", "Cable DVB-C"]];
function pageTuners() {
  const box = h("div", {}, h("p", { class: "muted" }, "loading…"));
  api("GET", "/api/tuners").then((r) => {
    const cfg = JSON.parse(JSON.stringify(r.config));
    cfg.tuners = cfg.tuners || {};
    let ST = r.status || {};                       // refreshed every few seconds
    const st = new Proxy({}, { get: (_, k) => (ST.tuners || {})[k] });
    // live badges: re-evaluated on every status refresh, without redrawing the inputs
    let drawOverall = () => {};
    let lives = [];
    const live = (fn) => { const el = h("span"); const upd = () => { const [text, cls, title] = fn() || ["", ""];
      el.className = text ? "badge " + (cls || "") : ""; el.textContent = text; if (title) el.title = title; else el.removeAttribute("title"); };
      upd(); lives.push(upd); return el; };
    const ago = (t) => { const s = Math.max(0, Math.round(Date.now() / 1000 - t)); return s < 90 ? `${s} s` : s < 5400 ? `${Math.round(s / 60)} min` : `${Math.round(s / 3600)} h`; };
    const svcState = (tid, sid) => {
      const t = cfg.tuners[tid], e = (t.services || {})[sid];
      if (!e || e.enabled === false) return null;
      if (ST.stale) return ["not running", "bad", "the tuner service isn't running: sudo lulzytuner logs"];
      const run = (((ST.tuners || {})[tid] || {}).services || {})[sid];
      if (!run) return ["not saved yet", "warn"];
      if (run.running) return [run.watched ? "sending · watched" : "sending", "ok", run.since ? `for ${ago(run.since)}` + (run.restarts ? `, restarted ${run.restarts}×` : "") : ""];
      if (t.enabled === false) return ["tuner off", ""];
      if (((ST.tuners || {})[tid] || {}).waiting) return ["waiting for a free tuner on the box", "warn"];
      if (t.on_demand) return ["waiting for a viewer", ""];
      return run.restarts ? [`stopped, retrying (${run.restarts}×)`, "bad", "sudo lulzytuner logs"] : ["starting…", "warn"];
    };
    const tunerState = (tid) => {
      const t = cfg.tuners[tid], ts = (ST.tuners || {})[tid];
      if (ST.stale) return ["service not running", "bad", "sudo lulzytuner logs"];
      if (!ts) return ["not saved yet", "warn"];
      if (ts.running) return ["tuned", "ok", ts.since ? `for ${ago(ts.since)}` + (ts.restarts ? `, restarted ${ts.restarts}×` : "") : ""];
      if (t.enabled === false) return ["off", ""];
      if (ts.waiting) return ["waiting for a free tuner on the box", "warn", "every tuner the box has (or lulzytuner may use) is busy"];
      if ((ts.epg || {}).waiting) return ["guide: waiting for a free tuner", ""];
      const ticked = Object.values(t.services || {}).some((x) => x.enabled !== false);
      if (!ticked) return [(ts.epg || {}).borrowed ? "guide only" : "idle (no channels ticked)", ""];
      if (t.on_demand) return ["idle, waiting for a viewer", ""];
      return ts.restarts ? [`can't tune, retrying (${ts.restarts}×)`, "bad", "check the box and the tuning; sudo lulzytuner logs"] : ["tuning…", "warn"];
    };
    const overall = () => {
      if (ST.stale || !ST.updated) return ["The tuner service isn't running. On the server: sudo lulzytuner logs", "bad"];
      const ts = Object.values(ST.tuners || {});
      const svcs = ts.flatMap((t) => Object.values(t.services || {}));
      const lrows = Object.values(ST.lineups || {}).flat();
      const watched = svcs.filter((x) => x.watched).length + lrows.filter((x) => x.watched).length;
      return [`Running · ${ts.filter((t) => t.running).length} of ${ts.length} tuners tuned · ${svcs.filter((x) => x.running).length + lrows.filter((x) => x.running).length} channels sending` +
        (watched ? ` · ${watched} being watched` : "") + ` · updated ${ago(ST.updated)} ago`, "ok"];
    };
    clearInterval(timer);
    timer = setInterval(async () => {
      if (document.hidden) return;
      try {
        const hadBoxes = JSON.stringify(Object.keys(ST.boxes || {}).map((k) => [k, (ST.boxes[k].tuners || []).length]));
        ST = await api("GET", "/api/status"); lives.forEach((f) => f());
        if (JSON.stringify(Object.keys(ST.boxes || {}).map((k) => [k, (ST.boxes[k].tuners || []).length])) !== hadBoxes) drawBoxes();
        if (siSig() !== siSeen) { siSeen = siSig(); drawLineups(); }
      } catch { /* shown by api() */ }
    }, 4000);
    const scans = {};
    const msg = h("div");
    const say = (t, bad) => msg.replaceChildren(h("div", { class: "msg " + (bad ? "bad" : "ok") }, t));
    const dirty = h("span", { class: "muted" });
    let saved = JSON.stringify(cfg);
    const touch = () => { dirty.textContent = JSON.stringify(cfg) === saved ? "" : "unsaved changes"; };
    const inp = (obj, key, ph, o = {}) => h("input", { type: o.number ? "number" : "text", value: obj[key] ?? "", placeholder: ph || "",
      style: o.w ? `width:${o.w}` : "",
      oninput: (e) => { const v = e.target.value.trim(); if (v === "") delete obj[key]; else obj[key] = o.number ? Number(v) : v; touch(); } });
    const sel = (obj, key, opts, def) => { const el = h("select", { onchange: (e) => { obj[key] = e.target.value; touch(); draw(); } },
      ...opts.map(([v, l]) => h("option", { value: v, selected: (obj[key] ?? def) === v }, l))); return el; };
    const lab = (t, el, hint) => h("label", { class: "f" }, t, el, hint ? h("span", { class: "hint" }, hint) : null);
    const outHost = () => { try { return new URL((cfg.output || r.output_default).replace("{name}", "x").replace(/^srt:/, "http:")).hostname; } catch (e) { return "127.0.0.1"; } };
    const pushing = () => cfg.output !== "";
    const tv = (name) => `${r.http_base}/tv/${name}.ts`;
    const link = (u, text) => h("a", { href: u, target: "_blank", rel: "noreferrer" }, text || u);
    const list = h("div");

    // ---------------- SAT>IP boxes: their tuners, satellites, how many lulzytuner may use
    const boxesEl = h("div");
    const urlBox = (u) => { try { const x = new URL(u); return /[?&]freq=/.test(x.search) ? x.hostname.toLowerCase() : ""; } catch { return ""; } };
    const hostOf = (t) => t.type === "satip" ? String(t.host || "").toLowerCase() : t.type === "url" ? urlBox(t.url || "") : "";
    const satName = (host, n) => ((((cfg.boxes || {})[host] || {}).inputs || {})[String(n)] || "").trim();
    function satSel(host, tu) {
      const names = Object.keys(((cfg.boxes || {})[host] || {}).inputs || {}).map(Number);
      const cur = Number(tu.src || 1);
      const opts = [...new Set([1, 2, 3, 4, ...names, cur])].sort((a, b) => a - b);
      return h("select", { onchange: (e) => { tu.src = Number(e.target.value); touch(); } },
        ...opts.map((n) => h("option", { value: n, selected: n === cur }, `input ${n}` + (satName(host, n) ? ` · ${satName(host, n)}` : ""))));
    }
    function boxCard(host) {
      const bc = { ...((cfg.boxes || {})[host] || {}) };
      const ins = { ...(bc.inputs || {}) };
      const bs = () => (ST.boxes || {})[host] || {};
      // only what's been set goes in the settings
      const clean = () => {
        if (Object.keys(ins).length) bc.inputs = { ...ins }; else delete bc.inputs;
        if (Array.isArray(bc.wiring) && bc.wiring.every((x) => x === "any")) delete bc.wiring;
        cfg.boxes = cfg.boxes || {};
        if (Object.keys(bc).length) cfg.boxes[host] = bc; else delete cfg.boxes[host];
        if (!Object.keys(cfg.boxes).length) delete cfg.boxes;
        touch(); };
      const n = bc.tuners || bs().detected || bs().count || 0;
      const inpC = (obj, key, ph, o) => { const el = inp(obj, key, ph, o); el.addEventListener("input", clean); return el; };
      const satip = Object.values(cfg.tuners).some((t) => t.type === "satip" && hostOf(t) === host);
      const maxSel = h("select", { onchange: (e) => { if (e.target.value) bc.max = Number(e.target.value); else delete bc.max; clean(); } },
        h("option", { value: "" }, n ? `all ${n}` : "all of them"),
        ...Array.from({ length: Math.max(n, bc.max || 0) }, (_, i) => i + 1).filter((i) => !n || i < n || i === bc.max)
          .map((i) => h("option", { value: i, selected: bc.max === i }, String(i))));
      const used = Object.values(cfg.tuners).filter((t) => hostOf(t) === host).map((t) => Number((t.tuning || {}).src || new URLSearchParams((t.url || "").split("?")[1] || "").get("src") || 1));
      const inNums = [...new Set([1, 2, 3, 4, ...Object.keys(ins).map(Number), ...used])].sort((a, b) => a - b);
      const satRows = inNums.map((k) => h("label", { class: "f" }, `Input ${k}`, h("input", { type: "text", value: ins[k] || "", placeholder: k === 1 ? "e.g. 28.2°E" : "", style: "width:9em",
        oninput: (e) => { const v = e.target.value.trim(); if (v) ins[k] = v; else delete ins[k]; clean(); },
        onchange: () => draw() })));                  // left the field: the tuners' satellite lists show the name
      const wiring = Array.from({ length: n }, (_, i) => (bc.wiring || [])[i] ?? "any");
      const wireRows = wiring.map((w, i) => h("label", { class: "f" }, `Tuner ${i + 1}`,
        h("select", { onchange: (e) => { wiring[i] = e.target.value === "any" ? "any" : Number(e.target.value); bc.wiring = [...wiring]; clean(); } },
          h("option", { value: "any", selected: w === "any" }, "every satellite"),
          ...inNums.map((k) => h("option", { value: k, selected: w === k }, `only input ${k}` + (ins[k] ? ` · ${ins[k]}` : ""))))));
      const liveList = h("div");
      const drawLive = () => {
        const b = bs();
        liveList.replaceChildren(...(b.tuners || []).map((x) => h("div", { style: "margin:2px 0" }, `Tuner ${x.n}: `,
          h("span", { class: "badge " + (!x.known ? "" : x.in_use ? (x.ours ? "ok" : "warn") : "") },
            !x.known ? "unknown" : !x.in_use ? "free" : x.ours ? `${x.tp} · ${x.ours}` : `${x.tp} · something else on your network`))));
        return null;
      };
      lives.push(drawLive); drawLive();
      return h("div", { class: "card" },
        h("h3", {}, "Box ", host, " ", live(() => { const b = bs();
          if (!b.count) return [b.kind ? b.kind : "asking the box…", ""];
          return [`${b.kind ? b.kind + " · " : ""}${b.count} tuners · lulzytuner using ${b.using}` + (b.max ? ` (may use ${b.max})` : ""), "ok",
            b.live ? "the box says what each tuner is doing" : "the box doesn't say what its tuners are doing: lulzytuner counts its own"]; })),
        h("p", { class: "muted" }, "Viewers come first: the TV guide is read whenever a tuner is free, and stops if a viewer needs that tuner. " +
          "A channel that can't get a tuner waits for one."),
        h("div", { class: "grid" },
          lab("lulzytuner may use", maxSel, "Keep some for other things on your network (lulzytuner also sees what they're using, on boxes that say)."),
          lab("Tuners on the box", inpC(bc, "tuners", bs().detected ? String(bs().detected) : "?", { number: true, w: "5em" }),
            bs().detected ? `It says ${bs().detected}; only fill this in if that's wrong.` : "Fill in if the box doesn't say."),
          satip ? lab("Box web port", inpC(bc, "http_port", "8080", { number: true, w: "6em" }), "Where it tells lulzytuner how many tuners it has and what they're doing.") : null),
        h("h4", {}, "Satellites"), h("p", { class: "muted" }, "Name what's on each input, so the tuners show it."),
        h("div", { class: "grid" }, ...satRows),
        n ? [h("h4", {}, "Which dish each tuner can see"),
          h("p", { class: "muted" }, "If a tuner is only wired to one dish, say so: lulzytuner then only uses it for that satellite."),
          h("div", { class: "grid" }, ...wireRows)] : null,
        n ? [h("h4", {}, "Right now"), liveList] : null);
    }
    function drawBoxes() {
      const hosts = [...new Set([...Object.values(cfg.tuners).filter((t) => t.enabled !== false).map(hostOf).filter(Boolean), ...Object.keys(ST.boxes || {})])].sort();
      boxesEl.replaceChildren(...hosts.map(boxCard));
    }

    function tuningFields(t) {
      if (t.type === "hdhomerun") return [
        lab("Box address", inp(t, "host", "192.168.1.60")),
        lab("Frequency (Hz)", inp(t, "channel", "474000000"), "The multiplex's frequency, e.g. 474000000 for 474 MHz.")];
      if (t.type === "hdhomerun_legacy") return [
        lab("Box address or device id", inp(t, "host", "192.168.1.60 or 1010ABCD")),
        lab("Frequency (Hz)", inp(t, "channel", "474000000"), "The multiplex's frequency, e.g. 474000000 for 474 MHz."),
        lab("Tuner", sel(t, "tuner", [["auto", "any free one"], ["0", "tuner 0"], ["1", "tuner 1"], ["2", "tuner 2"], ["3", "tuner 3"]], "auto"),
          "Needs hdhomerun_config on this server: apt install hdhomerun-config")];
      if (t.type === "url") return [lab("URL", inp(t, "url", "http://…  or  satip://…/?freq=…"), "Any address that gives a whole multiplex as raw MPEG-TS.")];
      t.tuning = t.tuning || {};
      const tu = t.tuning; const sys = tu.msys || "dvbs2";
      const f = [lab("Box address", inp(t, "host", "192.168.1.50")),
        lab("System", sel(tu, "msys", SYSTEMS, "dvbs2")),
        lab("Frequency (MHz)", inp(tu, "freq", sys.startsWith("dvbs") ? "11494" : "474", { number: true }))];
      if (sys.startsWith("dvbs")) f.push(
        lab("Satellite", satSel(String(t.host || "").toLowerCase(), tu), "Which satellite (the box's input, src=). Name them in the box's settings above."),
        lab("Polarisation", sel(tu, "pol", [["h", "Horizontal"], ["v", "Vertical"], ["l", "Left"], ["r", "Right"]], "h")),
        lab("Symbol rate (kS/s)", inp(tu, "sr", "22000", { number: true })));
      if (sys.startsWith("dvbt")) f.push(lab("Bandwidth (MHz)", inp(tu, "bw", "8", { number: true })));
      if (sys === "dvbc") f.push(lab("Symbol rate (kS/s)", inp(tu, "sr", "6900", { number: true })),
        lab("Modulation", sel(tu, "mtype", [["256qam", "256-QAM"], ["64qam", "64-QAM"], ["128qam", "128-QAM"]], "256qam")));
      f.push(lab("Connection", sel(t, "transport", [["udp", "UDP (normal)"], ["tcp", "TCP (if UDP gets blocked)"]], "udp")));
      return f;
    }

    function svcTable(tid, t) {
      t.services = t.services || {};
      const sc = scans[tid];
      const rows = new Map();
      for (const [sid, s] of Object.entries(t.services)) rows.set(sid, { sid, cfg: s });
      if (sc && sc.services) for (const s of sc.services) {
        const k = String(s.sid); const e = rows.get(k) || { sid: k }; e.scan = s; rows.set(k, e);
      }
      if (!rows.size) return h("p", { class: "muted" }, "No channels yet. Press Scan to see what's on this multiplex.");
      const gs = (st[tid] && st[tid].epg) || {};
      const body = [...rows.values()].sort((a, b) => a.sid - b.sid).map((e) => {
        const s = e.scan || {};
        const on = !!(e.cfg && e.cfg.enabled !== false);
        const name = h("input", { type: "text", value: (e.cfg && e.cfg.name) || s.suggested_name || "", style: "width:12em",
          oninput: (ev) => { if (e.cfg) { e.cfg.name = ev.target.value.trim(); touch(); } } });
        const cb = h("input", { type: "checkbox", checked: on, onchange: (ev) => {
          if (!e.cfg) { e.cfg = t.services[e.sid] = { name: name.value.trim() || s.suggested_name || ("service_" + e.sid), enabled: true }; }
          if (s.name && !e.cfg.title) e.cfg.title = s.name;
          e.cfg.enabled = ev.target.checked; touch(); } });
        // BISS-1: one fixed key per channel, for feeds that give you one
        const biss = (s.scrambled || (e.cfg && e.cfg.biss)) ? h("input", { type: "text", value: (e.cfg && e.cfg.biss) || "", placeholder: "BISS key (12 or 16 hex)",
          spellcheck: "false", autocomplete: "off", style: "width:12em;display:block;margin-top:4px", class: "mono",
          oninput: (ev) => { const v = ev.target.value.trim();
            if (!e.cfg) e.cfg = t.services[e.sid] = { name: name.value.trim() || s.suggested_name || ("service_" + e.sid), enabled: false, ...(s.name ? { title: s.name } : {}) };
            if (v) e.cfg.biss = v; else delete e.cfg.biss; touch(); } }) : null;
        const audio = s.audio ? s.audio.join(", ") : "";
        const a0 = (s.audio && s.audio[0] || "").split(" ")[0];
        return h("tr", {},
          h("td", {}, s.dab_pid ? "" : cb), h("td", { class: "mono" }, e.sid), h("td", {}, s.name || "", s.scrambled ? h("span", { class: "badge bad", title: "encrypted: plays only if it's BISS and you have the key" }, " scrambled") : null, biss,
            s.dab_pid ? [" ", h("span", { class: "badge", title: "a whole DAB radio multiplex sent to transmitters: its stations are listed below" }, "DAB feed")] : null),
          h("td", {}, (s.video || []).join("/")), h("td", {}, audio),
          h("td", {}, name),
          h("td", {}, live(() => svcState(tid, e.sid))),
          h("td", { class: "muted", style: "font-size:12px" }, on && e.cfg && e.cfg.name ? [
            h("div", {}, "Watch: ", link(tv(e.cfg.name))),
            t.on_demand && pushing() ? h("label", { class: "chk" }, h("input", { type: "checkbox", checked: !!e.cfg.mediamtx,
              onchange: (ev) => { if (ev.target.checked) e.cfg.mediamtx = true; else delete e.cfg.mediamtx; touch(); draw(); } }),
              "also send to MediaMTX all the time") : null,
            pushing() && (!t.on_demand || e.cfg.mediamtx) ? h("div", {}, `MediaMTX: srt://${outHost()}:8890?streamid=read:${e.cfg.name}&mode=caller`) : null,
            a0 && a0 !== "aac" ? h("div", {}, `Source audio: ${a0}`) : null,
            (t.epg !== "off" || t.epg_from) ? h("div", {}, `Guide: channel id ${e.cfg.name} in /guide.xml` +
              (gs.events && gs.events[e.sid] !== undefined ? ` (${gs.events[e.sid]} programmes)` : "")) : null] : ""));
      });
      return h("table", {}, h("thead", {}, h("tr", {}, h("th", {}, "On"), h("th", {}, "ID"), h("th", {}, "Channel"), h("th", {}, "Video"), h("th", {}, "Audio"),
        h("th", {}, "Stream name"), h("th", {}, ""), h("th", {}, "Use as a channel's source"))), h("tbody", {}, ...body));
    }

    // ---------------- DAB radio off satellite DAB feeds (ETI inside the multiplex)
    const dabLists = {};      // "<tid>:<pid>" -> {ensemble, offset, stations} from "List stations"
    const radioName = (label) => label.toLowerCase().replace(/([a-z])(\d)/g, "$1_$2").replace(/[^a-z0-9]+/g, "_").replace(/^_+|_+$/g, "").slice(0, 40) || "station";
    function dabSection(tid, t) {
      const sc = scans[tid];
      const pids = new Map();
      for (const s of (sc && sc.services) || []) if (s.dab_pid) pids.set(String(s.dab_pid), s.name);
      for (const pid of Object.keys(t.dab || {})) if (!pids.has(pid)) pids.set(pid, (t.dab[pid].title || ""));
      if (!pids.size) return null;
      return [...pids.entries()].sort((a, b) => a[0] - b[0]).map(([pid, feedName]) => {
        const key = `${tid}:${pid}`, got = dabLists[key], ens = (t.dab || {})[pid];
        const out = h("span", { class: "muted" });
        const btn = h("button", { class: "b", onclick: async () => {
          btn.disabled = true; out.textContent = "listening to the multiplex, about 10 seconds…";
          try {
            const unsaved = JSON.stringify(cfg.tuners[tid]) !== JSON.stringify((JSON.parse(saved).tuners || {})[tid]);
            const res = await api("POST", "/api/tuners/dab-list", { pid: Number(pid), ...(unsaved ? { spec: { ...t, services: {}, dab: {} } } : { tuner: tid }) });
            if (!res.ok) { out.textContent = res.error || "couldn't read it"; return; }
            dabLists[key] = res; draw();
          } catch (e) { out.textContent = e.message; } finally { btn.disabled = false; }
        } }, got ? "List again" : "List stations");
        const rows = new Map();
        for (const [sid, x] of Object.entries((ens && ens.stations) || {})) rows.set(sid, { sid, cfg: x, label: x.title, codec: x.codec });
        for (const x of (got && got.stations) || []) { const r = rows.get(x.sid) || { sid: x.sid }; Object.assign(r, { label: x.label, codec: x.codec, kbps: x.kbps, genre: x.genre }); rows.set(x.sid, r); }
        const ensure = () => (t.dab = t.dab || {}, t.dab[pid] = t.dab[pid] || { title: (got && got.ensemble) || feedName, offset: (got && got.offset) ?? 12, stations: {} });
        const table = rows.size ? h("table", {}, h("thead", {}, h("tr", {}, ...["On", "Station", "", "Stream name", "", "Watch"].map((x) => h("th", {}, x)))),
          h("tbody", {}, ...[...rows.values()].sort((a, b) => (a.label || "").localeCompare(b.label || "")).map((r) => {
            const on = !!(r.cfg && r.cfg.enabled !== false);
            const name = h("input", { type: "text", value: (r.cfg && r.cfg.name) || radioName(r.label || r.sid), style: "width:12em",
              oninput: (ev) => { if (r.cfg) { r.cfg.name = ev.target.value.trim(); touch(); } } });
            const cb = h("input", { type: "checkbox", checked: on, onchange: (ev) => {
              const e2 = ensure();
              if (!r.cfg) r.cfg = e2.stations[r.sid] = { name: name.value.trim() || radioName(r.label || r.sid), title: r.label || r.sid, codec: r.codec || "mp2" };
              if (ev.target.checked) delete r.cfg.enabled; else r.cfg.enabled = false;
              touch(); draw(); } });
            return h("tr", {}, h("td", {}, cb), h("td", {}, r.label || r.sid, h("div", { class: "muted", style: "font-size:11px" },
                [r.codec === "aac" ? "DAB+" : "DAB", r.kbps ? `${r.kbps} kb/s` : "", r.genre && r.genre !== "No programme type" ? r.genre : ""].filter(Boolean).join(" · "))),
              h("td", {}, on ? live(() => { const x = (((ST.tuners || {})[tid] || {}).stations || {})[`${pid}:${r.sid}`];
                if (ST.stale) return ["not running", "bad"];
                if (!x) return ["not saved yet", "warn"];
                if (x.running) return [x.watched ? "sending · watched" : "sending", "ok"];
                return t.on_demand ? ["waiting for a listener", ""] : x.restarts ? [`stopped, retrying (${x.restarts}×)`, "bad"] : ["starting…", "warn"]; }) : ""),
              h("td", {}, name),
              h("td", { style: "font-size:12px" }, on && t.on_demand && pushing() ? h("label", { class: "chk" }, h("input", { type: "checkbox", checked: !!r.cfg.mediamtx,
                onchange: (ev) => { if (ev.target.checked) r.cfg.mediamtx = true; else delete r.cfg.mediamtx; touch(); } }), "MediaMTX all the time") : ""),
              h("td", { style: "font-size:12px" }, on ? link(tv(r.cfg.name), "link") : ""));
          }))) : h("p", { class: "muted" }, "Press List stations to see what's in it.");
        return h("div", { class: "card", style: "margin-top:10px" },
          h("h3", {}, "DAB radio: ", (got && got.ensemble) || (ens && ens.title) || feedName, h("span", { class: "muted" }, ` (feed PID ${pid})`)),
          h("div", { class: "row" }, btn, out),
          h("p", { class: "muted" }, "A whole DAB multiplex the broadcaster sends to its transmitters. Tick the stations you want: each becomes a radio channel " +
            "(the audio's passed through untouched: MP2 for DAB, AAC for DAB+), all off this one tuner."),
          table);
      });
    }

    function tunerCard(tid) {
      const t = cfg.tuners[tid];
      const ts = st[tid];
      const scanOut = h("span", { class: "muted" });
      const scanBtn = h("button", { class: "b", onclick: async () => {
        scanBtn.disabled = true; scanOut.textContent = "scanning, about 10 seconds…";
        try {
          const unsaved = JSON.stringify(cfg.tuners[tid]) !== JSON.stringify((JSON.parse(saved).tuners || {})[tid]);
          const res = await api("POST", "/api/tuners/scan", unsaved ? { spec: { ...t, services: {} } } : { tuner: tid });
          if (!res.ok) { scanOut.textContent = res.error || "scan failed"; return; }
          scans[tid] = res; draw();
        } catch (e) { scanOut.textContent = e.message; } finally { scanBtn.disabled = false; }
      } }, "Scan");
      const sc = scans[tid];
      return h("div", { class: "card" },
        h("h3", {}, tid, " ", live(() => tunerState(tid))),
        h("div", { class: "grid" },
          lab("Type", sel(t, "type", [["satip", "SAT>IP box"], ["hdhomerun", "HDHomeRun"], ["hdhomerun_legacy", "HDHomeRun (older, e.g. HDHR3)"], ["url", "Other (URL)"]], "satip")),
          ...tuningFields(t),
          lab("TV guide", sel(t, "epg", [["dvb", "standard (Freeview, most satellite, cable)"], ["sky_uk", "Sky UK 7-day (28.2°E)"],
            ["freesat", "Freesat 7-day (28.2°E)"], ["off", "off"]], "dvb"), guideNote(tid, t, ts)),
          lab("Guide from another tuner", (() => {
            const others = Object.keys(cfg.tuners).filter((x) => x !== tid && !cfg.tuners[x].epg_from && cfg.tuners[x].epg !== "off").sort();
            return h("select", { onchange: (e) => { if (e.target.value) t.epg_from = e.target.value; else delete t.epg_from; touch(); draw(); } },
              h("option", { value: "" }, "no"), ...others.map((x) => h("option", { value: x, selected: t.epg_from === x }, x)),
              t.epg_from && !others.includes(t.epg_from) ? h("option", { value: t.epg_from, selected: true }, t.epg_from + " (can't be used)") : null);
          })(), "e.g. the Sky 7-day guide is only on 11778V: add a tuner on 11778V with Sky UK, no channels ticked, and pick it here"),
          lab("On", h("input", { type: "checkbox", checked: t.enabled !== false, onchange: (e) => { t.enabled = e.target.checked; touch(); } })),
          lab("Only when watched", h("input", { type: "checkbox", checked: !!t.on_demand,
            onchange: (e) => { if (e.target.checked) t.on_demand = true; else delete t.on_demand; touch(); draw(); } }),
            "Tunes only while one of its channels is being watched (its HTTP link, or always for one you send to MediaMTX), and frees the tuner a few seconds after.")),
        h("div", { class: "row", style: "margin:8px 0" }, scanBtn, scanOut,
          sc ? h("span", { class: "muted" }, ` ${sc.services.length} channels, ${(sc.bitrate / 1e6).toFixed(1)} Mb/s`) : null,
          h("button", { class: "b sm", style: "margin-left:auto", onclick: () => { delete cfg.tuners[tid]; touch(); draw(); } }, "Remove tuner")),
        svcTable(tid, t), dabSection(tid, t));
    }

    function guideNote(tid, t, ts) {
      const g = ts && ts.epg;
      const guideOnly = !Object.values(t.services || {}).some((s) => s.enabled !== false);
      const users = Object.keys(cfg.tuners).filter((x) => cfg.tuners[x].epg_from === tid);
      if (g && g.waiting) return "waiting for a free tuner on the box to read the guide (viewers come first)";
      if (!g || !g.at) {
        if (guideOnly && users.length) return `no channels ticked: borrows a free tuner on the box for about a minute every hour, for ${users.join(", ")}`;
        return "read every 15 minutes while the tuner's on";
      }
      return `last read ${new Date(g.at * 1000).toLocaleTimeString()}` + (g.borrowed ? " (borrowed a free tuner)" : "") +
        (g.error ? `: ${g.error}` : (g.schedule ? ", full schedule" : ", now/next only") + (g.for ? `, for ${g.for.join(", ")}` : ""));
    }

    // ---------------- operator lineups ("duplicate operator guide")
    cfg.lineups = cfg.lineups || {};
    const lst = new Proxy({}, { get: (_, k) => (ST.lineups || {})[k] });
    const sis = new Proxy({}, { get: (_, k) => (ST.si || {})[k] });
    // the bouquets/regions arrive with the guide tuner's first read: redraw the lineups then
    const siSig = () => JSON.stringify(Object.entries(ST.si || {}).map(([k, v]) => [k, (v.bouquets || []).length, v.services]));
    let siSeen = siSig();
    const lineupBox = h("div");
    const lineupFilter = {};

    function lineupCard(lid) {
      const ln = cfg.lineups[lid];
      ln.channels = ln.channels || {};
      const guides = Object.keys(cfg.tuners).filter((x) => (cfg.tuners[x].epg || "dvb") !== "off" && !cfg.tuners[x].epg_from).sort();
      const si = sis[ln.from];
      const fromSel = h("select", { onchange: (e) => { ln.from = e.target.value; touch(); draw(); } },
        h("option", { value: "" }, "pick the guide tuner"), ...guides.map((x) => h("option", { value: x, selected: ln.from === x }, x)));
      const provSel = h("select", { onchange: (e) => { ln.provider = e.target.value; touch(); draw(); } },
        ...Object.entries(r.providers || {}).map(([k, v]) => h("option", { value: k, selected: ln.provider === k }, v)));
      const sky = ln.provider === "sky_uk";
      const bouquets = (si && si.bouquets) || [];
      const bq = bouquets.find((b) => b.id === ln.bouquet);
      const bqSel = h("select", { onchange: (e) => { ln.bouquet = Number(e.target.value); delete ln.region; touch(); draw(); } },
        h("option", { value: "" }, bouquets.length ? "pick one" : "not read yet"),
        ...bouquets.filter((b) => b.regions.length).map((b) => h("option", { value: b.id, selected: ln.bouquet === b.id }, b.name || ("bouquet " + b.id))));
      const regSel = h("select", { onchange: (e) => { ln.region = Number(e.target.value); touch(); draw(); } },
        h("option", { value: "" }, bq ? "pick one" : "pick a bouquet first"),
        ...(bq ? bq.regions : []).map(([id, label]) => h("option", { value: id, selected: ln.region === id }, `${label} (region ${id})`)));
      const rows = lst[lid] || [];
      const f = lineupFilter[lid] || "";
      const shown = rows.filter((x) => !f || String(x.number).startsWith(f) || x.title.toLowerCase().includes(f.toLowerCase()));
      const chan = (sid) => (ln.channels[sid] = ln.channels[sid] || {});
      const tidy = (sid) => { if (!Object.keys(ln.channels[sid] || {}).length) delete ln.channels[sid]; };
      const hidden = Object.entries(ln.channels).filter(([, c]) => c.hidden);
      const table = h("table", {}, h("thead", {}, h("tr", {}, ...["No.", "Channel", "", "Watch", "BISS key / other source", "Hide"].map((x) => h("th", {}, x)))),
        h("tbody", {}, ...shown.slice(0, 400).map((x) => {
          const c = ln.channels[x.sid] || {};
          const state = !x.playable ? h("span", { class: "badge bad", title: x.how === "clash" ? "another channel already has this stream name" : "" },
            x.how === "clash" ? "name clash" : x.how === "untunable" ? "can't tune" : "scrambled")
            : live(() => { const y = (lst[lid] || []).find((z) => z.name === x.name) || x;
                if (ST.stale) return ["not running", "bad"];
                if (y.running) return [y.watched ? "sending · watched" : "sending", "ok"];
                return x.scrambled ? [x.how === "source" ? "other source" : "BISS", ""] : null; });
          const biss = x.scrambled ? h("input", { type: "text", class: "mono", value: c.biss || "", placeholder: "BISS key", style: "width:10em", spellcheck: "false", autocomplete: "off",
            oninput: (e) => { const v = e.target.value.trim(); if (v) chan(x.sid).biss = v; else { delete chan(x.sid).biss; tidy(x.sid); } touch(); } }) : null;
          const src = h("input", { type: "text", value: c.source || "", placeholder: x.scrambled ? "or a link: https://…, srt://…" : "other source (optional)", style: "width:16em",
            oninput: (e) => { const v = e.target.value.trim(); if (v) chan(x.sid).source = v; else { delete chan(x.sid).source; tidy(x.sid); } touch(); } });
          return h("tr", {}, h("td", { class: "mono" }, x.number), h("td", {}, x.title, x.kind === "radio" ? h("span", { class: "muted" }, " (radio)") : null,
              h("div", { class: "muted mono", style: "font-size:11px" }, x.name)), h("td", {}, state),
            h("td", { style: "font-size:12px" }, x.playable ? link(tv(x.name), "link") : ""),
            h("td", {}, biss, " ", src),
            h("td", {}, h("input", { type: "checkbox", onchange: (e) => { if (e.target.checked) chan(x.sid).hidden = true; touch(); } })));
        })));
      const filt = h("input", { type: "text", placeholder: "find a number or name", value: f, style: "width:14em",
        oninput: (e) => { lineupFilter[lid] = e.target.value; const pos = e.target.selectionStart; draw(); const n = document.getElementById("lf-" + lid); if (n) { n.focus(); n.setSelectionRange(pos, pos); } } });
      filt.id = "lf-" + lid;
      const playable = rows.filter((x) => x.playable).length;
      return h("div", { class: "card" },
        h("h3", {}, `Lineup: ${lid}`, " ", h("span", { class: "muted" }, rows.length ? `${playable} channels` : "")),
        h("div", { class: "grid" },
          lab("Operator", provSel),
          lab("Guide tuner", fromSel, sky ? "A tuner on 11778V set to the Sky UK 7-day guide (no channels needed). Its box is used for every channel." :
            "A tuner on any of your Freeview muxes, guide on standard. Its box is used for every channel."),
          sky ? lab("Bouquet", bqSel, "HD England / Scotland / Wales / Other is what a Sky HD box uses.") : null,
          sky ? lab("Region", regSel, "Named after the local BBC One.") : null,
          lab("Channels", sel(ln, "include", [["playable", "only ones that will play"], ["all", "everything (scrambled ones listed too)"]], "playable"),
            "Scrambled ones play with a BISS key or another source for them."),
          lab("Radio", h("input", { type: "checkbox", checked: ln.radio !== false, onchange: (e) => { if (e.target.checked) delete ln.radio; else ln.radio = false; touch(); } })),
          lab("Stream name prefix", inp(ln, "prefix", lid), `Channels are called ${ln.prefix || lid}_<number>, e.g. ${ln.prefix || lid}_101.`)),
        h("p", { class: "muted" }, rows.length ? "Every channel tunes only while it's watched, and frees the tuner a few seconds after. " +
          "The list follows the operator's: it's re-read with the guide, about every hour." :
          !ln.from ? "Pick the guide tuner." : !si ? "Waiting for the guide tuner's first read (save, then give it a few minutes)." : sky && !ln.region ? "Pick the bouquet and region, then Save." : "Save to build the list."),
        rows.length ? h("p", { class: "muted" }, `They're first in the playlist, in this order, as ${ln.prefix || lid}_<number> (e.g. ${tv((ln.prefix || lid) + "_101")}), ` +
          "with their guide in /guide.xml.") : null,
        hidden.length ? h("p", { class: "muted" }, `Hidden: ${hidden.map(([sid]) => sid).join(", ")} `,
          h("button", { class: "b sm", onclick: () => { for (const [sid] of hidden) { delete ln.channels[sid].hidden; tidy(sid); } touch(); draw(); } }, "show them again")) : null,
        rows.length ? h("div", { class: "row" }, filt) : null,
        rows.length ? table : null,
        h("div", { class: "row", style: "margin-top:8px" }, h("button", { class: "b sm", style: "margin-left:auto",
          onclick: () => { delete cfg.lineups[lid]; touch(); draw(); } }, "Remove lineup")));
    }

    function drawLineups() {
      const newL = h("input", { type: "text", placeholder: "e.g. sky", style: "width:10em" });
      lineupBox.replaceChildren(...Object.keys(cfg.lineups).sort().map(lineupCard),
        h("div", { class: "card" }, h("h3", {}, "Duplicate operator guide"),
          h("p", { class: "muted" }, "Copies an operator's whole channel list (Sky's for your region, or Freeview's), in their order with their numbers and TV guide, " +
            "like a Sky or Freeview box. Each channel tunes only while it's watched. Needs a guide tuner first (see the README)."),
          h("div", { class: "row" }, newL, h("button", { class: "b", onclick: () => {
            const id = newL.value.trim().toLowerCase();
            if (!/^[a-z0-9][a-z0-9_-]{0,19}$/.test(id)) return say("Lineup name: lowercase letters, digits, - and _ only.", true);
            if (cfg.lineups[id] || cfg.tuners[id]) return say("That name's taken.", true);
            cfg.lineups[id] = { provider: "sky_uk", prefix: id.replace(/[^a-z0-9]/g, "").slice(0, 12) || "tv", channels: {} };
            msg.replaceChildren(); touch(); draw();
          } }, "Add a lineup"))));
    }

    function draw() { lives = [() => drawOverall()]; drawBoxes(); list.replaceChildren(...Object.keys(cfg.tuners).sort().map(tunerCard)); drawLineups(); }

    const newId = h("input", { type: "text", placeholder: "e.g. astra_11494h", style: "width:14em" });
    const outIn = h("input", { type: "text", value: cfg.output || "", placeholder: r.output_default, style: "width:100%", disabled: !pushing(),
      oninput: (e) => { const v = e.target.value.trim(); if (v) cfg.output = v; else delete cfg.output; touch(); draw(); } });
    cfg.http = cfg.http || {};
    const hd = r.http_defaults || {};
    const allowIn = h("textarea", { rows: 3, spellcheck: "false", placeholder: (hd.allow || []).join("\n"),
      oninput: (e) => { const v = e.target.value.split("\n").map((x) => x.trim()).filter(Boolean); if (v.length) cfg.http.allow = v; else delete cfg.http.allow; touch(); } });
    allowIn.value = (cfg.http.allow || []).join("\n");
    const everyone = h("button", { class: "b sm", onclick: () => { cfg.http.allow = ["0.0.0.0/0", "::/0"]; allowIn.value = cfg.http.allow.join("\n"); touch(); } }, "anyone (internet too)");
    draw();
    const overallEl = h("div");
    drawOverall = () => { const [text, cls] = overall(); overallEl.replaceChildren(h("div", { class: "msg " + cls }, text)); };
    drawOverall();
    box.replaceChildren(
      overallEl,
      h("div", { class: "card" }, h("h3", {}, "Watching"),
        h("p", {}, "Every ticked channel: ", link(`${r.http_base}/playlist.m3u`), h("br"), "TV guide: ", link(`${r.http_base}/guide.xml`)),
        h("p", { class: "muted" }, "Put those two in VLC, Kodi, TiviMate, Jellyfin, Plex and so on. In Lulzycast, a channel's source can be its link " +
          "(.../tv/<stream name>.ts) and its EPG URL the guide, with the stream name as the EPG channel id.")),
      h("div", { class: "card" }, h("h3", {}, "MediaMTX"),
        h("label", { class: "chk" }, h("input", { type: "checkbox", checked: pushing(), onchange: (e) => {
          if (e.target.checked) delete cfg.output; else cfg.output = ""; touch(); draw(); outIn.disabled = !e.target.checked; } }),
          "Also send the channels to MediaMTX (or another SRT/UDP address)"),
        h("p", { class: "muted" }, "Each channel goes there as its own stream; {name} becomes its stream name. MediaMTX on this machine is the default. " +
          "For MediaMTX somewhere else use its address, e.g. srt://192.168.1.10:8890?streamid=publish:{name}. " +
          "Channels of a tuner set to Only when watched go there only if you tick it next to them."),
        outIn),
      boxesEl,
      list,
      lineupBox,
      h("div", { class: "card" }, h("h3", {}, "Add a tuner"),
        h("p", { class: "muted" }, "One tuner per multiplex (a satellite transponder, or a DVB-T/C frequency). It uses one tuner on the box however many of its channels you tick."),
        h("div", { class: "row" }, newId, h("button", { class: "b", onclick: () => {
          const id = newId.value.trim().toLowerCase();
          if (!/^[a-z0-9][a-z0-9_-]{0,31}$/.test(id)) return say("Id: lowercase letters, digits, - and _ only.", true);
          if (cfg.tuners[id]) return say("There's already a tuner called " + id + ".", true);
          cfg.tuners[id] = { type: "satip", tuning: { msys: "dvbs2", src: 1, pol: "h" }, services: {} };
          newId.value = ""; msg.replaceChildren(); touch(); draw();
        } }, "Add"))),
      msg,
      h("div", { class: "row" }, h("button", { class: "b primary", onclick: async () => {
        try {
          const res = await api("POST", "/api/tuners", { config: cfg });
          if (!res.ok) return say(res.error, true);
          Object.assign(cfg, res.config); saved = JSON.stringify(cfg); touch();
          say("Saved. Tuners start and stop within a few seconds; channels that didn't change keep running. " + (res.note || ""));
        } catch (e) { say(e.message, true); }
      } }, "Save"), dirty),
      h("div", { class: "card" }, h("h3", {}, "HTTP streams"),
        h("div", { class: "grid" },
          lab("Port", inp(cfg.http, "port", String(hd.port || 8091), { number: true, w: "8em" })),
          lab("Public address", inp(cfg.http, "public_base_url", "e.g. https://tv.example.com"),
            "Only if players reach this server through another address (a reverse proxy, a domain name). Empty: whatever address the player used."),
          lab("Who can watch", allowIn, "Addresses or networks, one per line. Empty: your local network only.")),
        h("div", { class: "row" }, everyone, h("span", { class: "muted" }, "Only open it up for channels you've got the rights to pass on."))),
      h("div", { class: "card muted" }, "Scrambled channels only play if they're BISS and you've typed the key in: there's no decoder card support. " +
        "Channels from TV usually have MP2 or AC-3 audio (shown next to them once they're on): set whatever you feed them into to match."));
  }).catch((e) => box.replaceChildren(h("div", { class: "msg bad" }, e.message)));
  return [h("h2", {}, "Tuners"), box];
}


boot();
