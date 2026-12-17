"""The single-page review UI (served by `wayland-recall serve`).

Timeline, recall and the config editor for config.json, all in one page. Kept as
a Python string so the package needs no data-file plumbing.
"""

TITLE = "Recall"

HTML = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Recall — local activity reviewer</title>
<style>
  :root {
    --bg: #12121a; --panel: #1a1a24; --line: #2b2b38; --fg: #e7e7ef;
    --muted: #9a9aad; --accent: #7dd3a0; --warn: #f0c674; --err: #ef8080;
  }
  @media (prefers-color-scheme: light) {
    :root { --bg: #f6f6f9; --panel: #fff; --line: #ddd; --fg: #1b1b22; --muted: #666;
            --accent: #1f8a4c; --warn: #a06a00; --err: #b02020; }
  }
  * { box-sizing: border-box; }
  body { margin: 0; background: var(--bg); color: var(--fg); font: 15px/1.45 system-ui, sans-serif; }
  header { position: sticky; top: 0; background: var(--panel); border-bottom: 1px solid var(--line);
           padding: 10px 16px; display: flex; flex-wrap: wrap; gap: 12px; align-items: center; z-index: 5; }
  h1 { font-size: 17px; margin: 0 8px 0 0; letter-spacing: .02em; }
  .chips { display: flex; flex-wrap: wrap; gap: 6px; flex: 1 1 320px; }
  .chip { border: 1px solid var(--line); border-radius: 999px; padding: 2px 9px; font-size: 12.5px; color: var(--muted); }
  .chip b { color: var(--fg); font-weight: 600; }
  .chip.ok b { color: var(--accent); } .chip.warn b { color: var(--warn); } .chip.err b { color: var(--err); }
  .controls { display: flex; gap: 8px; align-items: center; }
  select, button { font: inherit; font-size: 13.5px; color: var(--fg); background: var(--panel);
                   border: 1px solid var(--line); border-radius: 7px; padding: 5px 10px; cursor: pointer; }
  button:hover { border-color: var(--accent); }
  button.ghost { color: var(--muted); }
  nav.tabs { display: flex; gap: 4px; padding: 10px 16px 0; }
  nav.tabs button { border-bottom-left-radius: 0; border-bottom-right-radius: 0; border-bottom-color: transparent; color: var(--muted); }
  nav.tabs button.on { color: var(--fg); border-color: var(--line); border-bottom-color: var(--panel); background: var(--panel); }
  main { padding: 16px; max-width: 1500px; }
  .job { display: flex; gap: 10px; align-items: center; margin: 12px 16px 0; padding: 8px 12px;
         background: var(--panel); border: 1px solid var(--line); border-radius: 8px; font-size: 13px; color: var(--muted); }
  .job progress { width: 220px; }
  .hidden { display: none !important; }
  .day { margin: 0 0 22px; }
  .day h2 { font-size: 14px; color: var(--muted); font-weight: 600; margin: 0 0 8px; position: sticky; top: 62px; }
  .grid { display: grid; gap: 8px; grid-template-columns: repeat(auto-fill, minmax(190px, 1fr)); }
  figure { margin: 0; background: var(--panel); border: 1px solid var(--line); border-radius: 8px; overflow: hidden; }
  figure img { width: 100%; display: block; aspect-ratio: 16/9; object-fit: cover; background: #000; cursor: zoom-in; }
  figcaption { padding: 3px 7px; font-size: 12px; color: var(--muted); display: flex; justify-content: space-between; }
  ol.recall { list-style: none; margin: 0; padding: 0; max-width: 900px; }
  ol.recall li { display: flex; gap: 14px; padding: 10px 12px; border-bottom: 1px solid var(--line); }
  ol.recall time { flex: 0 0 130px; color: var(--muted); font-variant-numeric: tabular-nums; font-size: 13px; padding-top: 2px; }
  ol.recall p { margin: 0; }
  .empty { color: var(--muted); padding: 30px 4px; }
  .cfgpath { color: var(--muted); font-size: 12.5px; margin: 0 0 12px; }
  fieldset.cfg { border: 1px solid var(--line); border-radius: 8px; background: var(--panel);
                 margin: 0 0 14px; padding: 6px 12px 10px; max-width: 820px; }
  fieldset.cfg legend { color: var(--muted); font-size: 12.5px; padding: 0 6px; }
  .cfgrow { display: grid; grid-template-columns: 1fr auto; gap: 2px 12px; align-items: center;
            padding: 6px 0; border-top: 1px solid var(--line); }
  .cfgrow:first-of-type { border-top: 0; }
  .cfgrow > label { display: grid; grid-template-columns: 210px minmax(0, 1fr); gap: 4px 12px; align-items: baseline; }
  .cfgn { color: var(--fg); font-size: 13.5px; }
  .cfgh { grid-column: 2; color: var(--muted); font-size: 12px; }
  .cfg input[type=text], .cfg input[type=number], .cfg input[type=password] {
    font: inherit; font-size: 13.5px; color: var(--fg); background: var(--bg);
    border: 1px solid var(--line); border-radius: 7px; padding: 4px 8px; width: 100%; }
  .cfg select { width: auto; }
  .cfg input[disabled], .cfg select[disabled] { opacity: .55; cursor: not-allowed; }
  .badge { font-size: 11.5px; border: 1px solid var(--line); border-radius: 999px;
           padding: 1px 7px; color: var(--warn); white-space: nowrap; }
  .cfgbar { display: flex; gap: 12px; align-items: center; margin: 0 0 20px; }
  #cfgmsg { color: var(--muted); font-size: 13px; }
  #cfgmsg.err { color: var(--err); }
  #lightbox { position: fixed; inset: 0; background: rgba(0,0,0,.86); display: flex; flex-direction: column;
              align-items: center; justify-content: center; gap: 10px; z-index: 20; padding: 20px; }
  #lightbox img { max-width: 96vw; max-height: 86vh; border-radius: 6px; }
  #lightbox span { color: #ddd; font-size: 13px; }
</style>
</head>
<body>
<header>
  <h1>Recall</h1>
  <div class="chips" id="chips"></div>
  <div class="controls">
    <label class="chip">Range
      <select id="days">
        <option value="1">today</option>
        <option value="3">3 days</option>
        <option value="7" selected>7 days</option>
        <option value="30">30 days</option>
      </select>
    </label>
    <button id="summarize" title="Send contact sheets to the VLM">Summarize</button>
    <button id="refresh">Refresh</button>
    <button id="shutdown" class="ghost" title="The server restarts on demand">Stop server</button>
  </div>
</header>
<nav class="tabs">
  <button data-tab="timeline" class="on">Timeline</button>
  <button data-tab="recall">Recall</button>
  <button data-tab="config">Config</button>
</nav>
<div id="job" class="job hidden"><progress id="bar" max="100" value="0"></progress><span id="jobmsg"></span></div>
<main>
  <section id="timeline"><p class="empty">Loading frames…</p></section>
  <section id="recall" class="hidden"><p class="empty">Loading recall…</p></section>
  <section id="config" class="hidden"><p class="empty">Loading config…</p></section>
</main>
<div id="lightbox" class="hidden"><img id="lightimg" alt="captured frame"><span id="lightcap"></span></div>
<script>
const $ = (id) => document.getElementById(id);
const esc = (s) => String(s).replace(/[&<>"]/g, (c) => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;"}[c]));
const days = () => Number($("days").value);
async function api(path, options) {
  const reply = await fetch(path, options);
  const data = await reply.json().catch(() => ({ error: reply.statusText }));
  if (!reply.ok || data.error) throw new Error(data.error || reply.statusText);
  return data;
}
const hhmmss = (ts) => new Date(ts * 1000).toLocaleTimeString();
const dayKey = (ts) => new Date(ts * 1000).toLocaleDateString(undefined, {weekday:"long", year:"numeric", month:"short", day:"numeric"});
const bytes = (n) => n > 1e9 ? (n/1e9).toFixed(1)+" GB" : n > 1e6 ? (n/1e6).toFixed(1)+" MB" : Math.round(n/1e3)+" kB";
const ago = (ts) => {
  if (!ts) return "never";
  const s = Math.round(Date.now()/1000 - ts);
  if (s < 60) return s + "s ago";
  if (s < 3600) return Math.round(s/60) + "m ago";
  if (s < 86400) return Math.round(s/3600) + "h ago";
  return Math.round(s/86400) + "d ago";
};

function chip(label, value, cls) {
  return `<span class="chip ${cls||""}">${label} <b>${value}</b></span>`;
}
async function refreshStatus() {
  try {
    const s = await api("/api/status");
    const d = s.daemon;
    const state = !d.alive ? "not running" : (d.paused_until > s.now ? "paused" : d.state);
    $("chips").innerHTML = [
      chip("daemon", state, !d.alive ? "err" : (d.state === "recording" ? "ok" : "warn")),
      chip("last frame", ago(s.last_ts), s.last_ts && s.now - s.last_ts < 300 ? "ok" : "warn"),
      chip("frames", s.frames + (d.frames_saved ? " (" + d.frames_saved + " this run)" : "")),
      chip("stored", bytes(s.bytes)),
      chip("summaries", s.summaries),
      chip("restore token", d.has_restore_token ? "saved" : "none", d.has_restore_token ? "ok" : "warn"),
      chip("vlm", s.vlm.model + (s.vlm.api_key ? " (keyed)" : "")),
      chip("server exits", Math.max(0, s.server.idle_timeout - s.server.idle_seconds).toFixed(0) + "s idle"),
    ].join("");
  } catch (err) {
    $("chips").innerHTML = chip("server", err.message, "err");
  }
}

async function loadTimeline() {
  const data = await api(`/api/frames?days=${days()}&limit=800`);
  const items = data.items.slice().sort((a, b) => b.ts - a.ts);
  if (!items.length) { $("timeline").innerHTML = '<p class="empty">No frames in this range yet.</p>'; return; }
  const groups = new Map();
  for (const item of items) {
    const key = dayKey(item.ts);
    if (!groups.has(key)) groups.set(key, []);
    groups.get(key).push(item);
  }
  $("timeline").innerHTML = [...groups].map(([day, frames]) => `
    <div class="day"><h2>${day} — ${frames.length} frames</h2><div class="grid">
    ${frames.map(f => `<figure><img loading="lazy" src="/api/thumb/${f.id}" alt="${hhmmss(f.ts)}"
        data-full="/api/frame/${f.id}" data-ts="${f.ts}"><figcaption><span>${hhmmss(f.ts)}</span>
        <span>${f.width}×${f.height} · ${bytes(f.bytes)}</span></figcaption></figure>`).join("")}
    </div></div>`).join("");
  for (const img of document.querySelectorAll("#timeline img")) {
    img.onclick = () => {
      $("lightimg").src = img.dataset.full;
      $("lightcap").textContent = new Date(img.dataset.ts * 1000).toLocaleString();
      $("lightbox").classList.remove("hidden");
    };
  }
}

async function loadRecall() {
  const data = await api(`/api/recall?days=${days()}`);
  if (!data.items.length) {
    $("recall").innerHTML = '<p class="empty">No summaries yet — press Summarize to run the VLM over the frames in this range.</p>';
    return;
  }
  $("recall").innerHTML = '<ol class="recall">' + data.items.map(([ts, summary]) => `
    <li><time>${new Date(ts*1000).toLocaleDateString(undefined, {month:"short", day:"numeric"})}<br>${hhmmss(ts)}</time>
    <p>${summary.replace(/[<>&]/g, (c) => ({"<":"&lt;",">":"&gt;","&":"&amp;"}[c]))}</p></li>`).join("") + "</ol>";
}

// ---- config page --------------------------------------------------------
function fieldInput(field) {
  const locked = field.env || field.readonly;
  if (field.choices.length) {
    const options = field.choices.map((choice) =>
      `<option ${choice === field.value ? "selected" : ""}>${esc(choice)}</option>`).join("");
    return `<select data-name="${field.name}" ${locked ? "disabled" : ""}>${options}</select>`;
  }
  if (field.type === "bool")
    return `<input type="checkbox" data-name="${field.name}" ${field.value ? "checked" : ""} ${locked ? "disabled" : ""}>`;
  const kind = field.type === "int" ? "number" : (field.name === "vlm_api_key" ? "password" : "text");
  return `<input type="${kind}" data-name="${field.name}" value="${esc(field.value)}" ${locked ? "disabled" : ""}>`;
}

function fieldRow(field) {
  const why = field.env ? `set by ${field.env}` : field.readonly ? "set when the server starts" : "";
  const note = [field.hint, why, field.default !== field.value ? `default ${field.default}` : ""]
    .filter(Boolean).map(esc).join(" · ");
  const badge = field.restart ? `<span class="badge">restart the ${field.restart}</span>` : "";
  return `<div class="cfgrow"><label><span class="cfgn">${esc(field.label)}</span>`
    + `${fieldInput(field)}<span class="cfgh">${note}</span></label>${badge}</div>`;
}

async function loadConfig() {
  try {
    const data = await api("/api/config");
    $("config").innerHTML = `<p class="cfgpath">${esc(data.path)} — saved here by this page; `
      + `the daemon and this server keep running until restarted.</p>`
      + data.sections.map((section) =>
          `<fieldset class="cfg"><legend>${esc(section.name)}</legend>`
          + section.fields.map(fieldRow).join("") + "</fieldset>").join("")
      + `<div class="cfgbar"><button id="cfgsave">Save</button><span id="cfgmsg"></span>`
      + `<button id="cfgreset" class="ghost">Restore defaults</button></div>`;
    $("cfgsave").onclick = () => saveConfig();
    $("cfgreset").onclick = () => resetConfig();
  } catch (err) {
    $("config").innerHTML = `<p class="empty">${esc(err.message)}</p>`;
  }
}

function formValues() {
  const values = {};
  for (const input of $("config").querySelectorAll("[data-name]")) {
    if (input.disabled) continue;
    if (input.type === "checkbox") values[input.dataset.name] = input.checked;
    else if (input.type === "number") values[input.dataset.name] = input.value === "" ? "" : Number(input.value);
    else values[input.dataset.name] = input.value;
  }
  return values;
}

async function resetConfig() {
  const defaults = {};
  for (const section of (await api("/api/config")).sections)
    for (const field of section.fields)
      if (!field.env && !field.readonly) defaults[field.name] = field.default;
  const values = {};
  for (const input of $("config").querySelectorAll("[data-name]"))
    if (!input.disabled) values[input.dataset.name] = defaults[input.dataset.name];
  await sendConfig(values, "defaults restored");
}

async function saveConfig() {
  await sendConfig(formValues(), "saved");
}

async function sendConfig(values, ok) {
  const box = $("cfgmsg");
  box.classList.remove("err");
  box.textContent = "saving…";
  let text, failed = false;
  try {
    const reply = await api("/api/config", {
      method: "POST", headers: {"Content-Type": "application/json"},
      body: JSON.stringify({values}),
    });
    const restart = reply.restart || {daemon: [], server: []};
    const scopes = [restart.daemon.length && "daemon", restart.server.length && "server"].filter(Boolean);
    text = scopes.length
      ? `${ok}; restart the ${scopes.join(" and ")} for ${restart.daemon.concat(restart.server).join(", ")}`
      : reply.changed.length ? `${ok}: ${reply.changed.join(", ")}` : ok;
  } catch (err) {
    text = `not saved: ${err.message}`;
    failed = true;
  }
  await loadConfig();
  const fresh = $("cfgmsg");
  fresh.textContent = text;
  fresh.classList.toggle("err", failed);
}

function showTab(name) {
  for (const b of document.querySelectorAll("nav.tabs button")) b.classList.toggle("on", b.dataset.tab === name);
  for (const section of ["timeline", "recall", "config"]) $(section).classList.toggle("hidden", section !== name);
  location.hash = name;
  if (name === "config") loadConfig();
}

async function loadAll() {
  try { await loadTimeline(); } catch (err) { $("timeline").innerHTML = `<p class="empty">${err.message}</p>`; }
  try { await loadRecall(); } catch (err) { $("recall").innerHTML = `<p class="empty">${err.message}</p>`; }
  refreshStatus();
}

let jobTimer = null;
async function summarize() {
  const button = $("summarize");
  button.disabled = true;
  $("job").classList.remove("hidden");
  $("jobmsg").textContent = "starting…";
  try {
    const started = await api("/api/summarize", {
      method: "POST", headers: {"Content-Type": "application/json"},
      body: JSON.stringify({days: days()}),
    });
    if (started.error) throw new Error(started.error);
    jobTimer = setInterval(() => pollJob(started.job), 2000);
    pollJob(started.job);
  } catch (err) {
    $("jobmsg").textContent = "summarize failed: " + err.message;
    button.disabled = false;
  }
}
async function pollJob(id) {
  const job = await api(`/api/job/${id}`);
  const p = job.progress || {};
  const pct = p.total ? Math.round(100 * p.done / p.total) : (job.state === "done" ? 100 : 5);
  $("job").classList.toggle("hidden", job.state === "done");
  $("bar").value = pct;
  $("jobmsg").textContent = `${job.state}: ${p.message || ""}` + (job.error ? " — " + job.error : "");
  if (job.state !== "running") {
    clearInterval(jobTimer);
    $("summarize").disabled = false;
    loadAll();
  }
}

$("refresh").onclick = loadAll;
$("summarize").onclick = summarize;
$("days").onchange = loadAll;
$("shutdown").onclick = async () => {
  await fetch("/api/shutdown", {method: "POST"});
  $("chips").innerHTML = chip("server", "stopped, restarts on demand", "warn");
};
$("lightbox").onclick = () => $("lightbox").classList.add("hidden");
document.onkeydown = (event) => { if (event.key === "Escape") $("lightbox").classList.add("hidden"); };
for (const button of document.querySelectorAll("nav.tabs button")) button.onclick = () => showTab(button.dataset.tab);

showTab(["recall", "config"].includes(location.hash.slice(1)) ? location.hash.slice(1) : "timeline");
loadAll();
setInterval(refreshStatus, 15000);  // also keeps the lazy server alive while the tab is open
</script>
</body>
</html>
"""
