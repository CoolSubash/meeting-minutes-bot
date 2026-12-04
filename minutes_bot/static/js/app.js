"use strict";
/* Report JavaScript errors to the server so they appear in App Insights (at most 5 per page load). */
let reportedErrors = 0;
function reportError(message, source, line) {
  if (reportedErrors++ >= 5) return;
  fetch("/client-errors", { method: "POST", headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ message: String(message).slice(0, 300), source: String(source || "").slice(0, 200),
                           line: Number.isInteger(line) ? line : null, page: location.pathname }) }).catch(() => {});
}
window.addEventListener("error", event => reportError(event.message, event.filename, event.lineno));
window.addEventListener("unhandledrejection", event => reportError(event.reason && event.reason.message || event.reason, "promise"));

const $ = id => document.getElementById(id);
const MAX_SECONDS = 180;
const TRASH_ICON = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M4 7h16M9 7V4h6v3M6 7l1 13h10l1-13M10 11v5M14 11v5"/></svg>';
let authMode = "signin", recorder, recordedBlob = null, timerId;
let currentUser = null, current = null, editingItems = null, notesTimer = null, searchTimer = null;

/* ---------- helpers */
async function api(path, options) {
  const response = await fetch(path, options);
  const body = await response.json().catch(() => ({}));
  if (response.status === 401 && currentUser && !path.startsWith("/auth/")) {
    toast("Your session ended. Please sign in again.");
    setTimeout(() => location.reload(), 1200);
  }
  if (!response.ok) throw new Error(body.error || "The request failed. Please try again.");
  return body;
}
function sendJson(path, method, data) {
  return api(path, { method, headers: { "Content-Type": "application/json" }, body: JSON.stringify(data) });
}
const postJson = (path, data) => sendJson(path, "POST", data);

function formatDate(value) {
  const [year, month, day] = String(value).split("-").map(Number);
  if (!year || !month || !day) return value;
  return new Date(year, month - 1, day).toLocaleDateString("en-US", { month: "short", day: "numeric", year: "numeric" });
}
function plural(count, word) { return `${count} ${word}${count === 1 ? "" : "s"}`; }
function fill(id, nodes) { $(id).replaceChildren(...nodes); }
function element(tag, className, text) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text !== undefined) node.textContent = text;
  return node;
}
function cell(row, value, label, className) {
  const td = element("td", className, value);
  if (label) td.dataset.label = label;
  row.appendChild(td);
  return td;
}
function showError(id, message) { $(id).textContent = message; $(id).hidden = !message; }
let toastTimer;
const CHECK_ICON = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="m5 12.5 4.5 4.5L19 7.5"/></svg>';
function toast(message, { success = false } = {}) {
  const box = $("toast");
  box.hidden = true;
  box.innerHTML = success ? CHECK_ICON : "";
  box.append(message);
  void box.offsetWidth;  // restart the slide-in animation
  box.hidden = false;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => { box.hidden = true; }, 3500);
}

/* A friendly confirmation pop-up. `action` runs while the pop-up shows "working";
   if it throws, the error appears inside the pop-up and nothing closes. */
const ICONS = {
  trash: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M4 7h16M9 7V4h6v3M6 7l1 13h10l1-13M10 11v5M14 11v5"/></svg>',
  devices: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><rect x="3" y="4" width="13" height="10" rx="1.5"/><path d="M7 18h5M17 9h3a1 1 0 0 1 1 1v9a1 1 0 0 1-1 1h-3a1 1 0 0 1-1-1v-9a1 1 0 0 1 1-1z"/></svg>',
};
function askConfirm({ icon, calm = false, title, text, preview, cancelLabel = "Cancel", confirmLabel, workingLabel, danger = true, action }) {
  const dialog = $("confirm-dialog"), ok = $("confirm-ok"), cancel = $("confirm-cancel");
  $("confirm-icon").innerHTML = ICONS[icon] || "";
  $("confirm-icon").classList.toggle("calm", calm);
  $("confirm-title").textContent = title;
  $("confirm-text").textContent = text;
  $("confirm-preview").replaceChildren(...(preview || []));
  $("confirm-preview").hidden = !preview;
  showError("confirm-error", "");
  cancel.textContent = cancelLabel;
  ok.textContent = confirmLabel;
  ok.className = danger ? "btn btn-solid-danger" : "btn btn-primary";
  ok.disabled = cancel.disabled = false;

  return new Promise(resolve => {
    let working = false;
    const finish = result => {
      ok.onclick = cancel.onclick = dialog.oncancel = dialog.onclick = null;
      dialog.close();
      resolve(result);
    };
    cancel.onclick = () => finish(false);
    dialog.oncancel = event => { event.preventDefault(); if (!working) finish(false); };  // Esc key
    dialog.onclick = event => { if (event.target === dialog && !working) finish(false); }; // click outside
    ok.onclick = async () => {
      if (!action) { finish(true); return; }
      working = true;
      ok.disabled = cancel.disabled = true;
      ok.textContent = workingLabel || "Working...";
      showError("confirm-error", "");
      try {
        await action();
        finish(true);
      } catch (error) {
        working = false;
        ok.disabled = cancel.disabled = false;
        ok.textContent = "Try again";
        showError("confirm-error", error.message);
      }
    };
    dialog.showModal();
    cancel.focus();  // the safe choice is the default
  });
}
async function busy(button, label, work) {
  const original = button.textContent;
  button.disabled = true;
  button.textContent = label;
  try { return await work(); } finally { button.disabled = false; button.textContent = original; }
}

/* ---------- dates in the user's own time zone */
const localISO = (d = new Date()) => d.toLocaleDateString("en-CA");  // YYYY-MM-DD
function daysAgoISO(days) { const d = new Date(); d.setDate(d.getDate() - days); return localISO(d); }
function dayLabel(iso) {
  if (iso === localISO()) return "Today";
  if (iso === daysAgoISO(1)) return "Yesterday";
  const [y, m, d] = iso.split("-").map(Number);
  return new Date(y, m - 1, d).toLocaleDateString("en-US", { weekday: "long", month: "long", day: "numeric", year: "numeric" });
}

/* ---------- theme: Auto -> Light -> Dark */
const THEME_ICONS = {
  auto: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" aria-hidden="true"><circle cx="12" cy="12" r="8"/><path d="M12 4v16" /><path d="M12 4a8 8 0 0 1 0 16z" fill="currentColor"/></svg>',
  light: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" aria-hidden="true"><circle cx="12" cy="12" r="4"/><path d="M12 2v2M12 20v2M4.9 4.9l1.4 1.4M17.7 17.7l1.4 1.4M2 12h2M20 12h2M4.9 19.1l1.4-1.4M17.7 6.3l1.4-1.4"/></svg>',
  dark: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M20 14.5A8 8 0 0 1 9.5 4a8 8 0 1 0 10.5 10.5z"/></svg>',
};
const THEME_NAMES = { auto: "automatic", light: "light", dark: "dark" };
function currentTheme() { return document.documentElement.dataset.theme || "auto"; }
function paintThemeButtons() {
  const theme = currentTheme();
  document.querySelectorAll("[data-theme-toggle]").forEach(button => {
    button.innerHTML = THEME_ICONS[theme];
    const label = `Theme: ${THEME_NAMES[theme]} (click to change)`;
    button.setAttribute("aria-label", label);
    button.title = label;
  });
}
document.querySelectorAll("[data-theme-toggle]").forEach(button => button.addEventListener("click", () => {
  const next = { auto: "light", light: "dark", dark: "auto" }[currentTheme()];
  if (next === "auto") delete document.documentElement.dataset.theme;
  else document.documentElement.dataset.theme = next;
  try { if (next === "auto") localStorage.removeItem("theme"); else localStorage.setItem("theme", next); } catch { /* private mode */ }
  paintThemeButtons();
  toast(`Theme: ${THEME_NAMES[next]}`);
}));
paintThemeButtons();

/* ---------- sign in, sign up, forgot and reset */
const PANELS = ["main", "forgot", "sent", "checking", "expired", "reset"];
function showPanel(name) {
  PANELS.forEach(panel => { $(`panel-${panel}`).hidden = panel !== name; });
  $("auth-view").hidden = false;
}

/* password strength: length matters most, then variety; common patterns score low */
const COMMON = /^(password|passw0rd|12345678|123456789|qwerty|iloveyou|letmein|welcome|abc12345|11111111)/i;
function passwordScore(value) {
  if (value.length < 8) return value ? 1 : 0;
  if (COMMON.test(value)) return 1;
  const kinds = [/[a-z]/, /[A-Z]/, /\d/, /[^\w\s]/, /\s/].filter(re => re.test(value)).length;
  let score = 2;
  if (value.length >= 12 || kinds >= 3) score = 3;
  if (value.length >= 16 || (value.length >= 12 && kinds >= 3)) score = 4;
  return score;
}
const STRENGTH = ["", "Too weak", "Okay", "Good", "Strong"];
function watchStrength(id) {
  const update = () => {
    const value = $(id).value, score = passwordScore(value);
    document.querySelector(`[data-for="${id}"]`).dataset.score = score;
    document.querySelector(`[data-label-for="${id}"]`).textContent =
      !value ? "" : value.length < 8 ? `${8 - value.length} more character${value.length === 7 ? "" : "s"} needed` : `Strength: ${STRENGTH[score]}`;
  };
  $(id).addEventListener("input", update);
  return update;
}
["auth-password", "reset-password", "new-password"].forEach(watchStrength);
document.querySelectorAll("[data-toggle]").forEach(button => button.addEventListener("click", () => {
  const show = button.getAttribute("aria-pressed") !== "true";
  button.dataset.toggle.split(" ").forEach(id => { $(id).type = show ? "text" : "password"; });
  button.textContent = show ? "Hide" : "Show";
  button.setAttribute("aria-pressed", String(show));
  button.setAttribute("aria-label", show ? "Hide password" : "Show password");
}));
function setAuthMode(mode) {
  authMode = mode;
  const signingUp = mode === "signup";
  $("tab-signin").setAttribute("aria-pressed", String(!signingUp));
  $("tab-signup").setAttribute("aria-pressed", String(signingUp));
  $("auth-title").textContent = signingUp ? "Create your account" : "Welcome back";
  $("auth-sub").textContent = signingUp ? "Keep your meeting minutes in one private place." : "Sign in to see your meetings.";
  $("auth-submit").textContent = signingUp ? "Create account" : "Sign in";
  $("name-field").hidden = !signingUp;
  $("auth-name").disabled = !signingUp;
  $("password-hint").hidden = !signingUp;
  $("signup-strength").hidden = !signingUp;
  $("forgot-link").hidden = signingUp;
  $("auth-password").autocomplete = signingUp ? "new-password" : "current-password";
  if (signingUp) $("auth-password").minLength = 8; else $("auth-password").removeAttribute("minlength");
  $("auth-error").hidden = true;
}
$("tab-signin").addEventListener("click", () => { setAuthMode("signin"); $("auth-email").focus(); });
$("tab-signup").addEventListener("click", () => { setAuthMode("signup"); $("auth-name").focus(); });
$("password-toggle").addEventListener("click", () => {
  const show = $("auth-password").type === "password";
  $("auth-password").type = show ? "text" : "password";
  $("password-toggle").textContent = show ? "Hide" : "Show";
  $("password-toggle").setAttribute("aria-label", show ? "Hide password" : "Show password");
  $("password-toggle").setAttribute("aria-pressed", String(show));
});
$("auth-form").addEventListener("submit", async event => {
  event.preventDefault();
  showError("auth-error", "");
  await busy($("auth-submit"), authMode === "signup" ? "Creating account..." : "Signing in...", async () => {
    try {
      const data = { email: $("auth-email").value, password: $("auth-password").value };
      if (authMode === "signup") data.name = $("auth-name").value;
      const { user } = await postJson(`/auth/${authMode}`, data);
      $("auth-form").reset();
      showWorkspace(user);
    } catch (error) { showError("auth-error", error.message); }
  });
});

function openForgot() {
  $("forgot-email").value = $("forgot-email").value || $("auth-email").value;
  showError("forgot-error", "");
  showPanel("forgot");
  $("forgot-email").focus();
}
$("forgot-link").addEventListener("click", openForgot);
$("forgot-change").addEventListener("click", openForgot);
$("expired-new").addEventListener("click", () => { history.replaceState(null, "", "/"); openForgot(); });
document.querySelectorAll(".back-to-signin").forEach(button => button.addEventListener("click", () => {
  history.replaceState(null, "", "/");
  showPanel("main");
}));

let resendTimer;
function startResendCooldown(seconds = 60) {
  const button = $("forgot-resend");
  clearInterval(resendTimer);
  button.disabled = true;
  const tick = () => {
    button.textContent = seconds > 0 ? `Resend link (${seconds}s)` : "Resend link";
    button.disabled = seconds > 0;
    if (seconds-- <= 0) clearInterval(resendTimer);
  };
  tick();
  resendTimer = setInterval(tick, 1000);
}
async function sendResetLink() {
  await postJson("/auth/forgot", { email: $("forgot-email").value });
  $("sent-email").textContent = $("forgot-email").value.trim();
  showPanel("sent");
  startResendCooldown();
}
$("forgot-form").addEventListener("submit", async event => {
  event.preventDefault();
  showError("forgot-error", "");
  await busy($("forgot-submit"), "Sending...", async () => {
    try { await sendResetLink(); } catch (error) { showError("forgot-error", error.message); }
  });
});
$("forgot-resend").addEventListener("click", async () => {
  try { await sendResetLink(); toast("Sent again. Use the newest email: older links stop working."); }
  catch (error) { toast(error.message); $("forgot-resend").disabled = false; }
});

function resetToken() { return new URLSearchParams(location.search).get("reset") || ""; }
function updateResetRules() {
  const value = $("reset-password").value, confirmValue = $("reset-confirm").value;
  const rules = { length: value.length >= 8, match: value.length > 0 && value === confirmValue };
  document.querySelectorAll("#reset-rules li").forEach(li => li.classList.toggle("ok", rules[li.dataset.rule]));
  $("reset-submit").disabled = !(rules.length && rules.match);
}
$("reset-password").addEventListener("input", updateResetRules);
$("reset-confirm").addEventListener("input", updateResetRules);
async function openResetLink() {
  showPanel("checking");
  try {
    const check = await postJson("/auth/reset/check", { token: resetToken() });
    if (!check.valid) { showPanel("expired"); return; }
    $("reset-email").textContent = check.email;
    $("reset-expiry").textContent = `This link works for about ${plural(check.minutes_left, "more minute")}.`;
    showPanel("reset");
    updateResetRules();
    $("reset-password").focus();
  } catch (error) {
    showPanel("expired");
    toast(error.message);
  }
}
$("reset-form").addEventListener("submit", async event => {
  event.preventDefault();
  showError("reset-error", "");
  await busy($("reset-submit"), "Saving...", async () => {
    try {
      const { user } = await postJson("/auth/reset", { token: resetToken(), password: $("reset-password").value });
      history.replaceState(null, "", "/");
      showWorkspace(user);
      toast("Password changed. You're signed in, and other devices were signed out.");
    } catch (error) {
      if (/expired|invalid/i.test(error.message)) showPanel("expired");
      else showError("reset-error", error.message);
    }
  });
  updateResetRules();
});

$("signout").addEventListener("click", async () => {
  $("signout").disabled = true;
  try { await api("/auth/signout", { method: "POST" }); location.reload(); }
  catch (error) { $("signout").disabled = false; toast(error.message); }
});

function showWorkspace(user) {
  currentUser = user;
  setTimeout(route);
  $("auth-view").hidden = true;
  $("app-view").hidden = false;
  $("user-name").textContent = user.name;
  $("user-email").textContent = user.email;
  $("avatar").textContent = user.name.trim().charAt(0).toUpperCase();
}

/* ---------- account dialog */
const METHOD_LABELS = { password: "Email and password", google: "Google", microsoft: "Microsoft" };
$("account-open").addEventListener("click", async () => {
  const user = currentUser;
  $("acct-name").textContent = user.name;
  $("acct-email").textContent = user.email;
  $("acct-since").textContent = user.created_at ? new Date(user.created_at).toLocaleDateString() : "–";
  fill("acct-methods", user.sign_in_methods.map(method => element("span", "chip", METHOD_LABELS[method] || method)));
  $("reminders-toggle").checked = user.reminders !== false;
  const hasPassword = user.sign_in_methods.includes("password");
  $("password-heading").textContent = hasPassword ? "Change password" : "Add a password";
  $("current-password-field").hidden = !hasPassword;
  $("password-form").reset();
  $("password-done").hidden = true;
  showError("password-error", "");
  $("account-dialog").showModal();
  try {
    const stats = await api("/stats?scope=mine");
    $("acct-count").textContent = stats.total_transcriptions;
    $("acct-confidence").textContent = stats.avg_confidence == null ? "–" : `${Math.round(stats.avg_confidence * 100)}%`;
    $("acct-retries").textContent = stats.retries;
  } catch { /* stats are optional */ }
});
$("password-form").addEventListener("submit", async event => {
  event.preventDefault();
  showError("password-error", "");
  await busy($("password-submit"), "Saving...", async () => {
    try {
      const { user } = await postJson("/auth/password", {
        current_password: $("current-password").value, new_password: $("new-password").value });
      currentUser = user;
      $("password-form").reset();
      $("password-done").textContent = "Saved. Every other device was signed out.";
      $("password-done").hidden = false;
      $("password-heading").textContent = "Change password";
      $("current-password-field").hidden = false;
      fill("acct-methods", user.sign_in_methods.map(method => element("span", "chip", METHOD_LABELS[method] || method)));
    } catch (error) { showError("password-error", error.message); }
  });
});
$("signout-all").addEventListener("click", async () => {
  $("account-dialog").close();
  const done = await askConfirm({
    icon: "devices",
    title: "Sign out everywhere?",
    text: "You'll be signed out on every phone, tablet and computer, including this one. Your meetings stay safe.",
    cancelLabel: "Stay signed in",
    confirmLabel: "Sign out everywhere",
    workingLabel: "Signing out...",
    action: () => api("/auth/signout-all", { method: "POST" }),
  });
  if (done) location.reload();
  else $("account-dialog").showModal();
});

/* ---------- new meeting */
function setStatus(message, state = "") { $("status").textContent = message; $("status").className = state; }
function refreshSubmit() { $("submit").disabled = !(recordedBlob || $("file").files.length); }
function clock(seconds) { return `${Math.floor(seconds / 60)}:${String(seconds % 60).padStart(2, "0")}`; }
/* Meeting date: a live recording is always today; an upload can be today or up to
   30 days back (meetings are kept 30 days). Never in the future. The server checks too. */
const MAX_AGE_DAYS = 30;
function setDateMode(mode) {
  const date = $("date");
  date.max = localISO();
  date.min = daysAgoISO(MAX_AGE_DAYS);
  if (mode === "record") {
    date.value = localISO();
    date.disabled = true;
    $("date-hint").textContent = "Recorded now, so the date is today.";
  } else {
    date.disabled = false;
    if (!date.value || date.value > date.max || date.value < date.min) date.value = localISO();
    $("date-hint").textContent = `Today or up to ${MAX_AGE_DAYS} days ago.`;
  }
}
function dateProblem() {
  const date = $("date");
  if (!date.value) return "Pick the meeting date.";
  if (date.value > date.max) return "The meeting date can't be in the future.";
  if (date.value < date.min) return `Pick a date within the last ${MAX_AGE_DAYS} days.`;
  return "";
}
function resetCapture() {
  recordedBlob = null;
  hideCaptions();
  $("file").value = "";
  $("title").value = "";
  $("file-name").textContent = "Choose or drop a file";
  $("file-tile").classList.remove("selected");
  $("record").classList.remove("selected");
  $("record-label").textContent = "Record now";
  $("timer").textContent = "Use your microphone";
  setDateMode("upload");
  refreshSubmit();
}
setDateMode("upload");

$("record").addEventListener("click", async () => {
  if (recorder && recorder.state === "recording") { recorder.stop(); return; }
  try {
    const stream = await navigator.mediaDevices.getUserMedia({ audio: true });
    const chunks = [];
    let seconds = 0;
    recorder = new MediaRecorder(stream);
    recorder.ondataavailable = event => chunks.push(event.data);
    recorder.onstop = () => {
      clearInterval(timerId);
      stopCaptions();
      stream.getTracks().forEach(track => track.stop());
      recordedBlob = new Blob(chunks, { type: recorder.mimeType });
      $("file").value = "";
      $("file-name").textContent = "Choose or drop a file";
      $("file-tile").classList.remove("selected");
      $("record").classList.remove("recording");
      $("record").classList.add("selected");
      $("record-label").textContent = "Record again";
      $("timer").textContent = `Recording ready (${clock(seconds)})`;
      refreshSubmit();
    };
    recorder.start();
    startCaptions(stream);
    setStatus("");
    setDateMode("record");
    $("record").classList.remove("selected");
    $("record").classList.add("recording");
    $("record-label").textContent = "Stop recording";
    $("timer").textContent = `${clock(0)} of ${clock(MAX_SECONDS)}`;
    timerId = setInterval(() => {
      seconds += 1;
      $("timer").textContent = `${clock(seconds)} of ${clock(MAX_SECONDS)}`;
      if (seconds >= MAX_SECONDS) recorder.stop();
    }, 1000);
  } catch {
    setStatus("Microphone access was blocked. Allow it in your browser, or upload a file.", "error");
  }
});
$("file").addEventListener("change", () => {
  const file = $("file").files[0];
  $("file-tile").classList.toggle("selected", Boolean(file));
  $("file-name").textContent = file ? file.name : "Choose or drop a file";
  if (file) {
    hideCaptions();
    setDateMode("upload");
    recordedBlob = null;
    $("record").classList.remove("selected");
    $("record-label").textContent = "Record now";
    $("timer").textContent = "Use your microphone";
  }
  refreshSubmit();
});
$("submit").addEventListener("click", async () => {
  const form = new FormData();
  if (recordedBlob) {
    const extension = recordedBlob.type.includes("ogg") ? "ogg" : recordedBlob.type.includes("mp4") ? "m4a" : "webm";
    form.append("audio", recordedBlob, `recording.${extension}`);
  } else {
    form.append("audio", $("file").files[0]);
  }
  if (!recordedBlob) {
    const problem = dateProblem();
    if (problem) { setStatus(problem, "error"); $("date").focus(); return; }
  }
  form.append("title", $("title").value);
  form.append("meeting_date", $("date").value);
  form.append("voice", $("voice").value);
  $("submit").disabled = true;
  const progressId = randomId();
  form.append("progress_id", progressId);
  setStatus("");
  const steps = startSteps(progressId);
  try {
    const meeting = await uploadMeeting(form, steps.uploaded);
    steps.finish();
    showMeeting(meeting);
    resetCapture();
    location.hash = `#/meetings/${encodeURIComponent(meeting.meeting_id)}`;
    toast("Your minutes are ready", { success: true });
    loadRecent();
  } catch (error) {
    steps.stop();
    setStatus(error.message, "error");
  } finally {
    refreshSubmit();
  }
});

function randomId() {
  const bytes = new Uint8Array(18);
  crypto.getRandomValues(bytes);
  return btoa(String.fromCharCode(...bytes)).replace(/[+/=]/g, c => ({ "+": "-", "/": "_", "=": "" }[c]));
}

/* POST /process with a real upload percentage (fetch can't report upload progress). */
function uploadMeeting(form, onUploaded) {
  return new Promise((resolve, reject) => {
    const xhr = new XMLHttpRequest();
    xhr.open("POST", "/process");
    xhr.responseType = "json";
    xhr.upload.onprogress = event => {
      if (event.lengthComputable) $("upload-pct").textContent = `${Math.round(event.loaded / event.total * 100)}%`;
    };
    xhr.upload.onload = onUploaded;
    xhr.onload = () => {
      const body = xhr.response || {};
      if (xhr.status >= 200 && xhr.status < 300) resolve(body);
      else reject(new Error(body.error || "The request failed. Please try again."));
    };
    xhr.onerror = () => reject(new Error("Network problem: check your connection and try again."));
    xhr.send(form);
  });
}

/* The checklist under "Create minutes": the server reports which step it is on. */
const STEP_ORDER = ["upload", "transcribing", "analyzing", "extracting", "saving", "recap"];
function startSteps(progressId) {
  const list = $("steps");
  const started = Date.now();
  let current = "upload", poller = null;
  const elapsed = element("span", "elapsed");
  const paint = () => {
    const index = STEP_ORDER.indexOf(current);
    list.querySelectorAll("li").forEach(li => {
      const position = STEP_ORDER.indexOf(li.dataset.step);
      li.classList.toggle("done", position < index);
      li.classList.toggle("active", position === index);
    });
    const seconds = Math.round((Date.now() - started) / 1000);
    elapsed.textContent = clock(seconds);
    list.querySelector("li.active")?.append(elapsed);
  };
  $("upload-pct").textContent = "";
  list.hidden = false;
  paint();
  const ticker = setInterval(paint, 1000);
  const poll = async () => {
    try {
      const { step } = await api(`/process/progress/${progressId}`);
      if (STEP_ORDER.includes(step) && STEP_ORDER.indexOf(step) > STEP_ORDER.indexOf(current)) { current = step; paint(); }
    } catch { /* keep the last known step */ }
  };
  return {
    uploaded() { if (current === "upload") { current = "transcribing"; paint(); } poller = setInterval(poll, 1000); },
    finish() { clearInterval(ticker); clearInterval(poller); list.hidden = true; },
    stop() { clearInterval(ticker); clearInterval(poller); list.hidden = true; },
  };
}

/* ---------- results */
function statusOf(item) {
  if (item.done) return ["Done", "badge done"];
  return item.needs_review ? ["Needs review", "badge review"] : ["Ready", "badge"];
}
function showMeeting(meeting, { scroll = true } = {}) {
  current = meeting;
  editingItems = null;
  const items = meeting.action_items || [], decisions = meeting.decisions || [];
  const tone = meeting.sentiment.label.charAt(0).toUpperCase() + meeting.sentiment.label.slice(1);

  $("results").hidden = false;
  $("results-title").textContent = meeting.title;
  $("result-meta").textContent = `${formatDate(meeting.meeting_date)} · ${tone} tone`;
  $("export-md").href = `/meetings/${encodeURIComponent(meeting.meeting_id)}/export?format=md`;
  $("share-open").hidden = !emailEnabled;

  if (meeting.summary_audio) { $("player").src = "data:audio/mp3;base64," + meeting.summary_audio; $("player").hidden = false; }
  else if (!scroll) { /* keep the recap that is already loaded */ }
  else { $("player").removeAttribute("src"); $("player").hidden = true; }

  $("stat-decisions").textContent = decisions.length;
  $("stat-confidence").textContent = `${Math.round(meeting.confidence * 100)}%`;
  fill("decisions", decisions.length
    ? decisions.map(decision => element("li", "", decision.text))
    : [element("li", "none", "No decisions found.")]);

  renderItems();
  $("notes").value = meeting.notes || "";
  $("notes-state").textContent = meeting.notes ? "Saved" : "";
  renderTranscript(meeting);
  renderSpeakers(meeting);
  renderQualityNote(meeting);
  fill("phrases", (meeting.key_phrases || []).map(phrase => element("span", "tag", phrase)));
  fill("entities", (meeting.entities || []).map(entity => {
    const row = document.createElement("tr");
    cell(row, entity.text); cell(row, entity.category); cell(row, `${Math.round(entity.confidence * 100)}%`);
    return row;
  }));

}

function renderItems() {
  const editing = editingItems !== null;
  const items = editing ? editingItems : (current.action_items || []);
  const saved = current.action_items || [];
  const done = saved.filter(item => item.done).length;
  $("stat-items").textContent = saved.length;
  $("stat-review").textContent = saved.filter(item => item.needs_review && !item.done).length;
  $("items-progress").textContent = saved.length ? `${done} of ${saved.length} done` : "";
  $("calendar-open").disabled = !saved.some(item => item.due_date);
  $("calendar-open").title = $("calendar-open").disabled ? "No action items have a due date yet" : "";
  ["items-add", "items-cancel", "items-save"].forEach(id => { $(id).hidden = !editing; });
  $("items-edit").hidden = editing;
  $("items-empty").hidden = items.length > 0;
  $("items-wrap").hidden = items.length === 0;

  fill("items", items.map((item, index) => {
    const row = document.createElement("tr");
    row.classList.toggle("done", Boolean(item.done) && !editing);
    const check = document.createElement("input");
    check.type = "checkbox";
    check.className = "done-box";
    check.checked = Boolean(item.done);
    check.setAttribute("aria-label", `Mark "${item.task}" done`);
    check.addEventListener("change", () => {
      if (editing) { item.done = check.checked; return; }
      toggleDone(item.id, check.checked);
    });
    cell(row, "", "Done").appendChild(check);
    if (editing) {
      const input = (value, type, label, key, placeholder) => {
        const field = document.createElement("input");
        field.className = "cell-input";
        field.type = type;
        field.value = value || "";
        field.placeholder = placeholder || "";
        field.setAttribute("aria-label", label);
        field.addEventListener("input", () => { item[key] = field.value; });
        return field;
      };
      cell(row, "", "Task").appendChild(input(item.task, "text", "Task", "task", "What needs doing"));
      cell(row, "", "Owner").appendChild(input(item.owner, "text", "Owner", "owner", "Unassigned"));
      cell(row, "", "Due").appendChild(input(item.due_date, "date", "Due date", "due_date"));
      const remove = element("button", "icon-btn");
      remove.type = "button";
      remove.innerHTML = TRASH_ICON;
      remove.setAttribute("aria-label", `Remove "${item.task || "item"}"`);
      remove.addEventListener("click", () => { editingItems.splice(index, 1); renderItems(); });
      cell(row, "", "Remove").appendChild(remove);
    } else {
      cell(row, "", "Task").appendChild(element("span", "task-text", item.task));
      cell(row, item.owner || "Unassigned", "Owner", item.owner ? "" : "muted");
      cell(row, item.due_date ? formatDate(item.due_date) : "No date", "Due", item.due_date ? "" : "muted");
      const [label, cls] = statusOf(item);
      cell(row, "", "Status").appendChild(element("span", cls, label));
    }
    return row;
  }));
}

async function saveItems(items) {
  const updated = await sendJson(`/meetings/${encodeURIComponent(current.meeting_id)}`, "PATCH", { action_items: items });
  current = { ...current, ...updated, summary_audio: current.summary_audio };
  return current;
}
async function toggleDone(itemId, done) {
  const items = current.action_items.map(item => item.id === itemId ? { ...item, done } : item);
  try { await saveItems(items); renderItems(); toast(done ? "Marked done" : "Marked not done"); refreshMeetings(); }
  catch (error) { toast(error.message); renderItems(); }
}
$("items-edit").addEventListener("click", () => {
  editingItems = (current.action_items || []).map(item => ({ ...item }));
  renderItems();
});
$("items-cancel").addEventListener("click", () => { editingItems = null; renderItems(); });
$("items-add").addEventListener("click", () => {
  editingItems.push({ task: "", owner: "", due_date: "", done: false });
  renderItems();
  const inputs = $("items").querySelectorAll("tr:last-child input[type=text]");
  if (inputs[0]) inputs[0].focus();
});
$("items-save").addEventListener("click", () => busy($("items-save"), "Saving...", async () => {
  const cleaned = editingItems.filter(item => (item.task || "").trim());
  try {
    await saveItems(cleaned);
    editingItems = null;
    renderItems();
    toast("Action items saved", { success: true });
    refreshMeetings();
  } catch (error) { toast(error.message); }
}));

/* rename */
$("rename").addEventListener("click", () => {
  const heading = $("results-title");
  const input = element("input", "title-input");
  input.value = current.title;
  input.maxLength = 120;
  input.setAttribute("aria-label", "Meeting title");
  heading.replaceWith(input);
  input.focus();
  input.select();
  let finished = false;
  const finish = async save => {
    if (finished) return;
    finished = true;
    const title = input.value.trim();
    input.replaceWith(heading);
    if (!save || !title || title === current.title) return;
    try {
      const updated = await sendJson(`/meetings/${encodeURIComponent(current.meeting_id)}`, "PATCH", { title });
      current = { ...current, ...updated, summary_audio: current.summary_audio };
      heading.textContent = current.title;
      toast("Renamed", { success: true });
      refreshMeetings();
    } catch (error) { toast(error.message); }
  };
  input.addEventListener("keydown", event => {
    if (event.key === "Enter") finish(true);
    if (event.key === "Escape") finish(false);
  });
  input.addEventListener("blur", () => finish(true));
});

/* quick notes: saved automatically */
$("notes").addEventListener("input", () => {
  $("notes-state").textContent = "Typing...";
  clearTimeout(notesTimer);
  const meetingId = current.meeting_id, notes = $("notes").value;
  notesTimer = setTimeout(async () => {
    $("notes-state").textContent = "Saving...";
    try {
      await sendJson(`/meetings/${encodeURIComponent(meetingId)}`, "PATCH", { notes });
      if (current && current.meeting_id === meetingId) current.notes = notes;
      $("notes-state").textContent = "Saved";
      refreshMeetings();
    } catch (error) { $("notes-state").textContent = error.message; }
  }, 800);
});

/* ---------- calendar: confirm dates, then add */
function nextDay(iso) {
  const [y, m, d] = iso.split("-").map(Number);
  return new Date(Date.UTC(y, m - 1, d + 1)).toISOString().slice(0, 10);
}
function googleLink(item) {
  const params = new URLSearchParams({
    action: "TEMPLATE",
    text: `${item.task} (${item.owner || "Unassigned"})`,
    dates: `${item.due_date.replaceAll("-", "")}/${nextDay(item.due_date).replaceAll("-", "")}`,
    details: `From meeting: ${current.title}`,
  });
  return `https://calendar.google.com/calendar/render?${params}`;
}
function outlookLink(item) {
  const params = new URLSearchParams({
    path: "/calendar/action/compose", rru: "addevent", allday: "true",
    subject: `${item.task} (${item.owner || "Unassigned"})`,
    startdt: item.due_date, enddt: nextDay(item.due_date),
    body: `From meeting: ${current.title}`,
  });
  return `https://outlook.live.com/calendar/0/deeplink/compose?${params}`;
}
let calendarDraft = [];
function renderCalendarRows() {
  fill("calendar-rows", calendarDraft.map(item => {
    const row = element("div", "cal-row");
    row.classList.toggle("off", !item.include);
    const check = document.createElement("input");
    check.type = "checkbox";
    check.className = "done-box";
    check.checked = item.include;
    check.setAttribute("aria-label", `Include "${item.task}"`);
    check.addEventListener("change", () => { item.include = check.checked; renderCalendarRows(); });
    const text = element("div");
    text.append(element("strong", "", item.task), element("span", "who", item.owner || "Unassigned"));
    const date = document.createElement("input");
    date.type = "date";
    date.className = "cell-input";
    date.value = item.due_date || "";
    date.setAttribute("aria-label", `Date for "${item.task}"`);
    date.addEventListener("change", () => { item.due_date = date.value; if (date.value) item.include = true; renderCalendarRows(); });
    row.append(check, text, date);
    if (item.include && item.due_date) {
      const links = element("div", "cal-links");
      const google = element("a", "btn btn-sm", "Add to Google Calendar");
      google.href = googleLink(item); google.target = "_blank"; google.rel = "noopener";
      const outlook = element("a", "btn btn-sm", "Add to Outlook");
      outlook.href = outlookLink(item); outlook.target = "_blank"; outlook.rel = "noopener";
      links.append(google, outlook);
      row.append(links);
    }
    return row;
  }));
  const count = calendarDraft.filter(item => item.include && item.due_date).length;
  $("calendar-ics").textContent = count ? `Confirm and download ${plural(count, "event")} (.ics)` : "Pick at least one dated item";
  $("calendar-ics").disabled = count === 0;
}
$("calendar-open").addEventListener("click", () => {
  calendarDraft = (current.action_items || []).filter(item => !item.done)
    .map(item => ({ ...item, include: Boolean(item.due_date) }));
  showError("calendar-error", "");
  renderCalendarRows();
  $("calendar-dialog").showModal();
});
$("calendar-cancel").addEventListener("click", () => $("calendar-dialog").close());
$("calendar-ics").addEventListener("click", () => busy($("calendar-ics"), "Saving...", async () => {
  try {
    // Save any date the user corrected, so the meeting and the calendar agree.
    const changed = new Map(calendarDraft.map(item => [item.id, item.due_date || null]));
    const items = current.action_items.map(item =>
      changed.has(item.id) && changed.get(item.id) !== item.due_date ? { ...item, due_date: changed.get(item.id) } : item);
    if (items.some((item, i) => item !== current.action_items[i])) { await saveItems(items); renderItems(); }
    const selected = calendarDraft.filter(item => item.include && item.due_date).map(item => item.id);
    location.href = `/meetings/${encodeURIComponent(current.meeting_id)}/export?format=ics&items=${selected.join(",")}`;
    $("calendar-dialog").close();
    toast("Calendar file downloaded. Open it to add the events.");
  } catch (error) { showError("calendar-error", error.message); }
}));

/* ---------- pages: #/new, #/meetings, #/meetings/<id> */
function showView(name) {
  ["new", "list", "meeting", "tasks"].forEach(view => { $(`view-${view}`).hidden = view !== name; });
  document.querySelectorAll("[data-nav]").forEach(link => {
    const section = { new: "new", tasks: "tasks", list: "meetings", meeting: "meetings" }[name];
    const active = link.dataset.nav === section;
    if (active) link.setAttribute("aria-current", "page"); else link.removeAttribute("aria-current");
  });
}
async function route() {
  if (!currentUser) return;
  const hash = location.hash || "#/new";
  if (hash.startsWith("#/meetings/")) {
    const id = decodeURIComponent(hash.slice("#/meetings/".length));
    showView("meeting");
    if (!current || current.meeting_id !== id) {
      $("results").hidden = true;
      try { showMeeting(await api(`/meetings/${encodeURIComponent(id)}`)); }
      catch (error) { toast(error.message); location.hash = "#/meetings"; return; }
    }
    document.title = `${current.title} · Meeting Minutes Bot`;
  } else if (hash === "#/tasks") {
    showView("tasks");
    document.title = "My tasks · Meeting Minutes Bot";
    loadTasks();
  } else if (hash === "#/meetings") {
    showView("list");
    document.title = "My meetings · Meeting Minutes Bot";
    loadList();
  } else {
    showView("new");
    document.title = "Meeting Minutes Bot";
    loadRecent();
  }
  window.scrollTo(0, 0);
}
window.addEventListener("hashchange", route);
function openMeeting(meetingId) { location.hash = `#/meetings/${encodeURIComponent(meetingId)}`; }
function refreshMeetings() { loadRecent(); if (!$("view-list").hidden) loadList(); }

/* one meeting row, used on the list page and in the recent sidebar */
function meetingRow(meeting, compact) {
  const item = element("li", compact ? "history-item" : "meeting-row");
  item.dataset.id = meeting.meeting_id;
  const open = element("button", compact ? "history-open" : "meeting-open");
  open.type = "button";
  open.addEventListener("click", () => openMeeting(meeting.meeting_id));
  const title = element("strong", "", meeting.title);
  if (meeting.has_notes) { const dot = element("span", "note-dot"); dot.title = "Has notes"; title.append(dot); }
  if (compact) {
    open.append(title, element("span", "", `${formatDate(meeting.meeting_date)} · ${plural(meeting.action_item_count, "task")}`));
  } else {
    const [y, m, d] = meeting.meeting_date.split("-").map(Number);
    const badge = element("span", "meeting-date");
    badge.setAttribute("aria-hidden", "true");
    badge.append(element("b", "", String(d)), element("span", "", new Date(y, m - 1, d).toLocaleDateString("en-US", { month: "short" })));
    const main = element("span", "meeting-main");
    const meta = element("span", "meeting-meta");
    meta.append(element("span", "", plural(meeting.action_item_count, "action item")), element("span", "", plural(meeting.decision_count, "decision")));
    if (meeting.has_notes) meta.append(element("span", "", "Notes"));
    main.append(title, meta);
    open.append(badge, main, element("span", "meeting-arrow", "›"));
  }
  const remove = element("button", "icon-btn");
  remove.type = "button";
  remove.innerHTML = TRASH_ICON;
  remove.setAttribute("aria-label", `Delete ${meeting.title}`);
  remove.title = "Delete";
  remove.addEventListener("click", () => removeMeeting(meeting));
  item.append(open, remove);
  return item;
}

/* ---------- My tasks */
let taskShow = "open", allTasks = [];
function dueInfo(task) {
  if (!task.due_date) return { group: "none", label: "No date", cls: "" };
  const today = localISO(), tomorrow = daysAgoISO(-1), week = daysAgoISO(-7);
  const label = formatDate(task.due_date);
  if (task.done) return { group: "done", label, cls: "" };
  if (task.due_date < today) return { group: "overdue", label: `Overdue · ${label}`, cls: "late" };
  if (task.due_date === today) return { group: "today", label: "Today", cls: "soon" };
  if (task.due_date === tomorrow) return { group: "tomorrow", label: "Tomorrow", cls: "soon" };
  if (task.due_date <= week) return { group: "week", label, cls: "" };
  return { group: "later", label, cls: "" };
}
const TASK_GROUPS = [["overdue", "Overdue"], ["today", "Today"], ["tomorrow", "Tomorrow"],
  ["week", "This week"], ["later", "Later"], ["none", "No due date"], ["done", "Done"]];

function taskRow(task) {
  const info = dueInfo(task);
  const row = element("li", "task-row" + (task.done ? " is-done" : ""));
  const check = document.createElement("input");
  check.type = "checkbox";
  check.className = "done-box";
  check.checked = Boolean(task.done);
  check.setAttribute("aria-label", `Mark "${task.task}" ${task.done ? "not done" : "done"}`);
  check.addEventListener("change", () => setTaskDone(task, check.checked, check));
  const body = element("div", "task-body");
  const meta = element("div", "task-meta");
  meta.append(element("span", "", task.owner || "Unassigned"));
  const link = element("a", "", `from ${task.meeting_title}`);
  link.href = `#/meetings/${encodeURIComponent(task.meeting_id)}`;
  meta.append(link);
  body.append(element("strong", "", task.task), meta);
  row.append(check, body, element("span", `due ${info.cls}`, info.label));
  return row;
}

async function setTaskDone(task, done, checkbox) {
  checkbox.disabled = true;
  try {
    await sendJson(`/tasks/${encodeURIComponent(task.meeting_id)}/${encodeURIComponent(task.id)}`, "PATCH", { done });
    task.done = done;
    if (current && current.meeting_id === task.meeting_id) current = null;  // reload it next time it opens
    toast(done ? "Nice, task done" : "Moved back to your to-do list", { success: done });
    renderTasks();
  } catch (error) {
    checkbox.checked = !done;
    toast(error.message);
  } finally {
    checkbox.disabled = false;
  }
}

function renderTasks() {
  const query = $("tasks-search").value.trim().toLowerCase();
  const matches = allTasks.filter(task =>
    (taskShow === "all" || (taskShow === "done") === Boolean(task.done)) &&
    (!query || [task.task, task.owner, task.meeting_title].some(text => (text || "").toLowerCase().includes(query))));
  const open = allTasks.filter(task => !task.done);
  const overdue = open.filter(task => dueInfo(task).group === "overdue").length;
  $("tasks-summary").textContent = `${plural(open.length, "task")} to do` + (overdue ? ` · ${overdue} overdue` : "") +
    ` · ${allTasks.length - open.length} done`;
  $("nav-tasks").textContent = open.length;
  $("nav-tasks").hidden = open.length === 0;

  const groups = new Map(TASK_GROUPS.map(([key]) => [key, []]));
  matches.forEach(task => groups.get(dueInfo(task).group).push(task));
  fill("task-groups", TASK_GROUPS.filter(([key]) => groups.get(key).length).map(([key, title]) => {
    const section = element("section", `task-group ${key}`);
    const heading = element("h2", "", title);
    heading.append(element("span", "nav-count", String(groups.get(key).length)));
    const list = element("ul", "task-list");
    list.append(...groups.get(key).map(taskRow));
    section.append(heading, list);
    return section;
  }));
  $("tasks-empty").hidden = matches.length > 0;
  if (!matches.length) {
    const nothingYet = allTasks.length === 0;
    $("tasks-empty-title").textContent = nothingYet ? "No tasks yet" : query ? "No tasks match" : taskShow === "done" ? "Nothing done yet" : "All caught up";
    $("tasks-empty-text").textContent = nothingYet
      ? "Action items from your meetings will show up here."
      : query ? "Try another word." : taskShow === "done" ? "Tick a task when it's finished and it moves here." : "Every task is done. Nice work.";
  }
}

async function loadTasks() {
  try {
    allTasks = (await api("/tasks")).tasks;
    renderTasks();
  } catch (error) { toast(error.message); }
}
async function loadTaskCount() {
  try {
    const { open } = await api("/tasks");
    $("nav-tasks").textContent = open;
    $("nav-tasks").hidden = open === 0;
  } catch { /* the badge is optional */ }
}
document.querySelectorAll("[data-show]").forEach(chip => chip.addEventListener("click", () => {
  taskShow = chip.dataset.show;
  document.querySelectorAll("[data-show]").forEach(other => other.setAttribute("aria-pressed", String(other === chip)));
  renderTasks();
}));
$("tasks-search").addEventListener("input", renderTasks);

async function loadRecent() {
  try {
    const { meetings } = await api("/meetings");
    $("nav-count").textContent = meetings.length;
    $("nav-count").hidden = meetings.length === 0;
    $("history-empty").hidden = meetings.length > 0;
    fill("history", meetings.slice(0, 5).map(meeting => meetingRow(meeting, true)));
    loadTaskCount();
  } catch (error) { toast(error.message); }
}

/* ---------- My meetings page: search and date filters */
let dateRange = "all";
function rangeDates() {
  if (dateRange === "today") return [localISO(), localISO()];
  if (dateRange === "7") return [daysAgoISO(6), localISO()];
  if (dateRange === "30") return [daysAgoISO(29), localISO()];
  if (dateRange === "custom") return [$("list-from").value, $("list-to").value];
  return ["", ""];
}
function setRange(range) {
  dateRange = range;
  document.querySelectorAll("[data-range]").forEach(chip => chip.setAttribute("aria-pressed", String(chip.dataset.range === range)));
  $("custom-range").hidden = range !== "custom";
  if (range === "custom") {
    if (!$("list-from").value) $("list-from").value = daysAgoISO(13);
    if (!$("list-to").value) $("list-to").value = localISO();
  }
  loadList();
}
document.querySelectorAll("[data-range]").forEach(chip => chip.addEventListener("click", () => setRange(chip.dataset.range)));
["list-from", "list-to"].forEach(id => $(id).addEventListener("change", loadList));
$("list-search").addEventListener("input", () => { clearTimeout(searchTimer); searchTimer = setTimeout(loadList, 250); });
function clearFilters() { $("list-search").value = ""; $("list-from").value = ""; $("list-to").value = ""; setRange("all"); }
$("list-clear").addEventListener("click", clearFilters);

let listRequest = 0;
async function loadList() {
  const query = $("list-search").value.trim();
  const [from, to] = rangeDates();
  const filtered = Boolean(query || from || to);
  $("list-clear").hidden = !filtered;
  const params = new URLSearchParams();
  if (query) params.set("q", query);
  if (from) params.set("from", from);
  if (to) params.set("to", to);
  const request = ++listRequest;
  try {
    const { meetings } = await api(`/meetings${params.toString() ? "?" + params : ""}`);
    if (request !== listRequest) return;  // a newer search already answered
    const when = { all: "", today: " today", 7: " in the last 7 days", 30: " in the last 30 days",
                   custom: from && to ? ` from ${formatDate(from)} to ${formatDate(to)}` : "" }[dateRange];
    $("list-summary").textContent = `${plural(meetings.length, "meeting")}${when}${query ? ` matching "${query}"` : ""}`;

    const groups = new Map();
    meetings.forEach(meeting => {
      if (!groups.has(meeting.meeting_date)) groups.set(meeting.meeting_date, []);
      groups.get(meeting.meeting_date).push(meeting);
    });
    fill("list-groups", [...groups].map(([day, items]) => {
      const group = element("section", "date-group");
      const list = element("ul", "meeting-list");
      list.append(...items.map(meeting => meetingRow(meeting, false)));
      group.append(element("h2", "", dayLabel(day)), list);
      return group;
    }));

    $("list-empty").hidden = meetings.length > 0;
    if (!meetings.length) {
      $("list-empty-title").textContent = filtered ? "No meetings match" : "No meetings yet";
      $("list-empty-text").textContent = filtered
        ? "Try another word, or widen the date range."
        : "Record or upload your first meeting and it will show up here.";
      $("list-empty-action").textContent = filtered ? "Clear filters" : "Create your first meeting";
      $("list-empty-action").onclick = filtered ? clearFilters : () => { location.hash = "#/new"; };
    }
  } catch (error) { toast(error.message); }
}

async function removeMeeting(meeting) {
  const details = [formatDate(meeting.meeting_date), plural(meeting.action_item_count, "action item")];
  if (meeting.has_notes) details.push("has notes");
  const deleted = await askConfirm({
    icon: "trash",
    title: "Delete this meeting?",
    text: "Its transcript, decisions, action items and notes will be removed for good. This can't be undone.",
    preview: [element("strong", "", meeting.title), element("span", "", details.join(" · "))],
    cancelLabel: "Keep meeting",
    confirmLabel: "Delete meeting",
    workingLabel: "Deleting...",
    action: () => api(`/meetings/${encodeURIComponent(meeting.meeting_id)}`, { method: "DELETE" }),
  });
  if (!deleted) return;
  const rows = document.querySelectorAll(`[data-id="${CSS.escape(meeting.meeting_id)}"]`);
  rows.forEach(row => row.classList.add("leaving"));
  if (rows.length) await new Promise(done => setTimeout(done, 250));
  toast(`"${meeting.title}" was deleted`, { success: true });
  if (current && current.meeting_id === meeting.meeting_id) {
    current = null;
    if (location.hash.startsWith("#/meetings/")) { location.hash = "#/meetings"; return; }
  }
  refreshMeetings();
}
$("meeting-delete").addEventListener("click", () => removeMeeting({
  meeting_id: current.meeting_id, title: current.title, meeting_date: current.meeting_date,
  action_item_count: (current.action_items || []).length, has_notes: Boolean(current.notes) }));

/* ---------- Part H: highlight words Azure Speech was less than 70% sure about */
function renderTranscript(meeting) {
  const box = $("transcript");
  box.textContent = "";
  const flagged = new Set(meeting.low_confidence_tokens || []);
  const lowWords = meeting.low_confidence_words || [];
  const confidences = lowWords.map(word => word.confidence);
  let flagIndex = 0, tokenIndex = 0;
  // Flags are word positions in the whole transcript; turns hold the same words in the same order.
  const appendWords = (target, text) => text.split(/\s+/).filter(Boolean).forEach((token, index) => {
    if (index) target.append(" ");
    if (flagged.has(tokenIndex)) {
      const mark = element("mark", "low-word", token);
      const score = confidences[flagIndex++];
      mark.title = score != null ? `Low confidence: ${Math.round(score * 100)}%` : "Low confidence";
      target.append(mark);
    } else {
      target.append(token);
    }
    tokenIndex += 1;
  });
  const turns = meeting.turns || [];
  if (meeting.speakers > 1) {
    const order = [...new Set(turns.map(turn => turn.speaker))];
    turns.forEach(turn => {
      const line = element("p", "turn");
      line.append(element("span", `turn-who s${(order.indexOf(turn.speaker) % 4) + 1}`, turn.speaker));
      if (turn.at != null) line.append(element("span", "turn-at", clock(Math.round(turn.at))));
      appendWords(line, turn.text);
      box.append(line);
    });
  } else {
    appendWords(box, meeting.transcript || "");
  }
  $("transcript-summary").textContent = lowWords.length
    ? `Transcript · ${plural(lowWords.length, "word")} to double-check`
    : "Transcript";
  $("transcript-details").open = lowWords.length > 0;
}
/* ---------- speakers: name the voices Azure told apart */
function renderSpeakers(meeting) {
  const names = [...new Set((meeting.turns || []).map(turn => turn.speaker))];
  const ownsTask = name => (meeting.action_items || []).some(item => item.owner === name);
  // Only worth asking when there are several voices, or a task is owned by "Speaker 1".
  $("speakers-block").hidden = !(names.length > 1 || names.some(ownsTask));
  $("speakers-state").textContent = "";
  fill("speaker-fields", names.map(name => {
    const label = element("label", "", name);
    const input = document.createElement("input");
    input.value = /^Speaker \d+$/.test(name) ? "" : name;
    input.placeholder = /^Speaker \d+$/.test(name) ? "Their name" : name;
    input.maxLength = 60;
    input.dataset.speaker = name;
    label.append(input);
    return label;
  }));
}
$("speakers-form").addEventListener("submit", event => {
  event.preventDefault();
  const speakers = {};
  document.querySelectorAll("#speaker-fields input").forEach(input => {
    const name = input.value.trim().replace(/\s+/g, " ");
    if (name && name !== input.dataset.speaker) speakers[input.dataset.speaker] = name;
  });
  if (!Object.keys(speakers).length) { $("speakers-state").textContent = "Type a name first"; return; }
  busy($("speakers-save"), "Saving...", async () => {
    try {
      const updated = await sendJson(`/meetings/${encodeURIComponent(current.meeting_id)}`, "PATCH", { speakers });
      current = { ...current, ...updated, summary_audio: current.summary_audio };
      renderItems();
      renderTranscript(current);
      renderSpeakers(current);
      $("speakers-state").textContent = "Saved";
      toast("Names saved. Tasks updated too.", { success: true });
      refreshMeetings();
    } catch (error) { toast(error.message); }
  });
});

function renderQualityNote(meeting) {
  const note = $("quality-note"), retry = meeting.retry;
  const pct = value => `${Math.round(value * 100)}%`;
  note.hidden = true;
  note.className = "quality-note";
  if (!retry || !retry.attempted) return;
  const improved = retry.chosen_language !== retry.first_language;
  const how = retry.retry_audio === "enhanced" ? `cleaned-up audio with the ${retry.retry_language} model` : `the ${retry.retry_language} model`;
  note.replaceChildren(element("b", "", "Low confidence, so we tried again. "),
    improved
      ? `The first pass scored ${pct(retry.first_confidence)}; a second pass on ${how} scored ${pct(retry.retry_confidence)}, so that transcript is shown.`
      : retry.retry_confidence == null
        ? `The first pass scored ${pct(retry.first_confidence)}; the second pass did not finish, so the first transcript is kept.`
        : `The first pass scored ${pct(retry.first_confidence)}; a second pass on ${how} scored ${pct(retry.retry_confidence)}, so the first transcript is kept.`);
  note.classList.toggle("warn", meeting.confidence < retry.threshold);
  note.hidden = false;
}

/* ---------- build footer */
fetch("/version").then(r => r.json()).then(info => {
  if (info.source !== "github-actions") return;
  const when = info.deployed_at ? new Date(info.deployed_at).toLocaleString() : "";
  $("build-footer").textContent = `Deployed by GitHub Actions · commit ${info.commit}${when ? " · " + when : ""}`;
  $("build-footer").hidden = false;
}).catch(() => {});

/* ---------- start */
setAuthMode("signin");
const params = new URLSearchParams(location.search);
if (params.get("auth_error")) {
  showError("auth-banner", params.get("auth_error"));
  history.replaceState(null, "", "/");
}
api("/auth/me")
  .then(({ user, providers, password_reset, live_captions }) => {
    emailEnabled = Boolean(password_reset);
    liveEnabled = Boolean(live_captions);
    $("live-option").hidden = !liveEnabled;
    $("oauth-google").hidden = !providers.google;
    $("oauth-microsoft").hidden = !providers.microsoft;
    $("oauth").hidden = !(providers.google || providers.microsoft);
    if (params.get("reset")) { openResetLink(); return; }
    if (user) showWorkspace(user); else $("auth-view").hidden = false;
  })
  .catch(() => { $("auth-view").hidden = false; });

/* ---------- share the minutes by email */
let emailEnabled = false;
const EMAIL_RE = /^[^@\s]+@[^@\s]+\.[^@\s]+$/;
const people = count => (count === 1 ? "1 person" : `${count} people`);
function shareAddresses() {
  return [...new Set($("share-emails").value.split(/[,;\s]+/).map(a => a.trim().toLowerCase()).filter(Boolean))];
}
function paintShareCount() {
  const addresses = shareAddresses();
  const bad = addresses.filter(a => !EMAIL_RE.test(a));
  const hint = $("share-count");
  hint.replaceChildren();
  if (!addresses.length) { hint.textContent = "Separate addresses with commas. Up to 10."; }
  else {
    addresses.forEach(a => hint.append(element("span", EMAIL_RE.test(a) ? "chip-mini" : "chip-mini bad", a)));
    if (addresses.length > 10) hint.append(" Too many: up to 10.");
  }
  $("share-send").disabled = !addresses.length || bad.length > 0 || addresses.length > 10;
  $("share-send").textContent = addresses.length && !bad.length ? `Send to ${people(addresses.length)}` : "Send";
}
$("share-emails").addEventListener("input", paintShareCount);
$("share-open").addEventListener("click", () => {
  const items = current.action_items || [], decisions = current.decisions || [];
  $("share-preview").replaceChildren(element("strong", "", current.title),
    element("span", "", `${formatDate(current.meeting_date)} · ${plural(decisions.length, "decision")} · ${plural(items.length, "action item")}`));
  showError("share-error", "");
  paintShareCount();
  $("share-dialog").showModal();
  $("share-emails").focus();
});
$("share-cancel").addEventListener("click", () => $("share-dialog").close());
$("share-form").addEventListener("submit", event => {
  event.preventDefault();
  busy($("share-send"), "Sending...", async () => {
    try {
      const { recipients } = await postJson(`/meetings/${encodeURIComponent(current.meeting_id)}/share`,
        { emails: shareAddresses(), note: $("share-note").value });
      $("share-dialog").close();
      $("share-emails").value = "";
      $("share-note").value = "";
      toast(`Minutes sent to ${people(recipients)}`, { success: true });
    } catch (error) { showError("share-error", error.message); }
  }).then(paintShareCount);
});

/* ---------- account: reminders, download, delete */
$("reminders-toggle").addEventListener("change", async () => {
  const on = $("reminders-toggle").checked;
  try {
    const { user } = await postJson("/account/preferences", { reminders: on });
    currentUser = user;
    toast(on ? "Reminders on: you'll get an email the day before a task is due" : "Reminders off", { success: true });
  } catch (error) {
    $("reminders-toggle").checked = !on;
    toast(error.message);
  }
});
function paintDeleteButton() {
  const emailOk = $("delete-confirm").value.trim().toLowerCase() === currentUser.email;
  const passwordOk = !currentUser.has_password || $("delete-password").value.length > 0;
  $("delete-submit").disabled = !(emailOk && passwordOk);
}
["delete-confirm", "delete-password"].forEach(id => $(id).addEventListener("input", paintDeleteButton));
$("delete-open").addEventListener("click", async () => {
  $("account-dialog").close();
  $("delete-form").reset();
  $("delete-email").textContent = currentUser.email;
  $("delete-password-field").hidden = !currentUser.has_password;
  $("delete-password").required = currentUser.has_password;
  showError("delete-error", "");
  paintDeleteButton();
  $("delete-count").textContent = "all your meetings";
  $("delete-dialog").showModal();
  $("delete-cancel").focus();
  try {
    const { meetings } = await api("/meetings");
    $("delete-count").textContent = `all ${plural(meetings.length, "meeting")}`;
  } catch { /* keep the generic wording */ }
});
$("delete-cancel").addEventListener("click", () => { $("delete-dialog").close(); $("account-dialog").showModal(); });
$("delete-form").addEventListener("submit", event => {
  event.preventDefault();
  busy($("delete-submit"), "Deleting...", async () => {
    try {
      await sendJson("/account", "DELETE", { confirm: $("delete-confirm").value, password: $("delete-password").value });
      currentUser = null;
      $("delete-dialog").close();
      history.replaceState(null, "", "/");
      toast("Your account and all your data were deleted.");
      setTimeout(() => location.reload(), 1500);
    } catch (error) { showError("delete-error", error.message); }
  }).then(() => { if (currentUser) paintDeleteButton(); });
});

/* ---------- live captions while recording (Azure Speech in the browser)
   The page asks our server for a 10-minute token (the Speech key never reaches the
   browser), loads the Speech SDK from /static, and feeds it the same microphone stream
   the recorder uses. It is only a preview: the saved transcript is still made on the
   server after you stop. If anything fails, recording carries on without captions. */
let liveEnabled = false, liveSession = null, sdkLoading = null;
const SDK_BASE = "/static/vendor/speech-sdk/";
const savedCaptions = (() => { try { return localStorage.getItem("live-captions"); } catch { return null; } })();
$("live-toggle").checked = savedCaptions !== "off";
$("live-toggle").addEventListener("change", () => {
  if (!$("live-toggle").checked) { stopCaptions(); hideCaptions(); }
  try { localStorage.setItem("live-captions", $("live-toggle").checked ? "on" : "off"); } catch { /* private mode */ }
});

function loadSpeechSdk() {
  if (window.SpeechSDK) return Promise.resolve(window.SpeechSDK);
  sdkLoading ||= new Promise((resolve, reject) => {
    const script = document.createElement("script");
    script.src = `${SDK_BASE}speech-sdk.min.js?v=1.53.0`;
    script.onload = () => (window.SpeechSDK ? resolve(window.SpeechSDK) : reject(new Error("Speech SDK missing")));
    script.onerror = () => { sdkLoading = null; reject(new Error("Speech SDK did not load")); };
    document.head.append(script);
  });
  return sdkLoading;
}

function setCaptionState(text, on) {
  $("live-state").textContent = text;
  $("live").classList.toggle("on", Boolean(on));
}
function hideCaptions() {
  $("live").hidden = true;
  $("live-final").textContent = "";
  $("live-partial").textContent = "";
}

async function startCaptions(stream) {
  stopCaptions();
  if (!liveEnabled || !$("live-toggle").checked) return;
  const session = { stopped: false, recognizer: null };
  liveSession = session;
  $("live-final").textContent = "";
  $("live-partial").textContent = "";
  $("live").hidden = false;
  setCaptionState("Connecting…", false);
  try {
    const [sdk, auth] = await Promise.all([loadSpeechSdk(), api("/speech/token")]);
    if (session.stopped) return;
    const config = sdk.SpeechConfig.fromAuthorizationToken(auth.token, auth.region);
    config.speechRecognitionLanguage = "en-US";
    // Our CSP (script-src 'self') refuses the SDK's data:/blob: helpers, so use plain
    // timers and our own copy of its audio worklet instead.
    config.setProperty(sdk.PropertyId.WebWorkerLoadType, "off");
    const audio = sdk.AudioConfig.fromStreamInput(stream);
    audio.setProperty("MICROPHONE-WorkletSourceUrl", `${SDK_BASE}speech-processor.js`);
    const recognizer = new sdk.SpeechRecognizer(config, audio);
    session.recognizer = recognizer;
    const box = $("live-text");
    // Late results from a stopped session may still land, but never in a newer recording.
    const mine = () => liveSession === session || liveSession === null;
    recognizer.recognizing = (_sender, event) => {
      if (session.stopped) return;
      $("live-partial").textContent = event.result.text;
      box.scrollTop = box.scrollHeight;
    };
    recognizer.recognized = (_sender, event) => {
      if (!mine()) return;
      if (event.result.reason === sdk.ResultReason.RecognizedSpeech && event.result.text) {
        $("live-final").append(event.result.text + " ");
      }
      $("live-partial").textContent = "";
      box.scrollTop = box.scrollHeight;
    };
    recognizer.canceled = (_sender, event) => {
      if (event.reason === sdk.CancellationReason.Error && !session.stopped) {
        setCaptionState("Live captions stopped. Your recording is still going.", false);
        reportError(`live captions: ${event.errorCode} ${event.errorDetails}`, "captions");
      }
    };
    recognizer.startContinuousRecognitionAsync(
      () => { if (!session.stopped) setCaptionState("Live captions", true); },
      error => { setCaptionState("Live captions are unavailable. Your recording is still going.", false); reportError(`live captions: ${error}`, "captions"); });
  } catch (error) {
    if (!session.stopped) setCaptionState(`Live captions are unavailable (${error.message}). Your recording is still going.`, false);
    reportError(`live captions setup: ${error.message}`, "captions");
  }
}

function stopCaptions() {
  const session = liveSession;
  liveSession = null;
  if (!session) return;
  session.stopped = true;
  const recognizer = session.recognizer;
  if ($("live-final").textContent || $("live-partial").textContent) setCaptionState("Live preview", false);
  else hideCaptions();
  if (recognizer) {
    const close = () => { try { recognizer.close(); } catch { /* already closed */ } };
    recognizer.stopContinuousRecognitionAsync(close, close);
  }
}
