"use strict";

const $ = (id) => document.getElementById(id);
const DAILY_QUOTA = 750 * 1e9;

const state = {
  meta: null,          // torrent whose files are being picked
  waitId: null,        // link whose file list is being worked out
  selected: new Set(),
  open: new Set(),     // job ids whose file list is expanded
  speed: {},           // job id -> {t, bytes, rate}
  timer: null,
  me: null,            // {user, role, folder, default_dest}
  dests: [],           // this user's own destinations
  jobs: [],            // last poll's transfers
  filter: "all",       // transfers tab
};

// ------------------------------------------------------------------ helpers

function el(tag, attrs, ...kids) {
  const n = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs || {})) {
    if (v === null || v === undefined || v === false) continue;
    if (k === "class") n.className = v;
    else if (k.startsWith("on")) n.addEventListener(k.slice(2), v);
    else if (k === "text") n.textContent = v;
    else n.setAttribute(k, v === true ? "" : v);
  }
  for (const kid of kids.flat()) {
    if (kid === null || kid === undefined || kid === false) continue;
    n.append(kid instanceof Node ? kid : document.createTextNode(String(kid)));
  }
  return n;
}

function fmtBytes(n) {
  if (!n) return "0 B";
  const u = ["B", "KB", "MB", "GB", "TB"];
  let i = 0;
  while (n >= 1024 && i < u.length - 1) { n /= 1024; i++; }
  return `${n.toFixed(n >= 100 || i === 0 ? 0 : n >= 10 ? 1 : 2)} ${u[i]}`;
}

function fmtDur(s) {
  if (!isFinite(s) || s < 0) return "—";
  s = Math.round(s);
  const h = Math.floor(s / 3600), m = Math.floor((s % 3600) / 60);
  if (h) return `${h}h ${m}m`;
  if (m) return `${m}m ${s % 60}s`;
  return `${s}s`;
}

function show(node, msg) {
  node.textContent = msg || "";
  node.hidden = !msg;
}

async function api(method, path, body) {
  const opt = { method, headers: { "X-Requested-With": "drivestream" }, credentials: "same-origin" };
  if (body !== undefined) {
    opt.headers["Content-Type"] = "application/json";
    opt.body = JSON.stringify(body);
  }
  let res;
  try {
    res = await fetch(path, opt);
  } catch (e) {
    throw new Error("Can't reach the server.");
  }
  let data = {};
  try { data = await res.json(); } catch (e) { /* empty body */ }
  if (res.status === 401 && path !== "api/login") {
    signedOut();
    throw new Error(data.error || "Please sign in.");
  }
  if (!res.ok) throw new Error(data.error || `Request failed (${res.status}).`);
  return data;
}

// --------------------------------------------------------------------- auth

function signedOut() {
  clearTimeout(state.timer);
  state.me = null;
  $("app").hidden = true;
  $("login").hidden = false;
  ($("username").value ? $("pw") : $("username")).focus();
}

const isAdmin = () => state.me && state.me.role === "admin";
const rootLabel = () => (state.me && state.me.folder ? "Your folder" : "My Drive");

async function signedIn() {
  const me = await api("GET", "api/me");
  state.me = me;
  $("login").hidden = true;
  $("app").hidden = false;
  $("who").replaceChildren(me.user, isAdmin() ? el("span", { class: "role", text: "admin" }) : "");
  $("avatar").textContent = me.user.slice(0, 1).toUpperCase();
  $("pw-user").value = me.user;
  for (const n of document.querySelectorAll(".admin-only")) n.hidden = !isAdmin();
  loadDests();
  route();
  oauthReturn();
  if (!$("dest").value) $("dest").value = me.default_dest || "";
  loadCapabilities();
  poll();
}

$("login-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  const btn = $("login-btn");
  btn.disabled = true;
  show($("login-error"));
  try {
    await api("POST", "api/login", { username: $("username").value.trim(), password: $("pw").value,
      remember: $("remember").checked });
    $("pw").value = "";
    await signedIn();
  } catch (err) {
    show($("login-error"), err.message);
  } finally {
    btn.disabled = false;
  }
});

$("logout").addEventListener("click", async () => {
  try { await api("POST", "api/logout", {}); } catch (e) { /* signed out anyway */ }
  signedOut();
});

// ------------------------------------------------------------ add a torrent

$("tfile").addEventListener("change", () => {
  const f = $("tfile").files[0];
  $("tfile-name").textContent = f ? f.name : "";
  if (f) $("link").value = "";
});

$("link").addEventListener("input", () => {
  if ($("link").value.trim()) { $("tfile").value = ""; $("tfile-name").textContent = ""; }
});

function readB64(file) {
  return new Promise((resolve, reject) => {
    const r = new FileReader();
    r.onload = () => resolve(String(r.result).split(",")[1] || "");
    r.onerror = () => reject(new Error("That file could not be read."));
    r.readAsDataURL(file);
  });
}

$("add-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  show($("add-error"));
  const file = $("tfile").files[0];
  const link = $("link").value.trim();
  if (!file && !link) return show($("add-error"), "Paste a magnet link or choose a .torrent file.");
  if (file && file.size > 10 * 1024 * 1024) return show($("add-error"), "That .torrent file is over 10 MB.");
  $("add-btn").disabled = true;
  try {
    const body = file ? { torrent_b64: await readB64(file) } : { link, mode: $("mode").value };
    const { id } = await api("POST", "api/add", body);
    if (state.meta && state.meta.id !== id) discardPicked();
    state.waitId = id;
    $("add-form").hidden = true;
    $("meta-wait").hidden = false;
    $("meta-status").textContent = "";
    waitMeta(id);
  } catch (err) {
    show($("add-error"), err.message);
  } finally {
    $("add-btn").disabled = false;
  }
});

const KIND = { torrent: "Torrent", url: "Link", ytdlp: "Video", gdrive: "Drive", mega: "Mega", rclone: "rclone" };
const WAITING = {
  torrent: "Fetching the torrent's file list…", url: "Checking the link…", ytdlp: "Reading the video page…",
  gdrive: "Reading the Google Drive link…", mega: "Reading the Mega link…", rclone: "Listing the rclone path…",
};

async function waitMeta(id) {
  const started = Date.now();
  while (state.waitId === id) {
    try {
      const m = await api("GET", `api/meta?id=${id}`);
      if (state.waitId !== id) return;
      if (m.ready) {
        state.waitId = null;
        resetAdd();
        return openPicker(m);
      }
      if (m.error) {
        state.waitId = null;
        resetAdd();
        return show($("add-error"), m.error);
      }
      $("meta-label").textContent = WAITING[m.kind] || "Fetching the file list…";
      const secs = Math.round((Date.now() - started) / 1000);
      $("meta-status").textContent = m.kind === "torrent" ? `${m.peers || 0} peers · ${secs}s` : `${secs}s`;
    } catch (err) {
      if (state.waitId !== id) return;
      state.waitId = null;
      resetAdd();
      return show($("add-error"), err.message);
    }
    await new Promise((r) => setTimeout(r, 2000));
  }
}

function resetAdd() {
  $("meta-wait").hidden = true;
  $("add-form").hidden = false;
}

$("meta-cancel").addEventListener("click", () => {
  const id = state.waitId;
  state.waitId = null;
  resetAdd();
  if (id) api("POST", "api/discard", { id }).catch(() => {});
});

// --------------------------------------------------------------- file picker

function openPicker(m) {
  state.meta = m;
  state.selected = new Set(m.files.map((f) => f.id));
  $("t-name").textContent = m.name;
  const sizeText = m.unknown_sizes ? (m.total ? `at least ${fmtBytes(m.total)}` : "size unknown") : fmtBytes(m.total);
  $("t-sum").textContent = `${KIND[m.kind] || m.kind} · ${m.files.length} ${m.kind === "ytdlp" ? "video" : "file"}${m.files.length === 1 ? "" : "s"} · ${sizeText}`;
  $("quality-box").hidden = !m.qualities;
  if (m.qualities) {
    $("quality").replaceChildren(...m.qualities.map((q) => el("option", { value: q.value, text: q.label })));
  }
  $("filter").value = "";
  $("filter").hidden = $("all").parentElement.hidden = m.files.length < 2;
  $("link").value = "";
  $("tfile").value = "";
  $("tfile-name").textContent = "";
  show($("pick-error"));
  $("browser").hidden = true;
  state.archiveFor = null;          // a new transfer needs a new Internet Archive item name
  fillTargets();
  $("pick-card").hidden = false;
  renderFiles();
  go("new");
  $("pick-card").scrollIntoView({ behavior: "smooth", block: "start" });
}

function visibleFiles() {
  const q = $("filter").value.trim().toLowerCase();
  return state.meta.files.filter((f) => !q || f.path.toLowerCase().includes(q));
}

function renderFiles() {
  const box = $("files");
  const vis = visibleFiles();
  box.replaceChildren(...(vis.length ? vis.map((f) => {
    const cb = el("input", { type: "checkbox" });
    cb.checked = state.selected.has(f.id);
    cb.addEventListener("change", () => {
      cb.checked ? state.selected.add(f.id) : state.selected.delete(f.id);
      renderSummary();
    });
    return el("label", { class: "file", role: "listitem" }, cb,
      el("span", { class: "path", text: f.path }),
      el("span", { class: "size", text: f.length === null ? "?" : fmtBytes(f.length) }));
  }) : [el("div", { class: "none", text: "No files match." })]));
  renderSummary();
}

function renderSummary() {
  const m = state.meta;
  const vis = visibleFiles();
  const picked = m.files.filter((f) => state.selected.has(f.id));
  const bytes = picked.reduce((a, f) => a + (f.length || 0), 0);
  const unknown = picked.some((f) => f.length === null);
  $("all").checked = vis.length > 0 && vis.every((f) => state.selected.has(f.id));
  $("sel-sum").textContent = `${picked.length} of ${m.files.length} selected · ${unknown ? "≥ " : ""}${fmtBytes(bytes)}`;
  $("start").disabled = picked.length === 0;
  show($("quota-warn"), bytes > DAILY_QUOTA
    ? "That's more than Google's ~750 GB daily upload limit. The transfer will stop when the limit is hit; retry the rest the next day."
    : "");
}

$("filter").addEventListener("input", renderFiles);

$("all").addEventListener("change", () => {
  for (const f of visibleFiles()) $("all").checked ? state.selected.add(f.id) : state.selected.delete(f.id);
  renderFiles();
});

function discardPicked() {
  if (!state.meta) return;
  api("POST", "api/discard", { id: state.meta.id }).catch(() => {});
  state.meta = null;
  $("pick-card").hidden = true;
}

$("pick-cancel").addEventListener("click", discardPicked);

$("start").addEventListener("click", async () => {
  const m = state.meta;
  if (!m) return;
  show($("pick-error"));
  $("start").disabled = true;
  try {
    const ids = m.files.filter((f) => state.selected.has(f.id)).map((f) => f.id);
    await api("POST", "api/jobs", { id: m.id, file_ids: ids, dest: $("dest").value, target: $("target").value || undefined,
      quality: m.qualities ? $("quality").value : undefined });
    state.meta = null;
    $("pick-card").hidden = true;
    setFilter("active");
    go("transfers");
    poll();
  } catch (err) {
    show($("pick-error"), err.message);
    $("start").disabled = false;
  }
});

// ----------------------------------------------------------- folder browser

$("browse").addEventListener("click", () => {
  if (!$("browser").hidden) { $("browser").hidden = true; return; }
  $("browser").hidden = false;
  browse($("dest").value.trim());
});

async function browse(path) {
  const box = $("browser");
  box.replaceChildren(el("div", { class: "dirs" }, el("div", { class: "none", text: "Loading…" })));
  let res;
  try {
    const t = $("target").value;
    res = await api("GET", `api/dirs?path=${encodeURIComponent(path)}${t ? `&target=${encodeURIComponent(t)}` : ""}`);
  } catch (err) {
    if (path) return browse("");     // folder doesn't exist yet: show the top level
    box.replaceChildren(el("div", { class: "dirs" }, el("div", { class: "none", text: err.message })));
    return;
  }
  const parts = res.path ? res.path.split("/") : [];
  const crumbs = el("div", { class: "crumbs" },
    el("button", { type: "button", text: currentTarget() ? currentTarget().label : rootLabel(), onclick: () => browse("") }));
  parts.forEach((p, i) => {
    crumbs.append(el("span", { class: "sep", text: "/" }),
      el("button", { type: "button", text: p, onclick: () => browse(parts.slice(0, i + 1).join("/")) }));
  });
  crumbs.append(el("span", { class: "spacer" }),
    el("button", { type: "button", class: "small primary", text: "Use this folder",
      onclick: () => { $("dest").value = res.path; box.hidden = true; } }));
  const dirs = el("div", { class: "dirs" }, res.dirs.length
    ? res.dirs.map((d) => el("button", { type: "button", text: `📁 ${d}`,
        onclick: () => browse(res.path ? `${res.path}/${d}` : d) }))
    : el("div", { class: "none", text: "No folders inside." }));
  box.replaceChildren(crumbs, dirs);
}

// ---------------------------------------------------------------- transfers

const LABEL = {
  queued: "Queued", running: "Streaming", done: "Done", failed: "Failed",
  partial: "Partly done", cancelled: "Cancelled", interrupted: "Interrupted",
};

function jobBytes(j) {
  let total = 0, done = 0;
  for (const f of j.files) {
    total += f.length || 0;
    done += f.status === "done" ? (f.length || f.done || 0) : (f.done || 0);
  }
  return { total, done };
}

function jobSpeed(j, done) {
  const now = Date.now() / 1000;
  const s = state.speed[j.id];
  if (j.status !== "running") { delete state.speed[j.id]; return null; }
  if (!s) { state.speed[j.id] = { t: now, bytes: done, rate: null }; return null; }
  const dt = now - s.t;
  if (dt >= 1.5) {
    const inst = Math.max(0, (done - s.bytes) / dt);
    s.rate = s.rate === null ? inst : s.rate * 0.6 + inst * 0.4;
    s.t = now;
    s.bytes = done;
  }
  return s.rate;
}

function fileState(f) {
  if (f.status === "running") {
    if (f.phase && f.phase !== "streaming") {
      return f.length ? `${f.phase} · ${Math.floor((f.done / f.length) * 100)}%` : f.phase;
    }
    return f.length ? `${Math.floor((f.done / f.length) * 100)}%` : fmtBytes(f.done || 0);
  }
  if (f.status === "done") return `Done · ${fmtBytes(f.length || f.done)}` + (f.repaired ? ` · ${f.repaired} repaired` : "");
  return LABEL[f.status] || f.status;
}

function renderJob(j) {
  const { total, done } = jobBytes(j);
  const pct = total ? (done / total) * 100 : (j.status === "done" ? 100 : 0);
  const rate = jobSpeed(j, done);
  const repaired = j.files.reduce((a, f) => a + (f.repaired || 0), 0);
  const nDone = j.files.filter((f) => f.status === "done").length;
  const running = j.files.find((f) => f.status === "running");
  const status = j.cancelling ? "cancelling" : j.status;

  const actions = el("div", { class: "job-actions" });
  if (j.status === "queued" || j.status === "running") {
    actions.append(el("button", { type: "button", class: "small danger", text: j.cancelling ? "Cancelling…" : "Cancel",
      disabled: j.cancelling, onclick: () => jobAction("cancel", j.id) }));
  } else {
    if (j.status !== "done") actions.append(el("button", { type: "button", class: "small", text: "Retry",
      onclick: () => jobAction("retry", j.id) }));
    actions.append(el("button", { type: "button", class: "small ghost", text: "Remove",
      onclick: () => jobAction("remove", j.id) }));
  }

  const stats = el("div", { class: "stats" },
    el("span", {}, el("b", { text: fmtBytes(done) }), total ? ` of ${fmtBytes(total)}` : ""),
    j.files.length > 1 ? el("span", { text: `${nDone} / ${j.files.length} files` }) : null,
    j.status === "running" && rate !== null ? el("span", {}, el("b", { text: `${fmtBytes(rate)}/s` })) : null,
    j.status === "running" && rate && total > done ? el("span", { text: `ETA ${fmtDur((total - done) / rate)}` }) : null,
    j.status === "running" && j.peers ? el("span", { text: `${j.peers.active} peers (${j.peers.seeders} seeds)` }) : null,
    repaired ? el("span", { text: `${repaired} piece${repaired === 1 ? "" : "s"} repaired` }) : null);

  const det = el("details", { class: "job-files" });
  det.open = state.open.has(j.id);
  det.addEventListener("toggle", () => { det.open ? state.open.add(j.id) : state.open.delete(j.id); });
  det.append(el("summary", { text: running ? `Now: ${running.path}` : (j.files.length > 1 ? "Files" : "Details") }),
    el("div", { class: "flist" }, j.files.map((f) => el("div", { class: "frow" },
      el("span", { class: "fpath", text: f.remote }),
      el("span", { class: "fstate" }, fileState(f), f.url ? el("a", { href: f.url, target: "_blank", rel: "noopener noreferrer",
        class: "flink", text: "Download" }) : null),
      f.error ? el("span", { class: "ferr", text: f.error }) : null))));

  const fill = el("span");
  const foot = downloadFoot(j);
  fill.style.width = `${pct.toFixed(2)}%`;   // via CSSOM: the CSP forbids style="" attributes

  return el("article", { class: "card job" },
    el("div", { class: "job-head" },
      el("div", { class: "job-title" },
        el("h3", {}, el("span", { class: "kind", text: KIND[j.kind || "torrent"] || j.kind }), j.name, " ", el("span", { class: `pill ${j.status}`, text: status === "cancelling" ? "Cancelling" : LABEL[j.status] || j.status })),
        el("div", { class: "muted", text: `→ ${j.target_label ? j.target_label + (j.dest ? ` / ${j.dest}` : "") : (j.dest || rootLabel())}`
          + (isAdmin() && j.owner ? ` · by ${j.owner}` : "") })),
      actions),
    el("div", { class: `bar ${j.status}` }, fill),
    stats,
    j.error ? el("p", { class: "error", text: j.error }) : null,
    det,
    foot);
}

const DL_ICON = '<path d="M12 4v11M7 10l5 5 5-5M5 20h14"/>';

function hostName(url) {
  try { return new URL(url).hostname.replace(/^www\./, ""); } catch (e) { return ""; }
}

// The big Download button under a finished transfer: one link opens it, several open the file list.
function downloadFoot(j) {
  if (["queued", "running"].includes(j.status)) return null;
  const urls = [...new Set(j.files.map((f) => f.url).filter(Boolean))];
  if (!urls.length) return null;
  const icon = el("span", { class: "dl-icon" });
  icon.innerHTML = `<svg class="ico" viewBox="0 0 24 24" aria-hidden="true">${DL_ICON}</svg>`;
  const btn = urls.length === 1
    ? el("a", { href: urls[0], target: "_blank", rel: "noopener noreferrer", class: "dl-btn" }, icon, "Download")
    : el("button", { type: "button", class: "dl-btn", onclick: () => {
        state.open.add(j.id); renderTransfers(); renderDashboard();
      } }, icon, `Download ${urls.length} files`);
  const hosts = [...new Set(urls.map(hostName).filter(Boolean))];
  const pending = j.target_type === "archive"
    ? "archive.org can take a few hours to process new uploads before the link works" : "";
  return el("div", { class: "job-foot" },
    el("div", { class: "dl-info" },
      el("span", { class: "dl-host", text: hosts.join(", ") }),
      pending ? el("span", { class: "muted small-text", text: pending }) : null),
    btn);
}

async function jobAction(action, id) {
  try {
    await api("POST", `api/jobs/${action}`, { id });
  } catch (err) {
    alert(err.message);
  }
  poll();
}

// jobs grouped for the tabs and the dashboard
const GROUP = { queued: "active", running: "active", done: "done", failed: "problem", partial: "problem",
  interrupted: "problem", cancelled: "other" };

function renderTransfers() {
  const jobs = state.jobs;
  const counts = { all: jobs.length, active: 0, done: 0, problem: 0 };
  for (const j of jobs) if (counts[GROUP[j.status]] !== undefined) counts[GROUP[j.status]]++;
  for (const k of Object.keys(counts)) $(`c-${k}`).textContent = counts[k] || "";
  const shown = state.filter === "all" ? jobs : jobs.filter((j) => GROUP[j.status] === state.filter);
  $("jobs").replaceChildren(...shown.map(renderJob));
  $("no-jobs").hidden = shown.length > 0;
  $("clear").hidden = !jobs.some((j) => !["queued", "running"].includes(j.status));
  $("nav-active").textContent = counts.active;
  $("nav-active").hidden = !counts.active;
}

function renderDashboard() {
  const jobs = state.jobs;
  let done = 0, failed = 0, active = 0, bytes = 0, files = 0, rate = 0;
  for (const j of jobs) {
    const g = GROUP[j.status];
    if (g === "active") active++;
    else if (g === "done") done++;
    else if (g === "problem") failed++;
    for (const f of j.files) if (f.status === "done") { bytes += f.length || f.done || 0; files++; }
    const s = state.speed[j.id];
    if (j.status === "running" && s && s.rate) rate += s.rate;
  }
  $("st-active").textContent = active;
  $("st-speed").textContent = active ? (rate ? `${fmtBytes(rate)}/s` : "starting…") : "idle";
  $("st-done").textContent = done;
  $("st-failed").textContent = failed;
  $("st-failed").parentElement.classList.toggle("alert", failed > 0);
  $("st-bytes").textContent = fmtBytes(bytes);
  $("st-bytes-sub").textContent = `${files} file${files === 1 ? "" : "s"}`;
  // running and queued first, then the newest finished ones
  const recent = [...jobs.filter((j) => GROUP[j.status] === "active"), ...jobs.filter((j) => GROUP[j.status] !== "active")].slice(0, 5);
  $("recent").replaceChildren(...recent.map(renderJob));
  $("no-recent").hidden = recent.length > 0;
}

function setFilter(f) {
  state.filter = f;
  for (const b of $("job-tabs").querySelectorAll("button")) {
    b.classList.toggle("active", b.dataset.filter === f);
    b.setAttribute("aria-selected", b.dataset.filter === f ? "true" : "false");
  }
  renderTransfers();
}

for (const b of $("job-tabs").querySelectorAll("button")) b.addEventListener("click", () => setFilter(b.dataset.filter));

$("clear").addEventListener("click", async () => {
  const { jobs } = await api("GET", "api/jobs");
  for (const j of jobs) {
    if (!["queued", "running"].includes(j.status)) await api("POST", "api/jobs/remove", { id: j.id }).catch(() => {});
  }
  poll();
});

async function poll() {
  clearTimeout(state.timer);
  let active = false;
  try {
    const { jobs } = await api("GET", "api/jobs");
    state.jobs = jobs;
    active = jobs.some((j) => j.status === "queued" || j.status === "running");
    renderTransfers();
    renderDashboard();
  } catch (err) {
    if ($("app").hidden) return;
  }
  state.timer = setTimeout(poll, active ? 2000 : 8000);
}

// ------------------------------------------------------ capabilities, cookies

async function loadCapabilities() {
  let c;
  try { c = await api("GET", "api/capabilities"); } catch (e) { return; }
  const missing = [];
  if (!c.ytdlp) missing.push("YouTube / video sites");
  if (!c.hosters) missing.push("file-hoster links");
  if (!c.mega) missing.push("Mega links");
  show($("cap-note"), missing.length
    ? `Not installed yet: ${missing.join(", ")}. Torrents, direct links, Google Drive and rclone paths work now.`
    : (!c.ffmpeg ? "ffmpeg isn't installed, so best-quality YouTube (separate video + audio) can't be merged yet." : ""));
  if (!isAdmin()) return;
  $("cookies-state").textContent = c.cookies ? "Cookies uploaded." : "No cookies uploaded.";
  $("cookies-clear").hidden = !c.cookies;
}

$("cookies-file").addEventListener("change", async () => {
  const f = $("cookies-file").files[0];
  show($("cookies-error"));
  if (!f) return;
  try {
    await api("POST", "api/cookies", { cookies_b64: await readB64(f) });
  } catch (err) {
    show($("cookies-error"), err.message);
  }
  $("cookies-file").value = "";
  loadCapabilities();
});

$("cookies-clear").addEventListener("click", async () => {
  await api("POST", "api/cookies", { clear: true }).catch(() => {});
  loadCapabilities();
});

// ---------------------------------------------------------- account, users

// -------------------------------------------------------------- navigation

const VIEWS = { dashboard: "Dashboard", new: "New transfer", transfers: "Transfers", destinations: "Destinations",
  account: "Account", users: "Users", settings: "Settings" };
const ADMIN_VIEWS = new Set(["users", "settings"]);
const ON_ENTER = {
  account: () => { show($("pw-error")); show($("pw-ok")); },
  destinations: () => { show($("dests-error")); show($("dests-ok")); loadDests(); },
  users: () => { show($("users-error")); loadUsers(); },
  settings: () => loadSettings(),
};

function viewFromHash() {
  const v = window.location.hash.replace(/^#\/?/, "");
  if (!VIEWS[v] || (ADMIN_VIEWS.has(v) && !isAdmin())) return "dashboard";
  return v;
}

function go(v) {
  if (window.location.hash === `#${v}`) route();
  else window.location.hash = v;
}

function route() {
  if (!state.me) return;
  const v = viewFromHash();
  for (const s of document.querySelectorAll(".view")) s.hidden = s.dataset.view !== v;
  for (const a of document.querySelectorAll("[data-view]")) {
    if (a.tagName !== "A") continue;
    const on = a.dataset.view === v;
    a.classList.toggle("active", on);
    if (on) a.setAttribute("aria-current", "page"); else a.removeAttribute("aria-current");
  }
  $("view-title").textContent = VIEWS[v];
  document.title = `${VIEWS[v]} · Drive Stream`;
  $("top-new").hidden = v === "new";
  setMenu(false);
  if (state.view !== v) window.scrollTo(0, 0);
  state.view = v;
  if (ON_ENTER[v]) ON_ENTER[v]();
}

window.addEventListener("hashchange", route);

function setMenu(open) {
  $("side").classList.toggle("open", open);
  $("scrim").hidden = !open;
  $("menu-btn").setAttribute("aria-expanded", open ? "true" : "false");
}

$("menu-btn").addEventListener("click", () => setMenu(!$("side").classList.contains("open")));
$("scrim").addEventListener("click", () => setMenu(false));
document.addEventListener("keydown", (e) => { if (e.key === "Escape") setMenu(false); });

$("quick-form").addEventListener("submit", (e) => {
  e.preventDefault();
  const link = $("quick-link").value.trim();
  if (!link) return $("quick-link").focus();
  $("quick-link").value = "";
  $("link").value = link;
  $("tfile").value = "";
  $("tfile-name").textContent = "";
  $("mode").value = "auto";
  go("new");
  $("add-form").requestSubmit();
});

$("pw-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  show($("pw-error")); show($("pw-ok"));
  if ($("pw-new").value !== $("pw-new2").value) return show($("pw-error"), "The new passwords don't match.");
  try {
    await api("POST", "api/password", { current: $("pw-cur").value, new: $("pw-new").value });
    $("pw-form").reset();
    $("pw-user").value = state.me.user;
    show($("pw-ok"), "Password changed.");
  } catch (err) {
    show($("pw-error"), err.message);
  }
});

async function userAction(path, body, confirmText) {
  if (confirmText && !confirm(confirmText)) return;
  show($("users-error"));
  try {
    await api("POST", `api/users/${path}`, body);
  } catch (err) {
    show($("users-error"), err.message);
  }
  loadUsers();
}

function renderUser(u) {
  const self = u.name === state.me.user;
  const actions = el("div", { class: "user-actions" },
    el("button", { type: "button", class: "small", text: "Reset password", onclick: () => {
      const pw = prompt(`New password for ${u.name} (at least 8 characters):`);
      if (pw) userAction("update", { name: u.name, password: pw });
    } }),
    el("button", { type: "button", class: "small", text: "Folder", onclick: () => {
      const f = prompt(`Google Drive folder for ${u.name}. Leave empty for the whole Drive.`, u.folder || "");
      if (f !== null) userAction("update", { name: u.name, folder: f });
    } }),
    self ? null : el("button", { type: "button", class: "small", text: u.role === "admin" ? "Make user" : "Make admin",
      onclick: () => userAction("update", { name: u.name, role: u.role === "admin" ? "user" : "admin" }) }),
    self ? null : el("button", { type: "button", class: "small", text: u.disabled ? "Enable" : "Disable",
      onclick: () => userAction("update", { name: u.name, disabled: !u.disabled }) }),
    self ? null : el("button", { type: "button", class: "small danger", text: "Delete",
      onclick: () => userAction("delete", { name: u.name },
        `Delete ${u.name}? Their transfers stay in the list; files already on Drive are kept.`) }));
  return el("div", { class: "user" },
    el("div", { class: "user-main" },
      el("b", { text: u.name }), self ? el("span", { class: "muted", text: " (you)" }) : "",
      " ", el("span", { class: `pill ${u.role === "admin" ? "running" : "queued"}`, text: u.role === "admin" ? "Admin" : "User" }),
      u.disabled ? el("span", { class: "pill failed", text: "Disabled" }) : "",
      el("div", { class: "muted small-text", text: u.folder ? `Folder: ${u.folder}` : "Whole Drive" })),
    actions);
}

async function loadUsers() {
  try {
    const { users } = await api("GET", "api/users");
    $("users-list").replaceChildren(...users.map(renderUser));
  } catch (err) {
    show($("users-error"), err.message);
  }
}

$("nu-role").addEventListener("change", () => {
  if ($("nu-role").value === "admin") $("nu-folder").value = "";
  $("nu-folder").disabled = $("nu-role").value === "admin";
});

$("user-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  show($("users-error"));
  try {
    await api("POST", "api/users/create", { name: $("nu-name").value.trim(), password: $("nu-pw").value,
      role: $("nu-role").value, folder: $("nu-folder").value.trim() });
    $("user-form").reset();
    $("nu-folder").disabled = false;
  } catch (err) {
    show($("users-error"), err.message);
  }
  loadUsers();
});

// ------------------------------------------------------------ destinations

const DEST_HELP = {
  gdrive: "Sign in with Google and allow Drive access. Drive Stream can only see the files and folders it creates in your Drive.",
  gofile: "Leave the token empty to upload as a guest (one link per transfer). With an account token (gofile.io/myprofile) files go into your account. GoFile deletes files nobody downloads for a while.",
  pixeldrain: "Needs an API key from pixeldrain.com/user/api_keys.",
  buzzheavier: "Leave the account ID empty for anonymous uploads, which expire after a few days. Your account ID is on buzzheavier.com/settings.",
  mega: "Your Mega login. It's stored on the server, readable only by Drive Stream. Accounts with two-factor login can't be used.",
  telegram: "Files are posted by the server's bot; files over 2 GB are split into 2 GB parts (.001, .002, …). Add the bot to your channel or group as an admin, or start a chat with it, then enter @channelname or the numeric chat ID.",
  archive: "Keys from archive.org/account/s3.php. Each transfer goes into an archive.org item you name; everything there is public.",
};
const KEY_LABEL = { gofile: "Account token (optional)", pixeldrain: "API key", buzzheavier: "Account ID (optional)" };

const currentTarget = () => state.dests.find((d) => d.id === $("target").value) || null;

async function loadDests() {
  try {
    const r = await api("GET", "api/destinations");
    state.dests = r.items;
    state.destCaps = r;
  } catch (e) { return; }
  renderDests();
  if (!$("pick-card").hidden) fillTargets();
}

function renderDests() {
  $("dests-list").replaceChildren(...(state.dests.length ? state.dests.map((d) => el("div", { class: "user" },
    el("div", { class: "user-main" }, el("span", { class: "kind", text: d.type_label }), el("b", { text: d.label })),
    el("div", { class: "user-actions" }, el("button", { type: "button", class: "small danger", text: "Remove",
      onclick: async () => {
        if (!confirm(`Remove ${d.label}? Files already uploaded stay where they are.`)) return;
        try { await api("POST", "api/destinations/remove", { id: d.id }); } catch (err) { show($("dests-error"), err.message); }
        loadDests();
      } })))) : [el("div", { class: "none muted small-text", text: "No destinations yet: transfers go to the server's Google Drive." })]));
  destTypeChanged();
}

function destTypeChanged() {
  const t = $("nd-type").value;
  $("nd-help").textContent = DEST_HELP[t] || "";
  for (const l of $("dest-form").querySelectorAll("label[data-for]")) l.hidden = !l.dataset.for.split(" ").includes(t);
  $("nd-key-label").textContent = KEY_LABEL[t] || "Key";
  const caps = state.destCaps || {};
  const blocked = (t === "gdrive" && !caps.google) || (t === "telegram" && !caps.telegram);
  $("nd-submit").textContent = t === "gdrive" ? "Sign in with Google" : "Add";
  $("nd-submit").disabled = blocked;
  if (blocked) {
    $("nd-help").textContent += isAdmin()
      ? " It isn't set up yet: open Settings to add it."
      : " An admin hasn't set this up on the server yet.";
  }
}

$("nd-type").addEventListener("change", destTypeChanged);

$("dest-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  show($("dests-error")); show($("dests-ok"));
  const t = $("nd-type").value;
  const btn = $("nd-submit");
  btn.disabled = true;
  try {
    if (t === "gdrive") {
      const { url } = await api("GET", "api/oauth/google/start");
      window.location.href = url;
      return;
    }
    await api("POST", "api/destinations/add", { type: t, label: $("nd-label").value, key: $("nd-key").value,
      email: $("nd-email").value, password: $("nd-pass").value, access: $("nd-access").value,
      secret: $("nd-secret").value, chat: $("nd-chat").value });
    $("dest-form").reset();
    show($("dests-ok"), "Destination added.");
    loadDests();
  } catch (err) {
    show($("dests-error"), err.message);
  } finally {
    btn.disabled = false;
    destTypeChanged();
  }
});

function oauthReturn() {
  const q = new URLSearchParams(window.location.search);
  if (!q.has("connected") && !q.has("oauth_error")) return;
  history.replaceState(null, "", window.location.pathname + "#destinations");
  route();
  if (q.get("connected")) show($("dests-ok"), "Google Drive connected.");
  else show($("dests-error"), q.get("oauth_error"));
}

function fillTargets() {
  const keep = $("target").value;
  const serverOpt = el("option", { value: "", text: state.me && state.me.folder
    ? `Server Google Drive (your folder)` : "Server Google Drive" });
  $("target").replaceChildren(serverOpt, ...state.dests.map((d) => el("option", { value: d.id, text: `${d.label}` })));
  if (state.dests.some((d) => d.id === keep)) $("target").value = keep;
  targetChanged();
}

function targetChanged() {
  const d = currentTarget();
  const archive = d !== null && d.type === "archive";
  $("browser").hidden = true;
  $("folder-box").hidden = d !== null && !d.folders;
  $("browse").hidden = d !== null && !d.browse;
  // Item names are shared by everyone on archive.org, so Internet Archive always starts from a fresh
  // name; the folder typed for the other destinations is kept and put back when switching away.
  if (archive && state.archiveFor !== d.id) {
    if (state.keptDest === undefined) state.keptDest = $("dest").value;
    $("dest").value = `drivestream-${state.me.user}-${Date.now().toString(36)}`.replace(/[^A-Za-z0-9_-]/g, "-");
  } else if (!archive && state.keptDest !== undefined) {
    $("dest").value = state.keptDest;
    state.keptDest = undefined;
  }
  state.archiveFor = archive ? d.id : null;
  if (!d) {
    $("dest-label").textContent = "Google Drive folder";
    $("dest-hint").textContent = "Folders that don't exist yet are created.";
  } else if (archive) {
    $("dest-label").textContent = "Internet Archive item name";
    $("dest-hint").textContent = "Becomes archive.org/details/<name>. It must be unused on all of archive.org.";
  } else {
    $("dest-label").textContent = `Folder in ${d.label}`;
    $("dest-hint").textContent = "Folders that don't exist yet are created.";
  }
  $("start").textContent = d && !d.folders ? `Upload to ${d.type_label}` : "Start transfer";
}

$("target").addEventListener("change", targetChanged);

// ------------------------------------------------------------------ settings

async function loadSettings() {
  show($("settings-error")); show($("settings-ok"));
  loadCapabilities();
  try { fillSettings(await api("GET", "api/settings")); } catch (err) { show($("settings-error"), err.message); }
}

function fillSettings(s) {
  $("s-parallel").value = String(s.parallel);
  $("s-connections").value = String(s.connections);
  $("redirect-uri").textContent = s.google.redirect_uri;
  $("s-gid").value = s.google.client_id;
  $("s-gsecret").placeholder = s.google.has_secret ? "saved (leave empty to keep)" : "not set";
  $("s-tid").value = s.telegram.api_id;
  $("s-thash").placeholder = s.telegram.has_hash ? "saved (leave empty to keep)" : "not set";
  $("s-ttoken").placeholder = s.telegram.has_token ? "saved (leave empty to keep)" : "not set";
}

$("settings-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  show($("settings-error")); show($("settings-ok"));
  try {
    const s = await api("POST", "api/settings", { parallel: Number($("s-parallel").value), connections: Number($("s-connections").value), google_client_id: $("s-gid").value, google_client_secret: $("s-gsecret").value,
      telegram_api_id: $("s-tid").value, telegram_api_hash: $("s-thash").value, telegram_bot_token: $("s-ttoken").value });
    for (const id of ["s-gsecret", "s-thash", "s-ttoken"]) $(id).value = "";
    fillSettings(s);
    show($("settings-ok"), "Saved.");
    loadDests();
  } catch (err) {
    show($("settings-error"), err.message);
  }
});

// --------------------------------------------------------------------- boot

signedIn().catch(() => signedOut());
