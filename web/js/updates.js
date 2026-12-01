// Updates: footer badge, the update dialog and the "check for updates" click.
// Python (core/updater) does the work; this only shows its status, which comes
// back from api calls and later through UM.onUpdate(). Needs i18n.js.
(function (global) {
  "use strict";

  const $ = (s, r) => (r || document).querySelector(s);
  const t = (k, p) => UMi18n.t(k, p);
  const SKIP_KEY = "um_update_skip";          // "don't remind me" for a version
  const READY_KEY = "um_update_ready_shown";  // the "ready" dialog pops up once per version

  const state = {
    info: null,          // last status from Python
    api: null,
    openUrl: null,
    toast: null,
    pending: null,       // download the user asked for: "restart" (install now) | "save" (to Downloads)
    shownAvailable: null,
  };

  function store(key, value) {
    try {
      if (value == null) localStorage.removeItem(key);
      else localStorage.setItem(key, value);
    } catch (e) {}
  }
  function stored(key) {
    try { return localStorage.getItem(key); } catch (e) { return null; }
  }
  const skipped = (version) => stored(SKIP_KEY) === version;

  function formatSize(bytes) {
    const n = Number(bytes);
    if (!Number.isFinite(n) || n <= 0) return null;
    const units = ["B", "kB", "MB", "GB"];
    let i = 0, v = n;
    while (v >= 1024 && i < units.length - 1) { v /= 1024; i++; }
    return (i === 0 ? v : v.toFixed(v < 10 ? 1 : 0)) + " " + units[i];
  }

  function formatDate(iso) {
    if (!iso) return null;
    const d = new Date(iso);
    if (isNaN(d.getTime())) return null;
    const locale = UMi18n.getLang() === "en" ? "en-GB" : "pl-PL";
    try {
      return d.toLocaleDateString(locale, { day: "numeric", month: "long", year: "numeric" });
    } catch (e) { return d.toISOString().slice(0, 10); }
  }

  function toast(msg, info) { if (state.toast) state.toast(msg, info); }

  /** What the dialog offers: install | page | downloading | ready | null. */
  function view(info) {
    if (!info || !info.latest) return null;
    switch (info.phase) {
      case "available":
        if (info.can_install && !info.rejected) return "install";
        // Read-only folder (e.g. Program Files): offer the file in Downloads instead.
        return info.blocked === "readonly" ? "save" : "page";
      case "downloading": return "downloading";
      case "ready": return "ready";
      case "downloaded": return info.downloaded ? "downloaded" : null;
      default: return null;
    }
  }

  function pct(info) {
    return Math.round(Math.max(0, Math.min(1, Number(info.progress) || 0)) * 100);
  }

  // --- rendering ---

  function renderChip() {
    const chip = $("#update-chip");
    if (!chip) return;
    const info = state.info;
    const v = view(info);
    chip.hidden = !v;
    if (!v) return;
    const keys = { ready: "update.chipReady", downloading: "update.chipDownloading", downloaded: "update.chipDownloaded" };
    const key = keys[v] || "update.chip";
    $("#update-chip-text").textContent = t(key, { latest: info.latest, pct: pct(info) });
    chip.title = t("update.chipTitle");
  }

  function renderModal() {
    const info = state.info;
    const v = view(info);
    if (!v) { close(); return; }

    const name = "UsageMonitor";
    const titles = { ready: "update.titleReady", downloading: "update.titleDownloading", downloaded: "update.titleDownloaded" };
    $("#update-title").textContent = t(titles[v] || "update.title");
    let lede = "update.lede";
    if (v === "ready") lede = info.auto ? "update.ledeReadyAuto" : "update.ledeReady";
    if (v === "downloaded") lede = "update.ledeDownloaded";
    $("#update-lede").textContent = t(lede, { name: name, latest: info.latest, current: info.current });
    $("#update-from").textContent = info.current;
    $("#update-to").textContent = info.latest;

    const meta = [];
    const date = formatDate(info.released_at);
    if (date) meta.push(t("update.released", { date: date }));
    const size = formatSize(info.size);
    if (size) meta.push(size);
    if (v === "downloading") meta.push(t("update.progress", { pct: pct(info) }));
    const metaEl = $("#update-meta");
    metaEl.textContent = meta.join(" · ");
    metaEl.hidden = !meta.length;

    $("#update-progress").hidden = v !== "downloading";
    $("#update-progress-bar").style.width = pct(info) + "%";

    const note = $("#update-note");
    let noteText = "";
    if (v === "page") noteText = info.rejected ? t("update.rejectedNote") : t("update.blocked." + (info.blocked || "platform"));
    if (v === "save" || (v === "downloading" && info.blocked === "readonly")) noteText = t("update.blocked.readonly");
    if (v === "downloaded") noteText = t("update.downloadedNote");
    note.textContent = noteText;
    note.hidden = !noteText;

    const path = $("#update-path");
    // Break long paths after a backslash, never inside the file name.
    path.textContent = v === "downloaded" ? String(info.downloaded).replace(/\\/g, "\\​") : "";
    path.hidden = v !== "downloaded";

    $("#update-auto-row").hidden = !info.can_install;
    $("#update-auto").checked = !!info.auto;
    $("#update-skip-row").hidden = !(v === "install" || v === "page" || v === "save");
    $("#update-skip").checked = skipped(info.latest);

    let later = "update.btnLater";
    if (v === "ready" && info.auto) later = "update.btnNextStart";
    if (v === "downloaded") later = "update.btnClose";
    $("#update-later").textContent = t(later);
    const get = $("#update-get");
    const labels = {
      install: "update.btnInstall", page: "update.btnPage", save: "update.btnSave",
      downloading: "update.btnDownloading", ready: "update.btnRestart", downloaded: "update.btnShowFile",
    };
    $("#update-get-label").textContent = t(labels[v]);
    $("#update-get-ext").hidden = v !== "page";
    get.disabled = v === "downloading";
  }

  function open() {
    if (!view(state.info)) return;
    renderModal();
    $("#update-overlay").classList.add("is-open");
  }
  function close() { $("#update-overlay").classList.remove("is-open"); }
  function isOpen() { return $("#update-overlay").classList.contains("is-open"); }

  // --- actions ---

  function call(method, ...args) {
    if (!state.api || typeof state.api[method] !== "function") return Promise.resolve(null);
    return Promise.resolve(state.api[method](...args)).catch(() => null);
  }

  function restart() {
    call("restart_to_update").then((r) => {
      if (r && !r.ok) toast(t(r.error === "busy" ? "update.busy" : "update.notReady"));
    });
  }

  function primary() {
    const info = state.info;
    switch (view(info)) {
      case "install":
      case "save":
        // Show progress at once; the real states arrive through UM.onUpdate.
        state.pending = view(info) === "install" ? "restart" : "save";
        state.info = Object.assign({}, info, { phase: "downloading", progress: 0 });
        renderChip();
        renderModal();
        call(state.pending === "restart" ? "install_update" : "download_update");
        break;
      case "page":
        if (state.openUrl) state.openUrl(info.page);
        close();
        break;
      case "ready":
        restart();
        break;
      case "downloaded":
        call("reveal_path", info.downloaded);
        break;
    }
  }

  /** Footer version click. */
  function checkNow() {
    if (!state.api) return;
    toast(t("update.checking"), true);
    call("start_update_check", true).then(apply);
  }

  // --- wiring ---

  function wire() {
    $("#update-chip").addEventListener("click", open);
    $("#update-later").addEventListener("click", close);
    $("#update-overlay").addEventListener("click", (e) => {
      if (e.target.id === "update-overlay") close();
    });
    $("#update-get").addEventListener("click", primary);
    $("#update-skip").addEventListener("change", (e) => {
      if (state.info) store(SKIP_KEY, e.target.checked ? state.info.latest : null);
    });
    $("#update-auto").addEventListener("change", (e) => {
      call("set_update_auto", e.target.checked).then(apply);
    });
    document.addEventListener("keydown", (e) => {
      if (e.key === "Escape" && isOpen()) close();
    });
  }

  function errorText(code) {
    if (code === "rate_limited" || code === "unavailable" || code === "maintenance") return t("update.rateLimited");
    if (code === "verification" || code === "selftest") return t("update.verifyFailed");
    return t("update.checkFailed");
  }

  /** A status from Python (call result or UM.onUpdate push). */
  function apply(result) {
    if (!result || !result.ok) return;
    if (result.event) {
      if (result.event.type === "updated") toast(t("update.updated", { version: result.event.version }), true);
      else if (result.event.type === "rolled_back") toast(t("update.rolledBack", { version: result.event.version }));
    }
    if (result.phase === "checking") return;   // keep showing what we knew

    state.info = result;
    const v = view(result);

    // A download the user started has finished one way or the other.
    if (state.pending && v !== "downloading") {
      const pending = state.pending;
      state.pending = null;
      if (pending === "restart" && v === "ready") restart();
      else if (pending === "save" && v === "downloaded") { state.info = result; open(); }
      else if (result.phase === "error") toast(result.error === "verification" || result.error === "selftest"
        ? t("update.verifyFailed") : t("update.installFailed"));
    }

    if (result.manual) {
      if (result.phase === "up_to_date") toast(t("update.upToDate"), true);
      else if (result.phase === "error") toast(errorText(result.error));
      else if (v) open();
    }

    if (v === "ready" && stored(READY_KEY) !== result.latest) {
      store(READY_KEY, result.latest);
      open();
    } else if ((v === "install" || v === "page" || v === "save") && !skipped(result.latest) && state.shownAvailable !== result.latest) {
      state.shownAvailable = result.latest;
      open();
    }

    renderChip();
    if (isOpen()) renderModal();
  }

  /** At boot, before the backend is up. */
  function init(opts) {
    state.openUrl = (opts && opts.openUrl) || null;
    state.toast = (opts && opts.toast) || null;
    wire();
    renderChip();
  }

  /** Backend ready: start the schedule and show what is already known. */
  function connect(api) {
    state.api = api;
    const ver = $("#footer-version");
    if (ver) {
      ver.title = t("update.versionTitle");
      ver.addEventListener("click", checkNow);
    }
    call("start_update_check", false).then(apply);
  }

  /** Re-render the visible strings after a language switch. */
  function refresh() {
    const ver = $("#footer-version");
    if (ver) ver.title = t("update.versionTitle");
    renderChip();
    if (isOpen()) renderModal();
  }

  global.UMUpdates = { init, connect, apply, open, close, refresh, checkNow };
})(window);
