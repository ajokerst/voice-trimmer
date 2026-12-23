// app.js - UI wiring: job cards, region editor, toasts, notifications, library stats.

function qs(sel, root) { return (root || document).querySelector(sel); }
function qsa(sel, root) { return Array.from((root || document).querySelectorAll(sel)); }

// Every element access below goes through these. A service worker can serve a
// CACHED OLD index.html alongside a NEW app.js; the old template then lacks
// elements this script expects, and a bare
// qs(".cancel-job-btn", el).addEventListener(...) throws, which takes the whole
// card render down and shows up as "it errored when loading".
function on(root, sel, ev, fn) {
  const el = qs(sel, root);
  if (el) el.addEventListener(ev, fn);
  return el;
}
function setHidden(root, sel, hidden) {
  const el = qs(sel, root);
  if (el) el.hidden = !!hidden;
  return el;
}
function setText(root, sel, text) {
  const el = qs(sel, root);
  if (el) el.textContent = text;
  return el;
}

// localStorage that never throws (private browsing, blocked storage).
const store = {
  get(k) { try { return localStorage.getItem(k); } catch (e) { return null; } },
  set(k, v) { try { localStorage.setItem(k, v); } catch (e) {} },
};

// Buttons now carry an icon next to their text, so setting textContent on the
// button would wipe the icon. Label text lives in a span.
function labelEl(btn) { return btn ? (qs(".btn-label, .cancel-label", btn) || btn) : null; }
function getLabel(btn) { const l = labelEl(btn); return l ? l.textContent : ""; }
function setLabel(btn, text) { const l = labelEl(btn); if (l) l.textContent = text; }

function setPill(root, status, label) {
  const pill = qs(".job-status-pill", root);
  if (!pill) return;
  pill.className = "job-status-pill status-" + status;
  const lab = qs(".pill-label", pill);
  if (lab) lab.textContent = label;
}

// Elements this build of app.js requires from the job template. If the HTML we
// were served predates them, the cache is stale: reload once (guarded so a
// genuine template bug cannot cause a reload loop) to pick up the real HTML.
const REQUIRED_TEMPLATE_PARTS = [".job-hero", ".primary-actions", ".cancel-job-btn", ".rescan-btn", ".job-details"];
function templateIsStale() {
  const t = qs("#jobTemplate");
  if (!t) return false;
  return REQUIRED_TEMPLATE_PARTS.some((sel) => !qs(sel, t.content));
}
function healStaleCache() {
  const KEY = "vt-stale-reload";
  let already = null;
  try { already = sessionStorage.getItem(KEY); } catch (e) {}
  if (already) {
    toast("This page is running an older cached version. Close and reopen the app to finish updating.", 10000);
    return;
  }
  try { sessionStorage.setItem(KEY, "1"); } catch (e) {}
  if ("serviceWorker" in navigator && navigator.serviceWorker.getRegistrations) {
    navigator.serviceWorker.getRegistrations()
      .then((rs) => Promise.all(rs.map((r) => r.unregister())))
      .catch(() => {})
      .then(() => (window.caches ? caches.keys().then((ks) => Promise.all(ks.map((k) => caches.delete(k)))) : null))
      .catch(() => {})
      .then(() => location.reload());
  } else {
    location.reload();
  }
}

const fileInput = qs("#fileInput");
const dropzone = qs("#dropzone");
const themeToggle = qs("#themeToggle");
const jobsEl = qs("#jobs");
const template = qs("#jobTemplate");
const jobViews = new Map();
const selectMode = { active: false };

// ---- Theme. Follows the OS until the person picks one; the pick is remembered.
// The CSS keys off :root[data-theme]; the inline script in <head> applies the
// saved value before first paint.
function currentTheme() {
  const set = document.documentElement.getAttribute("data-theme");
  if (set === "dark" || set === "light") return set;
  return window.matchMedia && matchMedia("(prefers-color-scheme: dark)").matches ? "dark" : "light";
}

function paintThemeToggle() {
  const dark = currentTheme() === "dark";
  if (themeToggle) {
    themeToggle.dataset.mode = dark ? "dark" : "light";
    const label = dark ? "Switch to light theme" : "Switch to dark theme";
    themeToggle.setAttribute("aria-label", label);
    themeToggle.title = label;
  }
}

if (themeToggle) {
  themeToggle.addEventListener("click", () => {
    const next = currentTheme() === "dark" ? "light" : "dark";
    document.documentElement.setAttribute("data-theme", next);
    store.set("vt-theme", next);
    // The status bar colour on a phone should follow the choice too.
    qsa('meta[name="theme-color"]').forEach((m) => m.setAttribute("content", next === "dark" ? "#171717" : "#f5f5f5"));
    paintThemeToggle();
  });
}
if (window.matchMedia) {
  const mq = matchMedia("(prefers-color-scheme: dark)");
  const onChange = () => paintThemeToggle();
  if (mq.addEventListener) mq.addEventListener("change", onChange);
}
paintThemeToggle();

const PRESET_DEFAULTS = {
  meeting: { noise: true, rumble: true, hiss: false, clarity: true },
  lecture: { noise: false, rumble: true, hiss: false, clarity: true },
  noisy: { noise: true, rumble: true, hiss: true, clarity: true },
  minimal: { noise: false, rumble: false, hiss: false, clarity: false },
};

function escapeHtml(v) {
  const d = document.createElement("div");
  d.textContent = v == null ? "" : v;
  return d.innerHTML;
}

function formatBytes(v) {
  if (v == null) return "-";
  const units = ["B", "KB", "MB", "GB", "TB"];
  let i = 0, n = v;
  while (n >= 1024 && i < units.length - 1) { n /= 1024; i++; }
  return n.toFixed(i ? 1 : 0) + " " + units[i];
}

function formatDuration(s) {
  s = Math.max(0, Math.round(s || 0));
  const h = Math.floor(s / 3600), m = Math.floor((s % 3600) / 60), x = s % 60;
  if (h) return h + "h " + m + "m " + x + "s";
  if (m) return m + "m " + x + "s";
  return x + "s";
}

function statusLabel(status) {
  const map = {
    queued_analysis: "Queued", analyzing: "Scanning", review: "Review",
    queued_processing: "Queued", processing: "Processing", complete: "Complete",
    failed: "Failed", expired: "Deleted", cancelled: "Stopped",
    queued_transcription: "Queued", transcribing: "Transcribing",
    queued_summary: "Queued", summarizing: "Summarising",
  };
  return map[status] || status;
}

function toast(message, duration, options) {
  duration = duration || 4000;
  const container = qs("#toasts");
  const el = document.createElement("div");
  el.className = "toast";
  el.textContent = message;
  
  // Add action buttons if provided
  if (options && options.actions && options.actions.length > 0) {
    const actionsDiv = document.createElement("div");
    actionsDiv.className = "toast-actions";
    options.actions.forEach((action) => {
      const btn = document.createElement("button");
      btn.className = "btn toast-btn";
      btn.textContent = action.label;
      btn.addEventListener("click", () => {
        if (action.onClick) action.onClick();
        el.remove();
      });
      actionsDiv.appendChild(btn);
    });
    el.appendChild(actionsDiv);
  }
  
  container.appendChild(el);
  requestAnimationFrame(() => el.classList.add("show"));
  setTimeout(() => {
    el.classList.remove("show");
    setTimeout(() => el.remove(), 250);
  }, duration);
}

function paintNotifyBtn() {
  const btn = qs("#notifyBtn");
  if (!btn) return;
  const perm = "Notification" in window ? Notification.permission : "unsupported";
  const label = perm === "granted" ? "Notifications are on"
    : perm === "denied" ? "Notifications are blocked in this browser"
    : perm === "unsupported" ? "Notifications are not supported here"
    : "Enable notifications";
  btn.setAttribute("aria-label", label);
  btn.title = label;
  btn.classList.toggle("is-on", perm === "granted");
  const dot = qs(".icon-btn-dot", btn);
  if (dot) dot.hidden = perm !== "granted";
}

on(document, "#notifyBtn", "click", async () => {
  if (!("Notification" in window)) {
    toast("This browser does not support notifications. Status will still show in the app.");
    return;
  }
  if (Notification.permission === "granted") { toast("Notifications are already on."); return; }
  if (Notification.permission === "denied") {
    toast("Notifications are blocked. Allow them in your browser's site settings, then reload.", 7000);
    return;
  }
  await Notification.requestPermission();
  paintNotifyBtn();
});
paintNotifyBtn();

function notify(title, body) {
  if (!("Notification" in window) || Notification.permission !== "granted") return;
  if (navigator.serviceWorker && navigator.serviceWorker.ready) {
    navigator.serviceWorker.ready
      .then((r) => r.showNotification(title, { body: body, tag: "voice-trimmer-" + title + "-" + Date.now() }))
      .catch(() => {});
  }
}

function currentSettings() {
  return {
    preset: qs("#preset").value,
    format: qs("#format").value,
    noise: qs("#noise").checked,
    rumble: qs("#rumble").checked,
    hiss: qs("#hiss").checked,
    clarity: qs("#clarity").checked,
    auto_split: qs("#autoSplit").checked,
    auto_threshold: qs("#autoThreshold") ? qs("#autoThreshold").checked : true,
  };
}

function applySettings(s) {
  if (!s) return;
  qs("#preset").value = s.preset || "meeting";
  qs("#format").value = s.format || "wav";
  qs("#noise").checked = !!s.noise;
  qs("#rumble").checked = !!s.rumble;
  qs("#hiss").checked = !!s.hiss;
  qs("#clarity").checked = !!s.clarity;
  qs("#autoSplit").checked = !!s.auto_split;
  if (qs("#autoThreshold") && s.auto_threshold != null) qs("#autoThreshold").checked = !!s.auto_threshold;
}

on(document, "#format", "change", updateFormatHint);

on(document, "#preset", "change", (e) => {
  const p = PRESET_DEFAULTS[e.target.value];
  if (!p) return;
  qs("#noise").checked = p.noise;
  qs("#rumble").checked = p.rumble;
  qs("#hiss").checked = p.hiss;
  qs("#clarity").checked = p.clarity;
});

const PRESET_NAMES = { meeting: "Meeting", lecture: "Lecture", noisy: "Noisy room", minimal: "Minimal" };
function updateSettingsSummary() {
  const el = qs("#settingsSummary");
  if (!el) return;
  const s = currentSettings();
  const filters = ["noise", "rumble", "hiss", "clarity"].filter((k) => s[k]).length;
  el.textContent = (PRESET_NAMES[s.preset] || s.preset) + " \u00b7 " + String(s.format).toUpperCase() + " \u00b7 " +
    filters + (filters === 1 ? " filter" : " filters");
}
// Collapsed on phones so the recordings are the first thing you see; open on a
// wide screen where there is room for both.
(function initSettingsCard() {
  const card = qs("#settingsCard");
  if (!card) return;
  card.open = !!(window.matchMedia && matchMedia("(min-width: 960px)").matches);
  card.addEventListener("change", updateSettingsSummary);
  updateSettingsSummary();
})();

const lastSettingsRaw = store.get("vt-last-settings");
if (lastSettingsRaw) {
  qs("#repeatSettingsBtn").hidden = false;
}
on(document, "#repeatSettingsBtn", "click", () => {
  try {
    applySettings(JSON.parse(lastSettingsRaw));
    updateSettingsSummary();
    toast("Applied your last-used settings.");
  } catch (e) {}
});

function rememberSettings(s) {
  store.set("vt-last-settings", JSON.stringify(s));
}

dropzone.addEventListener("click", () => fileInput.click());
["dragenter", "dragover"].forEach((evt) =>
  dropzone.addEventListener(evt, (e) => { e.preventDefault(); dropzone.classList.add("dragover"); })
);
dropzone.addEventListener("dragleave", (e) => {
  if (!dropzone.contains(e.relatedTarget)) dropzone.classList.remove("dragover");
});
dropzone.addEventListener("drop", (e) => {
  e.preventDefault();
  dropzone.classList.remove("dragover");
  const all = Array.from((e.dataTransfer && e.dataTransfer.files) || []);
  const isAudio = (f) => f.type.indexOf("audio/") === 0 || /\.(m4a|aac|wav|mp3|flac|ogg|opus)$/i.test(f.name);
  const files = all.filter(isAudio);
  const skipped = all.length - files.length;
  if (skipped) toast(skipped + (skipped === 1 ? " file was" : " files were") + " skipped because " + (skipped === 1 ? "it is" : "they are") + " not audio.", 5000);
  files.forEach(handleNewFile);
});
// A file dropped just outside the zone would otherwise navigate the tab to it.
["dragover", "drop"].forEach((evt) =>
  window.addEventListener(evt, (e) => { if (!dropzone.contains(e.target)) e.preventDefault(); })
);
fileInput.addEventListener("change", () => {
  Array.from(fileInput.files).forEach(handleNewFile);
  fileInput.value = "";
});

// Keyboard shortcuts for power users
document.addEventListener("keydown", (e) => {
  // Don't trigger shortcuts while typing in inputs or textareas
  const tag = document.activeElement ? document.activeElement.tagName : "";
  if (tag === "INPUT" || tag === "TEXTAREA" || tag === "SELECT" || e.metaKey || e.ctrlKey || e.altKey) return;

  if (e.key === "a" || e.key === "A") {
    fileInput.click();
    e.preventDefault();
  }

  // Find any expanded job card with regions
  const expandedJob = document.querySelector(".job.expanded");
  if (!expandedJob) return;

  const v = jobViews.get(expandedJob.dataset.jobId);
  // v.cuts, not v.job.cuts: the list poll is slim and never carries the cuts.
  if (!v || !v.cuts || !v.cuts.length) return;

  if (e.key === "+" || e.key === "=") {
    v.zoom = Math.min(12, v.zoom * 1.5);
    redraw(v.id);
    e.preventDefault();
  } else if (e.key === "-") {
    v.zoom = Math.max(1, v.zoom / 1.5);
    redraw(v.id);
    e.preventDefault();
  } else if (e.key === "Escape") {
    setHidden(v.el, ".region-inspector", true);
    v.selectedRegion = null;
    redraw(v.id);
  }
});

async function handleNewFile(file) {
  // Ask before spending a large amount of someone's cellular allowance.
  if (typeof vtIsMetered === "function" && vtIsMetered() && file.size > 25 * 1024 * 1024) {
    const ok = confirm("This upload is " + formatBytes(file.size) +
      " and you appear to be on mobile data. Upload it now?\n\nIf you cancel, the file stays on your phone and you can add it again on Wi-Fi.");
    if (!ok) {
      toast("Upload skipped. Add it again when you are on Wi-Fi.", 6000);
      return;
    }
  }
  const settings = currentSettings();
  rememberSettings(settings);
  qs("#repeatSettingsBtn").hidden = false;

  const orphaned = await ResumableUpload.findOrphanedSession(file);
  const uploader = new ResumableUpload(file, settings);
  const view = createUploadCard(file, uploader);

  if (orphaned) {
    view.setUploadLine("Resuming a previously interrupted upload of this exact file (" + orphaned.completedChunks.length + " of " + orphaned.totalChunks + " chunks already saved).");
  }

  wireUploaderEvents(uploader, view);
  uploader.startOrResume();
}

function createUploadCard(file, uploader) {
  const fragment = template.content.cloneNode(true);
  jobsEl.prepend(fragment);
  const emptyState = qs(".empty-state", jobsEl);
  if (emptyState) emptyState.remove();
  const card = jobsEl.firstElementChild;

  qs(".job-name", card).textContent = file.name;
  qs(".job-stage", card).textContent = "Preparing upload...";
  setPill(card, "uploading", "Uploading");
  card.dataset.status = "uploading";
  setText(card, ".job-meta", formatBytes(file.size));
  qs(".job-body", card).hidden = false;
  qs(".upload-meta", card).hidden = false;
  card.classList.add("expanded");

  const view = {
    el: card,
    uploader: uploader,
    kind: "upload",
    id: null,
    setUploadLine: function (text) { qs(".upload-line", card).textContent = text; },
    setProgress: function (pct) {
      qs(".progress-fill", card).style.width = pct + "%";
      qs(".progress-pct", card).textContent = Math.round(pct) + "%";
    },
  };

  on(card, ".job-summary", "click", () => {
    card.classList.toggle("expanded");
    qs(".job-body", card).hidden = !card.classList.contains("expanded");
  });

  const cancelBtn = qs(".cancel-upload-btn", card);
  cancelBtn.hidden = false;
  cancelBtn.addEventListener("click", async () => {
    if (!confirm("Cancel this upload and delete the partial data?")) return;
    await uploader.cancelAndDelete();
    card.remove();
    ensureEmptyState();
  });

  const retryBtn = qs(".retry-btn", card);
  retryBtn.addEventListener("click", () => {
    retryBtn.hidden = true;
    uploader.status = "uploading";
    uploader.retry();
  });

  return view;
}

function wireUploaderEvents(uploader, view) {
  uploader.addEventListener("resumed", (e) => {
    view.setUploadLine("Resumed: " + e.detail.completed + " of " + e.detail.total + " chunks already uploaded.");
  });

  uploader.addEventListener("progress", (e) => {
    const pct = (e.detail.completed / e.detail.total) * 100;
    view.setProgress(pct);
    view.setUploadLine("Uploading - " + formatBytes(e.detail.bytesUploaded) + " of " + formatBytes(e.detail.totalBytes) + " (chunk " + e.detail.completed + " of " + e.detail.total + ")");
    qs(".job-stage", view.el).textContent = "Uploading - " + Math.round(pct) + "%";
  });

  uploader.addEventListener("chunk-retry", (e) => {
    toast(e.detail.message, 3000);
    view.setUploadLine(e.detail.message);
  });

  uploader.addEventListener("stuck", (e) => {
    qs(".job-stage", view.el).textContent = "Upload paused - needs your attention";
    view.setUploadLine(e.detail.message + " The data already uploaded is safely saved on the server.");
    qs(".retry-btn", view.el).hidden = false;
    toast("Upload paused: " + uploader.file.name, 6000);
    notify("Voice Trimmer", "Upload paused for " + uploader.file.name + ". Open the app to retry.");
  });

  uploader.addEventListener("auth-required", (e) => {
    qs(".job-stage", view.el).textContent = "Sign-in needed";
    view.setUploadLine(e.detail.message);
    qs(".retry-btn", view.el).hidden = false;
    toast(e.detail.message, 8000);
  });

  uploader.addEventListener("error", (e) => {
    qs(".job-stage", view.el).textContent = "Upload error";
    view.setUploadLine(e.detail.message);
    if (e.detail.recoverable) qs(".retry-btn", view.el).hidden = false;
    toast(e.detail.message, 6000);
  });

  uploader.addEventListener("assembling", () => {
    qs(".job-stage", view.el).textContent = "Upload complete - assembling file";
    view.setUploadLine("Assembling your recording on the server...");
  });

  uploader.addEventListener("cancelled", () => {
    toast("Cancelled: " + uploader.file.name);
  });

  uploader.addEventListener("done", (e) => {
    toast("Upload complete: " + uploader.file.name + ". Scanning for pauses...");
    view.el.remove();
    loadJob(e.detail.jobId, true);
  });
}

async function api(url, options) {
  const r = await fetch(url, options);
  if (!r.ok) {
    let msg = r.statusText;
    try { const body = await r.json(); msg = body.detail || msg; } catch (e) {}
    throw new Error(msg);
  }
  const ct = r.headers.get("content-type") || "";
  return ct.indexOf("application/json") !== -1 ? r.json() : r;
}

function ensureEmptyState() {
  if (jobViews.size === 0 && !jobsEl.querySelector(".job")) {
    jobsEl.innerHTML = '<div class="empty-state"><p>No recordings yet.</p><p class="hint-text">Add audio files above to get started.</p></div>';
  }
}

// One detail fetch per analysis, to pick up the cuts the poll leaves out.
async function fetchCuts(id, stamp) {
  const v = jobViews.get(id);
  if (!v || v.cutsFetching === stamp) return;
  v.cutsFetching = stamp;
  try {
    const full = await api("/api/jobs/" + id);
    const cur = jobViews.get(id);
    // Ignore a reply that arrives after another analysis has superseded it.
    if (!cur || cur.analysisStamp !== stamp) return;
    cur.cuts = full.cuts ? JSON.parse(JSON.stringify(full.cuts)) : null;
    if (full.silences) cur.job.silences = full.silences;
    if (full.meta) cur.job.meta = full.meta;
    cur.dirty = true;
    renderJob(Object.assign({}, cur.job, { cuts: cur.cuts }));
  } catch (e) {
    console.warn("Could not load regions", e);
    v.cutsFetching = null;
  }
}

async function loadJob(id, scrollTo) {
  const job = await api("/api/jobs/" + id);
  renderJob(job);
  if (scrollTo) {
    const v = jobViews.get(id);
    if (v) v.el.scrollIntoView({ behavior: "smooth", block: "start" });
  }
  return job;
}

function viewFor(id) {
  if (jobViews.has(id)) return jobViews.get(id);
  const empty = qs(".empty-state", jobsEl);
  if (empty) empty.remove();
  const fragment = template.content.cloneNode(true);
  jobsEl.prepend(fragment);
  const el = jobsEl.firstElementChild;
  const view = {
    el: el, cuts: null, zoom: 1, lastStatus: null, kind: "job", selectedRegion: null,
    analysisStamp: null, dirty: false, metaKey: null, id: id,
    audioLoaded: false, previewEnd: null,
  };
  jobViews.set(id, view);
  wireAudioPlayer(view);

  on(el, ".job-summary", "click", () => {
    view.userToggled = true;
    el.classList.toggle("expanded");
    setHidden(el, ".job-body", !el.classList.contains("expanded"));
  });
  on(el, ".process-btn", "click", () => processJob(id));
  on(el, ".rescan-btn", "click", () => rescanJob(id));
  on(el, ".suggest-btn", "click", () => suggestThreshold(id));
on(el, ".transcribe-btn", "click", () => transcribeJob(id));
   on(el, ".transcribe-speakers-btn", "click", () => transcribeWithSpeakersJob(id));
   on(el, ".summarize-btn", "click", () => summarizeJob(id));
  on(el, ".label-speakers-btn", "click", () => labelSpeakersJob(id));
  on(el, ".job-details", "toggle", () => redraw(id));
  on(el, ".job-summary", "click", () => {
    const a = qs(".wave-audio", el);
    if (a && !a.paused) a.pause();
  });
  on(el, ".tab-summary", "click", () => showTranscriptTab(id, "summary"));
  on(el, ".tab-transcript", "click", () => showTranscriptTab(id, "transcript"));
  on(el, ".cancel-job-btn", "click", () => cancelJob(id));
  on(el, ".download-btn", "click", () => downloadJob(id));
  on(el, ".copy-link-btn", "click", () => copyLink(id));
  on(el, ".delete-btn", "click", () => deleteJob(id));
  on(el, ".zoom-in", "click", () => { view.zoom = Math.min(12, view.zoom * 1.7); redraw(id); });
  on(el, ".zoom-out", "click", () => { view.zoom = Math.max(1, view.zoom / 1.7); redraw(id); });
  on(el, ".reset-regions", "click", () => {
    if (!view.job || !view.job.silences) {
      toast("Loading the original regions...");
      fetchCuts(id, view.analysisStamp);
      return;
    }
    view.cuts = JSON.parse(JSON.stringify(view.job.silences));
    view.selectedRegion = null;
    setHidden(el, ".region-inspector", true);
    redraw(id);
    updateSummary(id);
  });
  on(el, ".job-checkbox", "change", updateBatchDeleteVisibility);

  return view;
}

// Identifies one completed analysis of a job. Bumped server-side by
// analyze_job(), so a re-scan always produces a new value even if the new scan
// happens to find the same number of silences as the old one.
function analysisStampOf(job) {
  return String(job.analysis_version == null ? "legacy" : job.analysis_version);
}

function renderJob(job) {
  const v = viewFor(job.id);
  v.el.dataset.jobId = job.id;
  v.job = job;

  // Re-sync the local region edits whenever the server reports a NEW analysis.
  // The old code was `if (!v.cuts && job.cuts)`, which populated v.cuts exactly
  // once per page load: after a re-scan, redraw() and updateSummary() kept
  // reading the first scan's data forever and the card showed a stale
  // "Removing 0s (0.0%)" until a manual page reload.
  const stamp = analysisStampOf(job);
  const scanning = job.status === "queued_analysis" || job.status === "analyzing";
  const textWorking = ["queued_transcription", "transcribing",
                       "queued_summary", "summarizing"].indexOf(job.status) !== -1;
  if (v.analysisStamp !== stamp) {
    // The status poll deliberately omits cuts/silences (42 KB per poll for a
    // long recording). Take them from the payload when present, otherwise
    // fetch the detail ONCE for this analysis.
    if (job.cuts) {
      v.cuts = JSON.parse(JSON.stringify(job.cuts));
    } else if (job.cuts_count > 0) {
      v.cuts = null;
      fetchCuts(job.id, stamp);
    } else {
      v.cuts = null;
    }
    v.selectedRegion = null;
    v.analysisStamp = stamp;
    v.dirty = true;
    setHidden(v.el, ".region-inspector", true);
  } else if (scanning && v.cuts) {
    // A re-scan is queued or running: the server has already cleared its cuts,
    // so drop ours instead of showing regions that no longer describe anything.
    v.cuts = null;
    v.selectedRegion = null;
    v.dirty = true;
    qs(".region-inspector", v.el).hidden = true;
  }

  qs(".job-name", v.el).textContent = job.original_name;
  qs(".job-stage", v.el).textContent = job.stage || "";
  setPill(v.el, job.status, statusLabel(job.status));
  v.el.dataset.status = job.status;
  const IN_FLIGHT = ["queued_analysis", "analyzing", "queued_processing", "processing",
                     "queued_transcription", "transcribing", "queued_summary", "summarizing"];
  // A bar stuck at 100% on every finished card was noise; show it only while work is happening.
  setHidden(v.el, ".job-progress-wrap", IN_FLIGHT.indexOf(job.status) === -1);
  qs(".progress-fill", v.el).style.width = (job.progress || 0) + "%";
  qs(".progress-pct", v.el).textContent = Math.round(job.progress || 0) + "%";
  {
    const m = job.meta || {};
    const bits = [];
    if (m.duration_display) bits.push(m.duration_display);
    if (m.file_size_display) bits.push(m.file_size_display);
    if (job.status === "review" && m.reduction_percent != null) bits.push(Number(m.reduction_percent).toFixed(1) + "% removable");
    if (job.speaker_count) bits.push(job.speaker_count + (job.speaker_count === 1 ? " speaker" : " speakers"));
    setText(v.el, ".job-meta", bits.join(" \u00b7 "));
  }

  const meta = job.meta;
  if (meta) {
    // Guarded so the poll loop is not rebuilding this markup every 1.5 seconds.
    const metaKey = [meta.duration_display, meta.file_size_display, meta.codec, meta.sample_rate,
                     meta.threshold, meta.min_silence,
                     meta.auto_threshold ? meta.auto_threshold.used : null].join("|");
    if (v.metaKey !== metaKey) {
      v.metaKey = metaKey;
      v.dirty = true;
      const at = meta.auto_threshold || null;
      const autoPicked = at && at.mode === "auto";
      const autoNote = autoPicked && at.changed
        ? " (auto, preset said " + at.preset_suggested + ")"
        : (autoPicked ? " (auto)" : "");
      const scanLine = meta.threshold == null ? "" :
        "<div><span>Scan settings</span>" + escapeHtml(meta.threshold + " dB, " + meta.min_silence + "s min pause" + autoNote) + "</div>";
      qs(".metadata-grid", v.el).innerHTML =
        "<div><span>Original length</span>" + escapeHtml(meta.duration_display) + "</div>" +
        "<div><span>Size</span>" + escapeHtml(meta.file_size_display) + "</div>" +
        "<div><span>Audio</span>" + escapeHtml(meta.codec || "Unknown") + "</div>" +
        "<div><span>Sample rate</span>" + (meta.sample_rate ? escapeHtml(meta.sample_rate + " Hz") : "Unknown") + "</div>" +
        scanLine;
    }
  }

  renderQuality(v, job);

  const errorBox = qs(".error-box", v.el);
  errorBox.hidden = !job.error;
  errorBox.textContent = job.error || "";

  const isReview = job.status === "review";
  const isComplete = job.status === "complete";
  const isSettled = isReview || job.status === "failed" || job.status === "cancelled";
  const running = scanning || job.status === "processing" || textWorking;
  qs(".process-btn", v.el).hidden = !isReview;
  qs(".rescan-row", v.el).hidden = !isSettled;
  qs(".download-btn", v.el).hidden = !isComplete;
  qs(".copy-link-btn", v.el).hidden = !isComplete;
  qs(".rename-row", v.el).hidden = !isReview;
  const cancelBtn = qs(".cancel-job-btn", v.el);
  cancelBtn.hidden = !running;
  if (running) {
    setLabel(cancelBtn, scanning ? "Stop this scan"
      : (textWorking ? "Stop this" : "Stop this export"));
  }
  qs(".delete-btn", v.el).hidden = running;
  renderHero(v, job);
  renderTranscriptRow(v, job);

  if (isSettled) {
    const settings = job.settings || {};
    const thr = qs(".rescan-threshold", v.el);
    const minSil = qs(".rescan-min-silence", v.el);
    if (document.activeElement !== thr && settings.threshold != null) thr.value = settings.threshold;
    if (document.activeElement !== minSil && settings.min_silence != null) minSil.value = settings.min_silence;
  }

  if (isReview) {
    qs(".wave-section", v.el).hidden = false;
    const img = qs(".wave-image", v.el);
    // Keyed on the analysis stamp as well as the id: a re-scan regenerates
    // waveform.png at the same URL, so the id alone would keep the old image.
    // Versioned URL, no Date.now(): the cache-buster meant the PNG was
    // re-downloaded on every page load instead of being served from cache.
    const waveKey = job.id + ":" + stamp;
    if (img.dataset.waveKey !== waveKey) {
      img.src = "/api/jobs/" + job.id + "/waveform?v=" + encodeURIComponent(stamp);
      img.dataset.waveKey = waveKey;
      img.loading = "lazy";
      img.decoding = "async";
    }
    updateDownloadEstimate(v, job);
    const renameInput = qs(".rename-input", v.el);
    if (!renameInput.value) {
      renameInput.value = job.original_name.replace(/\.[^.]+$/, "");
    }
    // If the scan came up empty, the ladder auto already measured explains why
    // and what would work, without spending another full scan.
    const at = (job.meta && job.meta.auto_threshold) || null;
    if (v.dirty) {
      if (at && (job.meta.reduction_percent || 0) < 1) {
        if (at.ladder && at.ladder.length) {
          renderLadder(v, at.ladder, at.recommended);
          const d = qs(".job-details", v.el);
          if (d) d.open = true;
        } else if (at.has_ladder) {
          fetchCuts(job.id, stamp);
        }
      }
    }

    // Only rebuild the region overlay when something actually changed. A 3.5h
    // recording yields ~580 regions; the old code recreated every one of those
    // DOM nodes on every 1.5s poll.
    if (v.dirty) {
      redraw(job.id);
      updateSummary(job.id);
      v.dirty = false;
    }
  } else if (scanning) {
    qs(".wave-section", v.el).hidden = true;
    qs(".summary-line", v.el).textContent = "";
  }

  // A job that needs a decision should open itself. Previously a finished scan
  // stayed collapsed, hiding the waveform, the summary and the action buttons
  // until the user thought to tap the card.
  // Running jobs expand too, otherwise the Stop button sits behind a collapsed
  // card for the entire hour-long scan.
  // First sight of a card on page load: open it only if it is running (so Stop is
  // reachable). Opening every settled card on load made the page enormous.
  const seenBefore = v.lastStatus !== null;
  const needsAttention = seenBefore ? (isSettled || running) : running;
  if (needsAttention && v.lastStatus !== job.status && !v.userToggled) {
    v.el.classList.add("expanded");
    qs(".job-body", v.el).hidden = false;
  }

  // Only announce a change we watched happen. Firing on first sight meant every
  // page load toasted (and, with notifications on, pushed) each finished job.
  if (seenBefore && isComplete && v.lastStatus !== "complete") {
    notify("Voice Trimmer", job.original_name + " is ready to download.");
    toast("Ready: " + job.original_name);
  }
  if (seenBefore && job.status === "review" && v.lastStatus !== "review") {
    notify("Voice Trimmer", job.original_name + " is ready for your review.");
  }
  if (seenBefore && job.status === "failed" && v.lastStatus !== "failed") {
    notify("Voice Trimmer", job.original_name + " failed. Open the app for details.");
  }
  v.lastStatus = job.status;
}

// The card's headline. One number, stated once, at the top.
function renderHero(v, job) {
  const hero = qs(".job-hero", v.el);
  const num = qs(".hero-number", v.el);
  const sub = qs(".hero-sub", v.el);
  const total = job.duration || 0;
  const bar = qs(".hero-bar", v.el);
  if (bar) bar.hidden = job.status !== "review";

  if (job.status === "review") {
    const removed = activeCuts(v).reduce((n, x) => n + (x.end - x.start), 0);
    const pct = total ? (removed / total) * 100 : 0;
    hero.hidden = false;
    hero.className = "job-hero " + (pct >= 1 ? "is-good" : "is-none");
    num.textContent = pct.toFixed(1) + "%";
    const fill = bar ? qs("i", bar) : null;
    if (fill) fill.style.width = Math.max(0, Math.min(100, pct)).toFixed(1) + "%";
    sub.textContent = pct >= 1
      ? "Removing " + formatDuration(removed) + " of " + formatDuration(total) + ". New length " + formatDuration(total - removed) + "."
      : "No pauses found at this silence level. Open Details and tap Measure and suggest.";
    return;
  }
  if (job.status === "complete") {
    hero.hidden = false;
    hero.className = "job-hero is-good";
    num.textContent = "Done";
    sub.textContent = job.output_name ? "Saved as " + job.output_name : "Ready to download.";
    return;
  }
  if (job.status === "failed" || job.status === "cancelled") {
    hero.hidden = false;
    hero.className = "job-hero " + (job.status === "cancelled" ? "is-none" : "is-bad");
    num.textContent = job.status === "cancelled" ? "Stopped" : "Failed";
    sub.textContent = job.status === "cancelled"
      ? "You stopped this one. Re-scan below to try different settings."
      : "See the message below, then re-scan or delete.";
    return;
  }
  hero.hidden = true;
}

function renderQuality(view, job) {
  const box = qs(".quality-report", view.el);
  const q = job.quality;
  if (!q) { box.hidden = true; return; }
  box.hidden = false;
  // Only speak up when something is actually wrong. This used to print two
  // green "OK:" lines on every healthy recording, which is pure noise.
  const lines = [];
  if (q.clipping) lines.push("<div class=\"q-warn\">Clipping detected in " + q.clipping_count + " spot(s)</div>");
  if (q.volume_note === "quiet") lines.push("<div class=\"q-warn\">Quieter than typical speech</div>");
  else if (q.volume_note === "loud") lines.push("<div class=\"q-warn\">Louder than typical speech</div>");
  else if (q.volume_note === "unknown") lines.push("<div class=\"q-warn\">Volume check timed out, so it was skipped</div>");
  const ac = q.audio_check;
  if (ac && ac.findings && ac.findings.length) {
    ac.findings.forEach((f) => {
      lines.push("<div class=\"q-warn q-audio\"><strong>" + escapeHtml(f.label) + "</strong>" +
        "<span>" + escapeHtml(f.advice) + "</span></div>");
    });
    if (ac.stretches && ac.stretches.length) {
      const names = {};
      ac.findings.forEach((f) => { names[f.id] = f.label; });
      lines.push("<div class=\"q-stretches\"><span class=\"q-stretch-title\">Where it happens (tap to listen)</span>" +
        ac.stretches.map((x, i) => "<button type=\"button\" class=\"btn small q-stretch\" data-i=\"" + i + "\">" +
          escapeHtml(formatDuration(x.start)) + " \u00b7 " + escapeHtml(names[x.id] || x.id) + "</button>").join("") +
        "</div>");
    }
    if (ac.suggest && ac.suggest.length) {
      lines.push("<button type=\"button\" class=\"btn small q-apply\" data-suggest=\"" +
        escapeHtml(ac.suggest.join(",")) + "\">Turn on suggested cleanup</button>");
    }
  }
  if (!lines.length) {
    box.hidden = true;
    return;
  }
  box.innerHTML = lines.join("");
  box.querySelectorAll(".q-stretch").forEach((btn) => {
    btn.addEventListener("click", () => {
      const x = ac.stretches[Number(btn.dataset.i)];
      if (x && view.job) previewRegion(view, { start: Math.max(0, x.start - 1), end: x.end });
    });
  });
  const apply = qs(".q-apply", box);
  if (apply) {
    apply.addEventListener("click", () => {
      apply.dataset.suggest.split(",").forEach((k) => {
        const el = qs("#" + k);
        if (el) el.checked = true;
      });
      updateSettingsSummary();
      apply.disabled = true;
      apply.textContent = "Cleanup turned on for the next output";
    });
  }
}

function redraw(id) {
  const v = jobViews.get(id);
  if (!v || !v.job || !v.job.duration) return;
  const canvas = qs(".wave-canvas", v.el);
  const regions = qs(".regions", v.el);
  const duration = v.job.duration;
  const width = Math.max(100, Math.round(100 * v.zoom));
  canvas.style.width = width + "%";
  regions.innerHTML = "";

  (v.cuts || []).forEach((cut, index) => {
    const r = document.createElement("button");
    r.type = "button";
    r.className = "region " + (cut.keep ? "keep" : "cut") + (index === v.selectedRegion ? " selected" : "");
    r.setAttribute("aria-pressed", index === v.selectedRegion ? "true" : "false");
    r.style.left = (cut.start / duration) * 100 + "%";
    r.style.width = Math.max(0.25, ((cut.end - cut.start) / duration) * 100) + "%";
    r.title = cut.keep ? "Kept section" : "Will be removed";
    r.setAttribute("aria-label", "Section from " + formatDuration(cut.start) + " to " + formatDuration(cut.end) + " - " + (cut.keep ? "kept" : "will be removed"));
    r.addEventListener("click", () => selectRegion(id, index));
    regions.appendChild(r);
  });
  drawRuler(v, duration);
}

function rulerLabel(t) {
  const h = Math.floor(t / 3600), m = Math.floor((t % 3600) / 60), s = Math.floor(t % 60);
  const pad = (n) => (n < 10 ? "0" : "") + n;
  return h ? h + ":" + pad(m) + ":" + pad(s) : m + ":" + pad(s);
}

// A time axis under the waveform. Without one there is no way to tell where in
// a two-hour recording a red section sits. Tick spacing follows the zoom.
function drawRuler(v, duration) {
  const ruler = qs(".wave-ruler", v.el);
  const canvas = qs(".wave-canvas", v.el);
  if (!ruler || !canvas || !duration) return;
  // A closed <details> has no layout; estimate the width until it opens.
  const px = canvas.clientWidth || 320 * v.zoom;
  const steps = [1, 2, 5, 10, 15, 30, 60, 120, 300, 600, 900, 1800, 3600, 7200];
  let step = steps[steps.length - 1];
  for (let i = 0; i < steps.length; i++) {
    if ((steps[i] / duration) * px >= 64) { step = steps[i]; break; }
  }
  let html = "";
  for (let t = 0; t < duration; t += step) {
    html += '<span style="left:' + ((t / duration) * 100).toFixed(3) + '%">' + rulerLabel(t) + "</span>";
  }
  ruler.innerHTML = html;
}

let rulerResizeTimer = null;
window.addEventListener("resize", () => {
  clearTimeout(rulerResizeTimer);
  rulerResizeTimer = setTimeout(() => {
    jobViews.forEach((v) => { if (v.cuts && v.job && v.el.classList.contains("expanded")) drawRuler(v, v.job.duration); });
  }, 150);
});

function selectRegion(id, index) {
  const v = jobViews.get(id);
  if (!v || !v.cuts || !v.cuts[index]) return;
  const cut = v.cuts[index];
  const changed = v.selectedRegion !== index;
  v.selectedRegion = index;
  const inspector = qs(".region-inspector", v.el);
  inspector.hidden = false;
  qs(".region-info", v.el).textContent =
    formatDuration(cut.start) + " to " + formatDuration(cut.end) + " \u00b7 " + formatDuration(cut.end - cut.start) + " long";
  const keepBtn = qs(".keep-region", v.el), removeBtn = qs(".remove-region", v.el);
  keepBtn.setAttribute("aria-pressed", cut.keep ? "true" : "false");
  removeBtn.setAttribute("aria-pressed", cut.keep ? "false" : "true");
  // Stays open after a choice, so the result is visible; Esc or another section closes it.
  keepBtn.onclick = () => { cut.keep = true; redraw(id); updateSummary(id); selectRegion(id, index); };
  removeBtn.onclick = () => { cut.keep = false; redraw(id); updateSummary(id); selectRegion(id, index); };
  const previewBtn = qs(".preview-region", v.el);
  if (previewBtn) previewBtn.onclick = () => previewRegion(v, cut);
  if (changed) redraw(id);
}

let playingView = null;

// The <audio> element streams /api/jobs/{id}/audio, which is the ORIGINAL
// recording -- the same timeline the regions are drawn in -- so previewing a
// region and the waveform agree on what time means. Range requests (seeking)
// are handled by the server's FileResponse; nothing special is needed here.
function wireAudioPlayer(v) {
  const audio = qs(".wave-audio", v.el);
  const toggle = qs(".play-toggle", v.el);
  const timeEl = qs(".play-time", v.el);
  const head = qs(".playhead", v.el);
  if (!audio || !toggle) return;

  function ensureSource() {
    if (v.audioLoaded) return;
    audio.src = "/api/jobs/" + v.id + "/audio?source=input";
    v.audioLoaded = true;
  }

  function paint() {
    v.el.classList.toggle("is-playing", !audio.paused && !audio.ended);
    if (timeEl) timeEl.textContent = formatDuration(audio.currentTime || 0);
    if (head && v.job && v.job.duration) {
      head.hidden = audio.paused && audio.currentTime === 0;
      head.style.left = Math.min(100, (audio.currentTime / v.job.duration) * 100) + "%";
    }
  }

  audio.addEventListener("timeupdate", () => {
    paint();
    // A region preview stops itself at the region's end rather than playing on
    // into whatever comes next, which would misrepresent the section.
    if (v.previewEnd != null && audio.currentTime >= v.previewEnd) {
      audio.pause();
      v.previewEnd = null;
    }
  });
  audio.addEventListener("play", () => {
    if (playingView && playingView !== v) playingView.audio.pause();
    playingView = v; v.audio = audio;
    paint();
  });
  audio.addEventListener("pause", paint);
  audio.addEventListener("ended", () => { v.previewEnd = null; paint(); });
  audio.addEventListener("error", () => {
    if (v.audioLoaded) toast("Could not play this recording's audio.", 4000);
  });

  toggle.addEventListener("click", () => {
    ensureSource();
    if (audio.paused) audio.play().catch(() => toast("Could not play this recording's audio.", 4000));
    else audio.pause();
  });

  const ruler = qs(".wave-ruler", v.el);
  if (ruler) {
    ruler.style.cursor = "pointer";
    ruler.addEventListener("click", (e) => {
      if (!v.job || !v.job.duration) return;
      ensureSource();
      const rect = ruler.getBoundingClientRect();
      const frac = Math.min(1, Math.max(0, (e.clientX - rect.left) / rect.width));
      v.previewEnd = null;
      audio.currentTime = frac * v.job.duration;
      audio.play().catch(() => toast("Could not play this recording's audio.", 4000));
    });
  }
}

function previewRegion(v, cut) {
  const audio = qs(".wave-audio", v.el);
  if (!audio || !v.job || !v.job.duration) return;
  if (!v.audioLoaded) { audio.src = "/api/jobs/" + v.id + "/audio?source=input"; v.audioLoaded = true; }
  audio.currentTime = cut.start;
  v.previewEnd = cut.end;
  audio.play().catch(() => toast("Could not play this recording's audio.", 4000));
}

function activeCuts(v) {
  return (v.cuts || []).filter((x) => !x.keep).map((x) => ({ start: x.start, end: x.end }));
}

function updateSummary(id) {
  const v = jobViews.get(id);
  if (!v || !v.job || !v.job.meta) return;
  const cuts = activeCuts(v);
  const removed = cuts.reduce((n, x) => n + (x.end - x.start), 0);
  const total = v.job.duration || 0;
  const remaining = Math.max(0, total - removed);
  const pct = total ? (removed / total) * 100 : 0;
  const estimate = v.job.meta.estimated_processing_display
    ? (" Processing usually takes about " + v.job.meta.estimated_processing_display + " for a file this length.")
    : "";
  qs(".summary-line", v.el).innerHTML =
    "<strong>Planned change:</strong> " + formatDuration(total) + " to " + formatDuration(remaining) + ". Removing " + formatDuration(removed) + " (" + pct.toFixed(1) + "%)." + estimate;
  // Keep the headline in step with manual Keep/Remove edits.
  renderHero(v, v.job);
}

function renderLadder(v, rows, recommended) {
  const box = qs(".threshold-ladder", v.el);
  if (!box) return;
  if (!rows || !rows.length) { box.hidden = true; return; }
  const max = Math.max(1, ...rows.map((r) => r.pct));
  const lines = rows.map((r) => {
    const pick = recommended != null && r.threshold === recommended;
    return '<div class="ladder-row' + (pick ? " is-pick" : "") + '">' +
      '<span class="ladder-db">' + escapeHtml(r.threshold + " dB") + "</span>" +
      '<span class="ladder-bar"><i style="width:' + (r.pct / max * 100).toFixed(1) + '%"></i></span>' +
      '<span class="ladder-pct">' + escapeHtml(r.pct.toFixed(0) + "%") + "</span></div>";
  });
  const head = recommended != null
    ? "What each level would remove. Green is the suggested one."
    : "What each level would remove. Nothing found at any level.";
  box.innerHTML = '<p class="ladder-title">' + head + "</p>" + lines.join("");
  box.hidden = false;
}

// Measure the recording and fill in a threshold that will actually work,
// instead of making the user guess and pay for a full scan each time.
async function suggestThreshold(id) {
  const v = jobViews.get(id);
  if (!v || !v.job) return;
  const btn = qs(".suggest-btn", v.el);
  const minSil = Number(qs(".rescan-min-silence", v.el).value) || 2.0;
  try {
    if (btn) { btn.disabled = true; btn.textContent = "Measuring..."; }
    const res = await api("/api/jobs/" + id + "/probe", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ min_silence: minSil }),
    });
    renderLadder(v, res.rows, res.recommended);
    if (res.recommended != null) {
      qs(".rescan-threshold", v.el).value = res.recommended;
      toast("Suggested " + res.recommended + " dB. Tap Re-scan to apply it.", 7000);
    } else {
      toast(res.reason || "No clear pauses found at any level.", 8000);
    }
  } catch (e) {
    toast("Could not measure: " + e.message, 6000);
  } finally {
    if (btn) { btn.disabled = false; btn.textContent = "Measure and suggest"; }
  }
}

// ---------------------------------------------------------------- transcription

// A tiny markdown renderer, enough for the headings, bullets and checkboxes the
// summary prompt asks for. Everything is escaped first, so model output can
// never inject markup.
// Inline **bold**, *italic* and `code` within an already-escaped line. Applied
// AFTER escapeHtml, so the regexes match literal "**"/"*"/"`" characters, never
// HTML the model's own text might contain.
function mdInline(escaped) {
  return escaped
    .replace(/\*\*([^*]+)\*\*/g, "<strong>$1</strong>")
    .replace(/(^|[^*])\*([^*]+)\*(?!\*)/g, "$1<em>$2</em>")
    .replace(/`([^`]+)`/g, "<code>$1</code>");
}

// A handful of icons for the section headings the summary prompt is asked to
// produce (see SUMMARY_ICONS below); anything else just gets a plain heading,
// so this degrades gracefully if the model titles a section differently.
const SUMMARY_ICONS = {
  "summary": "i-text", "decisions": "i-check", "action items": "i-list",
  "numbers and references": "i-sliders", "notable figures": "i-sliders",
  "follow-up questions": "i-alert", "open questions": "i-alert", "key points": "i-list",
};

function miniMarkdown(md) {
  const lines = (md || "").split(/\r?\n/);
  const out = [];
  let inList = false, openSection = false;
  const closeList = () => { if (inList) { out.push("</ul>"); inList = false; } };
  lines.forEach((raw) => {
    const line = raw.trimEnd();
    let m = /^(#{1,4})\s+(.*)$/.exec(line);
    if (m) {
      closeList();
      const level = Math.min(4, m[1].length + 1);
      const title = m[2];
      if (level === 3) {
        // Group each "## Heading" and everything under it into its own block,
        // so CSS can give sections breathing room and a consistent divider,
        // the way a real set of typed-up meeting minutes reads -- rather than
        // one unbroken run of headings and paragraphs.
        if (openSection) out.push("</section>");
        const key = title.trim().toLowerCase();
        const icon = SUMMARY_ICONS[key];
        out.push('<section class="summary-block">');
        out.push('<h2 class="summary-block-title">' +
          (icon ? '<svg class="icon" aria-hidden="true"><use href="#' + icon + '"/></svg>' : "") +
          "<span>" + escapeHtml(title) + "</span></h2>");
        openSection = true;
      } else {
        out.push("<h" + level + ">" + escapeHtml(title) + "</h" + level + ">");
      }
      return;
    }
    m = /^[-*]\s+(.*)$/.exec(line);
    if (m) {
      if (!inList) { out.push("<ul>"); inList = true; }
      let item = m[1];
      const t = /^\[( |x|X)\]\s*(.*)$/.exec(item);
      if (t) {
        const checked = t[1].toLowerCase() === "x";
        out.push('<li class="action-item' + (checked ? " is-done" : "") + '"><i class="action-check" aria-hidden="true"></i>' +
          mdInline(escapeHtml(t[2])) + "</li>");
      } else {
        out.push("<li>" + mdInline(escapeHtml(item)) + "</li>");
      }
      return;
    }
    if (!line) { closeList(); return; }
    closeList();
    const noneRecorded = /^none recorded\.?$/i.test(line.trim());
    out.push('<p' + (noneRecorded ? ' class="muted-line"' : "") + ">" + mdInline(escapeHtml(line)) + "</p>");
  });
  closeList();
  if (openSection) out.push("</section>");
  return out.join("");
}

function renderTranscriptRow(v, job) {
  const row = qs(".transcript-row", v.el);
  if (!row) return;
  const settled = ["review", "complete", "failed", "cancelled"].indexOf(job.status) !== -1;
  row.hidden = !settled;
  if (!settled) return;

// Nothing to transcribe: analyze_job's first step reads the file's duration,
  // so a failed job with none never got past reading the audio at all, and a
  // transcribe attempt would just fail again the same way.
  const unreadable = job.status === "failed" && !job.duration && !job.output_path;
  setHidden(v.el, ".transcribe-btn", unreadable);
  const unreadableNote = qs(".unreadable-note", v.el);
  if (unreadableNote) unreadableNote.hidden = !unreadable;
  if (unreadable) {
    setHidden(v.el, ".transcribe-speakers-btn", true);
    setHidden(v.el, ".label-speakers-btn", true);
    setHidden(v.el, ".summarize-btn", true);
    setHidden(v.el, ".transcript-note", true);
    setHidden(v.el, ".speaker-banner", true);
    return;
  }

const hasTranscript = !!job.has_transcript;
   setHidden(v.el, ".summarize-btn", !hasTranscript);
   setLabel(qs(".summarize-btn", v.el), job.summary_error ? "Retry summarising" : job.has_summary ? "Summarise again" : "Summarise");
   setLabel(qs(".transcribe-btn", v.el), hasTranscript ? "Transcribe again" : "Transcribe");
   // No transcript yet: offer transcribing with speakers. A transcript exists:
   // offer labelling THAT, which skips the slow Whisper pass entirely.
   setHidden(v.el, ".transcribe-speakers-btn", hasTranscript);
   const labelBtn = qs(".label-speakers-btn", v.el);
   if (labelBtn) {
     labelBtn.hidden = !hasTranscript;
     const st = job.speaker_status;
     setLabel(labelBtn, st === "ok" || st === "partial" ? "Redo speaker labels"
       : st === "failed" ? "Retry speaker labels" : "Add speaker labels");
   }
   renderSpeakerBanner(v, job);
   renderSummaryBanner(v, job);

  const note = qs(".transcript-note", v.el);
  if (note) {
    if (hasTranscript) {
      note.textContent = "Transcript: " + (job.transcript_words || 0) + " words" +
        (job.transcript_model ? " via " + job.transcript_model : "") +
        (job.has_summary ? ". Summary ready." : ". Summarise it for action items.");
    } else {
      note.textContent = job.output_path
        ? "Transcribes the trimmed output. Timestamps are mapped back onto the original recording."
        : "Transcribes the original recording.";
    }
  }

  setHidden(v.el, ".transcript-out", !(hasTranscript || job.has_summary));
  setHidden(v.el, ".transcript-tabs", !job.has_summary);
  if (hasTranscript || job.has_summary) {
    const dl = qs(".transcript-downloads", v.el);
    if (dl) {
      const links = [];
      if (hasTranscript) {
        links.push(["Text", "/api/jobs/" + job.id + "/transcript?format=txt"]);
        links.push(["With times", "/api/jobs/" + job.id + "/transcript?format=timed"]);
        links.push(["SRT", "/api/jobs/" + job.id + "/transcript?format=srt"]);
        links.push(["VTT", "/api/jobs/" + job.id + "/transcript?format=vtt"]);
      }
      if (job.has_summary) links.push(["Summary .md", "/api/jobs/" + job.id + "/summary?format=md"]);
      const key = links.map((l) => l[0]).join(",");
      if (dl.dataset.key !== key) {
        dl.dataset.key = key;
        dl.innerHTML = links.map((l) => '<a class="chip" href="' + l[1] + '" download>' + l[0] + "</a>").join("") +
          (hasTranscript ? '<button class="chip" type="button" data-copy="' + job.id + '">Copy text</button>' : "");
      }
    }
    // Fetch the bodies once per version; the poll never carries them.
    const stamp = (job.has_summary ? "s" : "") + (hasTranscript ? "t" : "") + ":" + (job.updated_at || "");
    if (v.textStamp !== stamp) {
      v.textStamp = stamp;
      loadTranscriptBodies(job.id, hasTranscript, job.has_summary);
    }
  }
}

// One delegated handler for the "Copy text" chip, wired once per card.
document.addEventListener("click", async (e) => {
  const b = e.target.closest ? e.target.closest("[data-copy]") : null;
  if (!b) return;
  try {
    const r = await fetch("/api/jobs/" + b.dataset.copy + "/transcript?format=txt");
    if (!r.ok) throw new Error("HTTP " + r.status);
    await navigator.clipboard.writeText(await r.text());
    toast("Transcript copied.", 2500);
  } catch (err) {
    toast("Could not copy: " + err.message, 5000);
  }
});

async function loadTranscriptBodies(id, hasTranscript, hasSummary) {
  const v = jobViews.get(id);
  if (!v) return;
  try {
    if (hasSummary) {
      const sm = await api("/api/jobs/" + id + "/summary");
      const pane = qs(".summary-pane", v.el);
      if (pane) pane.innerHTML = miniMarkdown(sm.summary);
    }
    if (hasTranscript) {
      const tr = await api("/api/jobs/" + id + "/transcript");
      const pane = qs(".text-pane", v.el);
      if (pane) renderTranscriptPane(pane, tr.segments || []);
    }
    showTranscriptTab(id, hasSummary ? "summary" : "transcript");
  } catch (e) {
    console.warn("Could not load transcript", e);
    v.textStamp = null;
  }
}

// Says what the speaker labels are, and why they are missing when they are.
// The model reads the words only, so a healthy result still gets a caveat.
function renderSpeakerBanner(v, job) {
  const banner = qs(".speaker-banner", v.el);
  if (!banner) return;
  const st = job.has_transcript ? job.speaker_status : null;
  banner.hidden = !st;
  if (!st) return;
  let title, text, tone;
  if (st === "failed") {
    tone = "warn";
    title = "Speaker labels could not be added";
    text = (job.speaker_error || "Unknown error.") + " The transcript itself is fine. Fix the cause, then retry the labels without transcribing again.";
  } else if (st === "partial") {
    tone = "warn";
    title = "Some speaker labels are missing";
    text = "Part of the recording could not be labelled (" + (job.speaker_error || "unknown error") + "). Unlabelled lines take the previous speaker.";
  } else {
    tone = "info";
    const n = job.speaker_count || 0;
    title = n + (n === 1 ? " speaker" : " speakers") + " detected";
    text = "Worked out from the words alone, not the voices, so check it before relying on it.";
  }
  banner.className = "info-banner speaker-banner is-" + tone;
  setText(banner, ".sb-title", title);
  setText(banner, ".sb-text", text);
}

// Consecutive lines from one speaker read as a single turn, with an avatar and
// a stable colour per speaker. Without speakers it is a plain timestamped list.
function renderTranscriptPane(pane, segments) {
  const turns = [];
  segments.forEach((sg) => {
    const text = (sg.text || "").trim();
    if (!text) return;
    const who = sg.speaker || "";
    const start = sg.original_start != null ? sg.original_start : sg.start;
    const last = turns[turns.length - 1];
    if (who && last && last.who === who) last.text += " " + text;
    else turns.push({ who: who, start: start, text: text });
  });
  pane.innerHTML = turns.map((t) => {
    const time = "<time>" + clockOf(t.start) + "</time>";
    if (!t.who) {
      return '<div class="turn turn-plain">' + time + "<p>" + escapeHtml(t.text) + "</p></div>";
    }
    const m = /(\d+)/.exec(t.who);
    const n = m ? Number(m[1]) : 0;
    const slot = ((Math.max(1, n) - 1) % 8) + 1;
    return '<div class="turn speaker-' + slot + '">' +
      '<span class="turn-avatar" aria-hidden="true">' + escapeHtml(n || t.who.charAt(0).toUpperCase()) + "</span>" +
      '<div class="turn-body"><div class="turn-head"><strong>' + escapeHtml(t.who) + "</strong>" + time + "</div>" +
      "<p>" + escapeHtml(t.text) + "</p></div></div>";
  }).join("");
}

// Mirrors renderSpeakerBanner: a summarising failure keeps the job in review
// (see summarize_job's own error handling) rather than failing the whole
// card, so this is the only place that failure becomes visible.
function renderSummaryBanner(v, job) {
  const banner = qs(".summary-banner", v.el);
  if (!banner) return;
  const show = job.has_transcript && !!job.summary_error;
  banner.hidden = !show;
  if (!show) return;
  banner.className = "info-banner summary-banner is-warn";
  setText(banner, ".sb-title", "Summary could not be created");
  setText(banner, ".sb-text", job.summary_error + " The transcript itself is fine -- fix the cause, then try Summarise again.");
}

function clockOf(seconds) {
  seconds = Math.max(0, Math.floor(seconds || 0));
  const h = Math.floor(seconds / 3600), m = Math.floor((seconds % 3600) / 60), s = seconds % 60;
  const pad = (n) => (n < 10 ? "0" + n : "" + n);
  return pad(h) + ":" + pad(m) + ":" + pad(s);
}

function showTranscriptTab(id, which) {
  const v = jobViews.get(id);
  if (!v) return;
  setHidden(v.el, ".summary-pane", which !== "summary");
  setHidden(v.el, ".text-pane", which !== "transcript");
  [[".tab-summary", "summary"], [".tab-transcript", "transcript"]].forEach((pair) => {
    const b = qs(pair[0], v.el);
    if (!b) return;
    b.classList.toggle("active", which === pair[1]);
    b.setAttribute("aria-selected", which === pair[1] ? "true" : "false");
  });
}

async function transcribeJob(id) {
  const v = jobViews.get(id);
  if (!v || !v.job) return;
  const btn = qs(".transcribe-btn", v.el);
  if (v.job.has_transcript &&
      !confirm("Transcribe again? This replaces the existing transcript.")) return;
  try {
    if (btn) btn.disabled = true;
    const r = await api("/api/jobs/" + id + "/transcribe", {
      method: "POST", headers: { "Content-Type": "application/json" }, body: "{}",
    });
    toast("Transcribing the " + r.source + ". Long recordings take a while.", 7000);
    await loadJob(id);
    schedulePoll(500);
  } catch (e) {
    toast("Could not start transcription: " + e.message, 8000);
  } finally {
    if (btn) btn.disabled = false;
  }
}

async function transcribeWithSpeakersJob(id) {
  const v = jobViews.get(id);
  if (!v || !v.job) return;
  if (!confirm("Transcribe with speaker labels? Ollama guesses who is speaking from the words alone, so treat the labels as a best guess. It takes longer than plain transcription.")) return;
  try {
    const r = await api("/api/jobs/" + id + "/transcribe-speakers", {
      method: "POST", headers: { "Content-Type": "application/json" }, body: "{}",
    });
    toast("Transcribing with speakers (" + r.model + "). Long recordings take a while.", 8000);
    await loadJob(id);
    schedulePoll(500);
  } catch (e) {
    toast("Could not start speaker transcription: " + e.message, 8000);
  }
}

async function labelSpeakersJob(id) {
  const v = jobViews.get(id);
  if (!v || !v.job) return;
  const btn = qs(".label-speakers-btn", v.el);
  try {
    if (btn) btn.disabled = true;
    const r = await api("/api/jobs/" + id + "/label-speakers", {
      method: "POST", headers: { "Content-Type": "application/json" }, body: "{}",
    });
    toast("Labelling speakers with " + r.model + ". The transcript is not redone.", 7000);
    await loadJob(id);
    schedulePoll(500);
  } catch (e) {
    toast("Could not start speaker labelling: " + e.message, 8000);
  } finally {
    if (btn) btn.disabled = false;
  }
}

async function summarizeJob(id) {
  const v = jobViews.get(id);
  if (!v || !v.job) return;
  const btn = qs(".summarize-btn", v.el);
  try {
    if (btn) btn.disabled = true;
    const r = await api("/api/jobs/" + id + "/summarize", {
      method: "POST", headers: { "Content-Type": "application/json" }, body: "{}",
    });
    toast("Summarising with " + r.model + ".", 6000);
    await loadJob(id);
    schedulePoll(500);
  } catch (e) {
    toast("Could not start the summary: " + e.message, 9000);
  } finally {
    if (btn) btn.disabled = false;
  }
}

async function cancelJob(id) {
  const v = jobViews.get(id);
  if (!v || !v.job) return;
  if (!confirm("Stop this one now? Nothing is saved, but you can re-scan it afterwards.")) return;
  const btn = qs(".cancel-job-btn", v.el);
  const prevLabel = getLabel(btn);
  try {
    btn.classList.add("loading");
    setLabel(btn, "Stopping...");
    await api("/api/jobs/" + id + "/cancel", { method: "POST" });
    toast("Stopping...");
    await loadJob(id);
    schedulePoll(500);
  } catch (e) {
    toast("Could not stop it: " + e.message, 6000);
  } finally {
    btn.classList.remove("loading");
    setLabel(btn, prevLabel);
    btn.disabled = false;
  }
}

async function rescanJob(id) {
  const v = jobViews.get(id);
  if (!v || !v.job) return;
  const btn = qs(".rescan-btn", v.el);
  const thresholdRaw = qs(".rescan-threshold", v.el).value;
  const minSilenceRaw = qs(".rescan-min-silence", v.el).value;
  const threshold = Number(thresholdRaw);
  const minSilence = Number(minSilenceRaw);
  if (!Number.isFinite(threshold) || threshold < -90 || threshold > -5) {
    toast("Silence threshold must be between -90 and -5 dB. Lower numbers are stricter (less gets removed).", 6000);
    return;
  }
  if (!Number.isFinite(minSilence) || minSilence < 0.2 || minSilence > 60) {
    toast("Minimum pause must be between 0.2 and 60 seconds.", 6000);
    return;
  }
  const hasEdits = (v.cuts || []).some((c) => c.keep);
  const warning = hasEdits
    ? "Re-scan this recording at " + threshold + " dB / " + minSilence + "s? Your manual Keep and Remove choices will be discarded."
    : "Re-scan this recording at " + threshold + " dB / " + minSilence + "s? This can take a while for long recordings.";
  if (!confirm(warning)) return;
  try {
    btn.disabled = true;
    await api("/api/jobs/" + id + "/rescan", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ settings: { threshold: threshold, min_silence: minSilence } }),
    });
    toast("Re-scan queued. Progress shows on this card - no need to reload the page.", 6000);
    await loadJob(id);
    schedulePoll(500);
  } catch (e) {
    toast("Could not queue the re-scan: " + e.message, 6000);
  } finally {
    btn.disabled = false;
  }
}

async function processJob(id) {
  const v = jobViews.get(id);
  const btn = qs(".process-btn", v.el);
  if (!v.cuts) {
    toast("This recording has not finished scanning yet.");
    return;
  }
  try {
    btn.classList.add("loading");
    setLabel(btn, "Processing...");
    const renamed = qs(".rename-input", v.el).value.trim();
    const settings = currentSettings();
    settings.format = qs("#format").value;
    settings.cuts = activeCuts(v);
    if (renamed) settings.output_name = renamed;
    await api("/api/jobs/" + id + "/process", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(settings),
    });
    await loadJob(id);
    schedulePoll(500);
  } catch (e) {
    toast("Could not queue processing: " + e.message);
  } finally {
    btn.classList.remove("loading");
    setLabel(btn, "Process full recording");
    btn.disabled = false;
  }
}

async function downloadJob(id) {
  const v = jobViews.get(id);
  const wrap = qs(".download-progress-wrap", v.el);
  const fill = qs(".download-progress-wrap .progress-fill", v.el);
  const label = qs(".download-pct", v.el);
  wrap.hidden = false;
  fill.style.width = "0%";
  label.textContent = "Starting...";
  try {
    const r = await fetch("/api/jobs/" + id + "/download");
    if (!r.ok) throw new Error(await r.text());
    const total = Number(r.headers.get("content-length")) || 0;
    const reader = r.body.getReader();
    const chunks = [];
    let received = 0;
    while (true) {
      const result = await reader.read();
      if (result.done) break;
      chunks.push(result.value);
      received += result.value.length;
      if (total) {
        const pct = Math.round((received / total) * 100);
        fill.style.width = pct + "%";
        label.textContent = pct + "%";
      } else {
        label.textContent = formatBytes(received);
      }
    }
    const blob = new Blob(chunks);
    const url = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = url;
    // Honour "Save as": the server's filename header is ignored for a blob URL.
    const outName = v.job.output_name || "voice-trimmer-output";
    const custom = v.job.settings && v.job.settings.custom_name;
    const dot = outName.lastIndexOf(".");
    a.download = custom ? custom + (dot > 0 ? outName.slice(dot) : "") : outName;
    a.click();
    setTimeout(() => URL.revokeObjectURL(url), 1000);
    fill.style.width = "100%";
    label.textContent = "Saved";
    refreshLibraryStats();
  } catch (e) {
    label.textContent = "Download failed";
    toast(e.message);
  }
}

async function copyLink(id) {
  const url = location.origin + "/api/jobs/" + id + "/download";
  try {
    await navigator.clipboard.writeText(url);
    toast("Link copied. It works for anyone who can reach this app, until this file's retention period ends.");
  } catch (e) {
    toast("Link: " + url);
  }
}

async function deleteJob(id) {
  if (!confirm("Delete this recording, its preview, and any output now?")) return;
  try {
    await api("/api/jobs/" + id, { method: "DELETE" });
    const v = jobViews.get(id);
    if (v) v.el.remove();
    jobViews.delete(id);
    ensureEmptyState();
    refreshLibraryStats();
  } catch (e) {
    toast(e.message);
  }
}

on(document, "#selectModeBtn", "click", () => {
  selectMode.active = !selectMode.active;
  qs("#selectModeBtn").textContent = selectMode.active ? "Cancel select" : "Select";
  qsa(".job-select").forEach((el) => { el.hidden = !selectMode.active; });
  updateBatchDeleteVisibility();
});

function updateBatchDeleteVisibility() {
  const anyChecked = qsa(".job-checkbox").some((cb) => cb.checked);
  qs("#deleteSelectedBtn").hidden = !(selectMode.active && anyChecked);
}

on(document, "#deleteSelectedBtn", "click", async () => {
  const ids = [];
  jobViews.forEach((v, id) => {
    const cb = qs(".job-checkbox", v.el);
    if (cb && cb.checked) ids.push(id);
  });
  if (!ids.length) return;
  if (!confirm("Delete " + ids.length + " selected recording(s)?")) return;
  try {
    const result = await api("/api/jobs/batch-delete", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ ids: ids }),
    });
    result.deleted.forEach((id) => {
      const v = jobViews.get(id);
      if (v) v.el.remove();
      jobViews.delete(id);
    });
    if (result.skipped.length) toast(result.skipped.length + " item(s) are still processing and were skipped.");
    ensureEmptyState();
    refreshLibraryStats();
  } catch (e) {
    toast(e.message);
  }
});

let CONFIG = null;

function updateFormatHint() {
  const el = qs("#formatHint");
  if (!el || !CONFIG || !CONFIG.formats) return;
  const f = CONFIG.formats[qs("#format").value];
  if (!f) { el.textContent = ""; return; }
  const perHour = f.bytes_per_second * 3600;
  el.textContent = "About " + formatBytes(perHour) + " per hour of finished audio to download.";
}

// Per-format download size for THIS recording's actual output length. A 2h39m
// result is ~291 MB as WAV and ~27 MB as Opus, which is worth knowing before
// you tap Download on mobile data.
function updateDownloadEstimate(v, job) {
  const el = qs(".download-estimate", v.el);
  if (!el) return;
  const est = job.meta && job.meta.download_estimates;
  const fmt = (job.settings && job.settings.format) || (CONFIG && qs("#format") ? qs("#format").value : "wav");
  if (!est || !est[fmt]) { el.textContent = ""; return; }
  let line = "Download will be about " + est[fmt].display + " as " + fmt.toUpperCase() + ".";
  if (fmt !== "opus" && est.opus) {
    line += " Opus would be " + est.opus.display + ".";
  }
  el.textContent = line;
}

async function loadConfig() {
  try {
    CONFIG = await api("/api/config");
    updateFormatHint();
  } catch (e) {}
}

async function refreshLibraryStats() {
  try {
    const stats = await api("/api/library/stats");
    qs("#libraryStats").textContent = stats.total_display + " in outputs \u00b7 " + stats.file_count + (stats.file_count === 1 ? " file" : " files");
  } catch (e) {
    qs("#libraryStats").textContent = "Library size unavailable.";
  }
}

const ACTIVE_STATUSES = ["queued_analysis", "analyzing", "queued_processing", "processing",
                         "queued_transcription", "transcribing", "queued_summary", "summarizing"];
let pollTimer = null;
let pollFailures = 0;

// 1.5s while something is actually running, 5s when every job is idle, 30s
// when the tab is in the background. A 3.5h scan used to cost ~8,400 requests.
function nextPollDelay(jobs) {
  if (document.hidden) return 30000;
  const busy = (jobs || []).some((j) => ACTIVE_STATUSES.indexOf(j.status) !== -1);
  const base = busy ? 1500 : 5000;
  return pollFailures ? Math.min(60000, base * Math.pow(2, Math.min(4, pollFailures))) : base;
}

function schedulePoll(delay) {
  if (pollTimer) clearTimeout(pollTimer);
  pollTimer = setTimeout(poll, delay);
}

// Conditional polling. The server sends an ETag; we hand it back and get a
// 0-byte 304 whenever nothing has changed, which is most polls when a card is
// just sitting on screen. Sent explicitly rather than relying on the browser's
// HTTP cache, which does not revalidate fetch() requests dependably.
let lastJobsEtag = null;
let lastJobs = null;

async function poll() {
  let jobs = lastJobs;
  try {
    const headers = { "Accept": "application/json" };
    if (lastJobsEtag) headers["If-None-Match"] = lastJobsEtag;
    // slim=1: this client knows to fetch cuts separately.
    const r = await fetch("/api/jobs?slim=1", { headers: headers, cache: "no-store" });
    pollFailures = 0;
    if (r.status === 304) {
      // Byte-identical to last time: nothing to parse, nothing to re-render.
      jobs = lastJobs;
    } else if (r.ok) {
      const tag = r.headers.get("ETag");
      if (tag) lastJobsEtag = tag;
      const data = await r.json();
      jobs = data.jobs;
      lastJobs = jobs;
      jobs.forEach(renderJob);
      if (jobs.length === 0) ensureEmptyState();
    } else {
      throw new Error(r.statusText || ("HTTP " + r.status));
    }
  } catch (e) {
    pollFailures++;
    console.warn("Status check failed", e);
  } finally {
    schedulePoll(nextPollDelay(jobs));
  }
}

// Come back immediately when the user returns to the tab.
document.addEventListener("visibilitychange", () => {
  if (!document.hidden) schedulePoll(0);
});

if (templateIsStale()) {
  healStaleCache();
}

const requestedJob = new URLSearchParams(location.search).get("job");
if (requestedJob) loadJob(requestedJob, true).catch(console.warn);
poll();
refreshLibraryStats();
loadConfig();

if ("serviceWorker" in navigator) {
  navigator.serviceWorker.register("/service-worker.js").catch(console.warn);
}
