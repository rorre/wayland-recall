"""The single-page review UI (served by `wayland-recall serve`).

Timeline, recall editing/deletion, the config editor and the live model-input
preview, all in one page. Kept as a Python string so the package needs no
data-file plumbing.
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
  select, button, input[type=datetime-local], input[type=text], input[type=number], textarea {
    font: inherit; font-size: 13.5px; color: var(--fg); background: var(--panel);
    border: 1px solid var(--line); border-radius: 7px; padding: 5px 10px;
  }
  select, button, input[type=datetime-local] { cursor: pointer; }
  button:hover { border-color: var(--accent); }
  button:disabled { opacity: .5; cursor: not-allowed; }
  button.ghost { color: var(--muted); }
  button.danger { color: var(--err); }
  button.danger:hover { border-color: var(--err); }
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
  .rbar { display: flex; flex-wrap: wrap; gap: 8px; align-items: center; margin: 0 0 14px; padding: 10px 12px;
          background: var(--panel); border: 1px solid var(--line); border-radius: 8px; font-size: 13px; }
  .rbar .rsep { color: var(--muted); margin-left: 6px; }
  .rbar input[type=datetime-local] { padding: 4px 6px; }
  .rday { margin: 0 0 22px; }
  .rday h2 { font-size: 14px; color: var(--muted); font-weight: 600; margin: 0 0 8px; display: flex;
             gap: 10px; align-items: center; position: sticky; top: 62px; z-index: 2; background: var(--bg); padding: 4px 0; }
  .rday h2 button { font-size: 12px; padding: 2px 8px; }
  ol.recall { list-style: none; margin: 0; padding: 0; max-width: 980px; }
  li.ritem { display: flex; gap: 10px; padding: 10px 10px; border-bottom: 1px solid var(--line); align-items: flex-start; }
  li.ritem .pick { margin-top: 4px; }
  li.ritem time { flex: 0 0 92px; color: var(--muted); font-variant-numeric: tabular-nums; font-size: 13px; padding-top: 2px; }
  li.ritem .body { flex: 1 1 auto; min-width: 0; }
  li.ritem .summary-text { margin: 0; }
  .samples { display: flex; flex-wrap: wrap; gap: 6px; margin-top: 7px; }
  .samples img { width: 126px; aspect-ratio: 16/9; object-fit: cover; border-radius: 5px; border: 1px solid var(--line);
                 background: #000; cursor: zoom-in; display: block; }
  li.ritem .actions { flex: 0 0 auto; display: flex; gap: 6px; }
  li.ritem .actions button { padding: 3px 8px; font-size: 12.5px; }
  .editbox { width: 100%; min-height: 58px; resize: vertical; background: var(--bg); }
  .edit-actions { display: flex; gap: 6px; margin-top: 6px; }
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
  .cfgviz { margin: 0 0 16px; padding: 12px 14px; max-width: 1000px; background: var(--panel);
            border: 1px solid var(--line); border-radius: 8px; }
  .cfgviz h3 { margin: 0 0 4px; font-size: 14px; }
  .cfgviz .viznote { color: var(--muted); font-size: 12.5px; margin: 0 0 10px; }
  .cfgviz .vizmeta { font-size: 13px; margin: 0 0 10px; }
  .cfgviz .vizblock { margin: 0 0 10px; }
  .cfgviz .vizlabel { color: var(--muted); font-size: 12px; text-transform: uppercase; letter-spacing: .04em; margin: 0 0 4px; }
  .cfgviz pre { margin: 0 0 10px; padding: 9px 10px; background: var(--bg); border: 1px solid var(--line);
                border-radius: 6px; white-space: pre-wrap; word-break: break-word; font-size: 12.5px; line-height: 1.4; }
  .vizsheet { margin: 0 0 12px; }
  .vizsheet-h { color: var(--muted); font-size: 12px; margin: 0 0 4px; }
  .vizgrid { display: grid; gap: 6px; }
  .vizgrid .tile { background: var(--bg); border: 1px dashed var(--line); border-radius: 4px; aspect-ratio: 1/1;
                   display: flex; align-items: flex-end; justify-content: flex-end; padding: 3px 5px;
                   color: var(--muted); font-size: 11px; font-variant-numeric: tabular-nums; }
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
  <section id="recall" class="hidden">
    <div class="rbar">
      <button id="delSel" class="danger" disabled>Delete selected (0)</button>
      <span class="rsep">Range</span>
      <input type="datetime-local" id="rangeFrom" step="60" aria-label="Delete range start">
      <span>→</span>
      <input type="datetime-local" id="rangeTo" step="60" aria-label="Delete range end">
      <button id="range15" class="ghost">15m</button>
      <button id="range1h" class="ghost">1h</button>
      <button id="rangeToday" class="ghost">Today</button>
      <button id="rangeFilter" class="ghost">This filter</button>
      <button id="delRange" class="danger">Delete range</button>
    </div>
    <div id="recallList"><p class="empty">Loading recall…</p></div>
  </section>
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
const hhmm = (ts) => new Date(ts * 1000).toLocaleTimeString([], {hour: "2-digit", minute: "2-digit"});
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
const pad2 = (n) => String(n).padStart(2, "0");
function localInput(ts) {
  const d = new Date(ts * 1000);
  return `${d.getFullYear()}-${pad2(d.getMonth()+1)}-${pad2(d.getDate())}T${pad2(d.getHours())}:${pad2(d.getMinutes())}`;
}
function localTs(value) {
  if (!value) return null;
  const t = new Date(value).getTime();
  return Number.isFinite(t) ? t / 1000 : null;
}
function dayStart(ts) {
  const d = new Date(ts * 1000);
  return new Date(d.getFullYear(), d.getMonth(), d.getDate()).getTime() / 1000;
}
function dayEnd(ts) {
  const d = new Date(ts * 1000);
  return new Date(d.getFullYear(), d.getMonth(), d.getDate() + 1).getTime() / 1000;
}

let recallEntries = [];
let selectedRecall = new Set();
let editingId = null;
let configPrompt = "";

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
    <div class="day"><h2>${esc(day)} — ${frames.length} frames</h2><div class="grid">
    ${frames.map(f => `<figure><img loading="lazy" src="/api/thumb/${f.id}" alt="${hhmmss(f.ts)}"
        data-full="/api/frame/${f.id}" data-ts="${f.ts}"><figcaption><span>${hhmmss(f.ts)}</span>
        <span>${f.width}×${f.height} · ${bytes(f.bytes)}</span></figcaption></figure>`).join("")}
    </div></div>`).join("");
  for (const img of document.querySelectorAll("#timeline img")) {
    img.onclick = () => openLightbox(img.dataset.full, img.dataset.ts);
  }
}
function openLightbox(src, ts) {
  $("lightimg").src = src;
  $("lightcap").textContent = new Date(Number(ts) * 1000).toLocaleString();
  $("lightbox").classList.remove("hidden");
}

// ---- recall: preview, edit, delete -------------------------------------
function sampleHTML(samples) {
  if (!samples || !samples.length) return "";
  return '<div class="samples">' + samples.map((s) =>
    `<img loading="lazy" src="${esc(s.url)}" alt="sample screenshot" data-full="${esc(s.url)}" data-ts="${s.ts}">`
  ).join("") + "</div>";
}
function entryHTML(e) {
  const editing = editingId === e.id;
  const checked = selectedRecall.has(e.id) ? "checked" : "";
  return `<li class="ritem" data-id="${e.id}">
    <input type="checkbox" class="pick" data-id="${e.id}" aria-label="Select summary" ${checked} ${editing ? "disabled" : ""}>
    <time title="${new Date(e.end_ts * 1000).toLocaleString()}">${hhmm(e.start_ts)}</time>
    <div class="body">
      ${editing
        ? `<textarea class="editbox" id="edit-${e.id}" rows="3">${esc(e.summary)}</textarea>
           <div class="edit-actions"><button class="save" data-id="${e.id}">Save</button>
           <button class="ghost cancel" data-id="${e.id}">Cancel</button></div>`
        : `<p class="summary-text">${esc(e.summary)}</p>${sampleHTML(e.samples)}`}
    </div>
    <div class="actions">${editing ? "" : `<button class="ghost edit" data-id="${e.id}">Edit</button>
      <button class="ghost danger del" data-id="${e.id}">Delete</button>`}</div>
  </li>`;
}
function updateSelectionUI() {
  const button = $("delSel");
  if (!button) return;
  button.textContent = `Delete selected (${selectedRecall.size})`;
  button.disabled = selectedRecall.size === 0;
}
function renderRecall() {
  const box = $("recallList");
  if (!recallEntries.length) {
    box.innerHTML = '<p class="empty">No summaries yet — press Summarize to run the VLM over the frames in this range.</p>';
    updateSelectionUI();
    return;
  }
  const groups = new Map();
  for (const entry of recallEntries) {
    const key = dayKey(entry.start_ts);
    if (!groups.has(key)) groups.set(key, []);
    groups.get(key).push(entry);
  }
  box.innerHTML = [...groups].map(([day, entries]) => `
    <div class="rday">
      <h2>${esc(day)} — ${entries.length} summaries
        <button class="ghost danger daydel" data-day="${entries[0].start_ts}">Delete day</button>
      </h2>
      <ol class="recall">${entries.map(entryHTML).join("")}</ol>
    </div>`).join("");
  updateSelectionUI();
}
async function loadRecall() {
  const data = await api(`/api/recall?days=${days()}`);
  recallEntries = data.entries || (data.items || []).map(([ts, summary], index) => ({
    id: index, start_ts: ts, end_ts: ts, summary, samples: [],
  }));
  selectedRecall = new Set();
  editingId = null;
  renderRecall();
}
async function saveEdit(id) {
  const box = document.getElementById(`edit-${id}`);
  if (!box) return;
  const text = box.value.trim();
  if (!text) { alert("Summary cannot be empty."); return; }
  try {
    await api(`/api/summary/${id}`, {
      method: "POST", headers: {"Content-Type": "application/json"},
      body: JSON.stringify({summary: text}),
    });
    editingId = null;
    await loadRecall();
    refreshStatus();
  } catch (err) {
    alert("Save failed: " + err.message);
  }
}
async function confirmAndDelete(payload, label) {
  try {
    const preview = await api("/api/summaries/delete", {
      method: "POST", headers: {"Content-Type": "application/json"},
      body: JSON.stringify({...payload, dry_run: true}),
    });
    if (!preview.count) { alert("No summaries match that selection."); return; }
    const span = preview.first != null
      ? `\n${new Date(preview.first * 1000).toLocaleString()} – ${new Date((preview.last ?? preview.first) * 1000).toLocaleString()}`
      : "";
    const noun = preview.count === 1 ? "summary" : "summaries";
    if (!confirm(`${label}: delete ${preview.count} ${noun}?${span}\n\nFrames stay in the timeline and can be re-summarized later.`)) return;
    await api("/api/summaries/delete", {
      method: "POST", headers: {"Content-Type": "application/json"},
      body: JSON.stringify(payload),
    });
    await loadRecall();
    refreshStatus();
  } catch (err) {
    alert("Delete failed: " + err.message);
  }
}
function deleteSelected() {
  if (!selectedRecall.size) return;
  confirmAndDelete({ids: [...selectedRecall]}, "Delete selected");
}
function deleteDay(ts) {
  confirmAndDelete({since: dayStart(ts), until: dayEnd(ts)}, "Delete day");
}
function setRangePreset(kind) {
  const now = Date.now() / 1000;
  let from = now, to = now;
  if (kind === "15m") from = now - 15 * 60;
  else if (kind === "1h") from = now - 3600;
  else if (kind === "today") from = dayStart(now);
  else if (kind === "filter") from = now - days() * 86400;
  $("rangeFrom").value = localInput(from);
  $("rangeTo").value = localInput(to);
}
function deleteRange() {
  const since = localTs($("rangeFrom").value);
  const until = localTs($("rangeTo").value);
  if (since === null || until === null) { alert("Set both range endpoints."); return; }
  if (until <= since) { alert("Range end must be after the start."); return; }
  confirmAndDelete({since, until}, "Delete range");
}
$("recall").addEventListener("click", (event) => {
  const img = event.target.closest(".samples img");
  if (img) { openLightbox(img.dataset.full, img.dataset.ts); return; }
  const button = event.target.closest("button");
  if (!button) return;
  const id = Number(button.dataset.id);
  if (button.classList.contains("edit")) { editingId = id; renderRecall(); const box = document.getElementById(`edit-${id}`); if (box) box.focus(); }
  else if (button.classList.contains("cancel")) { editingId = null; renderRecall(); }
  else if (button.classList.contains("save")) saveEdit(id);
  else if (button.classList.contains("del")) confirmAndDelete({ids: [id]}, "Delete summary");
  else if (button.classList.contains("daydel")) deleteDay(Number(button.dataset.day));
});
$("recall").addEventListener("change", (event) => {
  const box = event.target.closest("input.pick");
  if (!box) return;
  const id = Number(box.dataset.id);
  if (box.checked) selectedRecall.add(id); else selectedRecall.delete(id);
  updateSelectionUI();
});
$("recall").addEventListener("keydown", (event) => {
  const box = event.target.closest("textarea.editbox");
  if (!box) return;
  const id = Number(box.id.replace("edit-", ""));
  if (event.key === "Escape") { editingId = null; renderRecall(); }
  else if (event.key === "Enter" && (event.ctrlKey || event.metaKey)) { event.preventDefault(); saveEdit(id); }
});
$("delSel").onclick = deleteSelected;
$("delRange").onclick = deleteRange;
$("range15").onclick = () => setRangePreset("15m");
$("range1h").onclick = () => setRangePreset("1h");
$("rangeToday").onclick = () => setRangePreset("today");
$("rangeFilter").onclick = () => setRangePreset("filter");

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
function cfgNum(name, fallback) {
  const input = $("config").querySelector(`[data-name="${name}"]`);
  if (!input) return fallback;
  const value = Number(input.value);
  return Number.isFinite(value) && input.value !== "" ? value : fallback;
}
function renderModelPreview() {
  const box = $("cfgviz");
  if (!box) return;
  const cols = Math.max(1, Math.min(10, Math.round(cfgNum("sheet_columns", 3))));
  const maxFrames = Math.max(1, Math.min(300, Math.round(cfgNum("summary_max_frames", 27))));
  const tileWidth = Math.max(64, Math.round(cfgNum("sheet_tile_width", 640)));
  const histCount = Math.max(0, Math.min(50, Math.round(cfgNum("history_count", 5))));
  const histAge = Math.max(1, Math.round(cfgNum("history_max_age_minutes", 60)));
  const sampleCount = Math.max(1, Math.round(cfgNum("samples_per_summary", 3)));
  const tilesPerSheet = cols * cols;
  const sheetCount = Math.max(1, Math.ceil(maxFrames / tilesPerSheet));
  const prompt = (configPrompt || "").replace(/__MAX_SAMPLES__/g, String(sampleCount));
  const tileSize = Math.max(42, Math.min(84, Math.round(tileWidth / 9)));

  let sheetsHTML = "";
  for (let s = 0; s < sheetCount; s++) {
    const count = Math.min(tilesPerSheet, maxFrames - s * tilesPerSheet);
    const tiles = [];
    for (let t = 0; t < count; t++) {
      const seconds = Math.round(t * 300 / Math.max(1, maxFrames));
      tiles.push(`<div class="tile" title="tile ${t}"><span>${pad2(Math.floor(seconds / 60))}:${pad2(seconds % 60)}</span></div>`);
    }
    sheetsHTML += `<div class="vizsheet"><div class="vizsheet-h">Sheet ${s} — text label + placeholder grid (${count} tile(s))</div>
      <div class="vizgrid" style="grid-template-columns: repeat(${cols}, minmax(0, 1fr)); max-width: ${cols * tileSize + (cols - 1) * 6}px">${tiles.join("")}</div></div>`;
  }

  let historyHTML;
  if (histCount === 0) {
    historyHTML = '<pre class="vizhistory">(no history text is sent: history_count is 0)</pre>';
  } else {
    const lines = ["Previous activity summaries (context only; do not repeat them):"];
    for (let i = histCount; i >= 1; i--) {
      lines.push(`- 2026-12-17 10:${pad2(i)}:00: Example prior activity summary`);
    }
    historyHTML = `<pre class="vizhistory">${esc(lines.join("\\n"))}</pre>
      <p class="viznote">Example: up to ${histCount} prior summaries within ${histAge} min before the block start.</p>`;
  }

  box.innerHTML = `<h3>Model input preview (placeholders only)</h3>
    <p class="viznote">No screenshots, database rows or VLM calls are used. This mirrors how the current form values would be sent.</p>
    <p class="vizmeta">One VLM request per block: up to ${maxFrames} sampled frame(s) → ${sheetCount} contact sheet(s) of up to ${tilesPerSheet} tile(s) (${cols}×${cols}); tiles are ${tileWidth} px wide; blocks split on &gt;${cfgNum("sheet_gap_seconds", 300)}s gaps or 15 min; up to ${sampleCount} evidence sample(s) kept per summary.</p>
    <div class="vizblock"><div class="vizlabel">1 · Prompt text</div><pre>${esc(prompt)}</pre></div>
    <div class="vizblock"><div class="vizlabel">2 · History text block</div>${historyHTML}</div>
    <div class="vizblock"><div class="vizlabel">3 · Contact sheets (image content represented by placeholder squares)</div>${sheetsHTML}</div>`;
}
async function loadConfig() {
  try {
    const data = await api("/api/config");
    configPrompt = data.prompt_template || "";
    $("config").innerHTML = `<p class="cfgpath">${esc(data.path)} — saved here by this page; `
      + `the daemon and this server keep running until restarted.</p>`
      + data.sections.map((section) =>
          `<fieldset class="cfg"><legend>${esc(section.name)}</legend>`
          + section.fields.map(fieldRow).join("") + "</fieldset>").join("")
      + `<div id="cfgviz" class="cfgviz"></div>`
      + `<div class="cfgbar"><button id="cfgsave">Save</button><span id="cfgmsg"></span>`
      + `<button id="cfgreset" class="ghost">Restore defaults</button></div>`;
    $("cfgsave").onclick = () => saveConfig();
    $("cfgreset").onclick = () => resetConfig();
    renderModelPreview();
  } catch (err) {
    $("config").innerHTML = `<p class="empty">${esc(err.message)}</p>`;
  }
}
$("config").addEventListener("input", renderModelPreview);
$("config").addEventListener("change", renderModelPreview);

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
  try { await loadTimeline(); } catch (err) { $("timeline").innerHTML = `<p class="empty">${esc(err.message)}</p>`; }
  try { await loadRecall(); } catch (err) { $("recallList").innerHTML = `<p class="empty">${esc(err.message)}</p>`; }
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
