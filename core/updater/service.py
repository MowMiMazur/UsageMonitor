"""Update service: schedule, check, verify, download, stage and install.

Flow (maznet.pl API v2):

  1. A background thread checks once a day (random offset up to an hour) and
     whenever the user asks. 429/503 wait for Retry-After, network errors and
     5xx back off exponentially, other 4xx are not retried until the next day.
  2. `update_available`: the release is verified (signature from the trust store,
     product, newer version, release date) before anything is downloaded.
  3. With automatic updates on (default) and a program that can replace itself
     (official build, writable folder), the file is downloaded next to the
     program, checked against the signed size and SHA-256, started once with
     --self-test, and kept as `.<name>.new.exe` ("staged").
  4. The staged version is installed at the next start of the program, or right
     away when the user presses "restart now": swap, start the new version,
     wait for its "ready", roll back if it does not come (install.py).
  5. The new version confirms it is up, records the release (version, date,
     kid, signed text + signature) and removes the previous executable.

A copy in a folder it cannot write to (e.g. Program Files) still checks and
verifies; on request it saves the verified file to the user's Downloads folder
and the UI explains how to swap it in (or to run the program as administrator,
which makes the folder writable and automatic updates work again). Dev builds
and runs from source only point the user to the download page.
"""

import os
import sys
import json
import time
import random
import logging
import threading
from logging.handlers import RotatingFileHandler

from core.constants import (
    VERSION,
    IS_DEV,
    UPDATE_CONFIG,
    UPDATE_PAGE,
    UPDATE_TIMEOUT,
    UPDATE_DOWNLOAD_TIMEOUT,
    UPDATE_CHECK_INTERVAL,
    UPDATE_CHECK_JITTER,
    UPDATE_KEYS_INTERVAL,
    UPDATE_KEYS_MIN_INTERVAL,
    UPDATE_READY_TIMEOUT,
    UPDATE_SELFTEST_TIMEOUT,
)
from core.utils import app_data_dir, downloads_dir
from core.updater import install, net
from core.updater import manifest as mf
from core.updater.trust import TrustStore

log = logging.getLogger("usagemonitor.update")

STATE_FILE = "update-state.json"
TRUST_FILE = "update-trust.json"
LOG_FILE = "update.log"
MARKER_FILE = "update-verdict"
SELFTEST_FILE = "update-selftest.json"

BACKOFF_START = 60
BACKOFF_MAX = 6 * 3600

_DEFAULT_STATE = {
    "auto": True,            # download + install by itself
    "released_floor": "",    # newest `released` ever installed (anti-rollback)
    "installed": None,       # audit record of the last update installed here
    "rejected": [],          # versions that failed to start: never auto-installed again
    "next_check_at": 0.0,
    "blocked_until": 0.0,    # Retry-After: also holds back manual checks
    "failures": 0,
    "etag": None,
    "etag_url": None,
    "cached": None,          # last 200 body, reused on 304
    "staged": None,          # verified + self-tested update waiting to be installed
    "pending": None,         # install in progress (old process watching the new one)
    "event": None,           # message for the next start (rolled back)
    "downloaded": None,      # read-only folder: new version saved to Downloads {version, path}
}


def backoff_delay(failures, rand=random.uniform):
    """60 s doubling up to 6 h, +/-20 %."""
    base = min(BACKOFF_START * 2 ** max(failures - 1, 0), BACKOFF_MAX)
    return base * rand(0.8, 1.2)


def _same_path(a, b):
    return bool(a and b) and os.path.normcase(os.path.abspath(a)) == os.path.normcase(os.path.abspath(b))


class Updater:
    def __init__(self, data_dir=None, exe=None, frozen=None, dev=IS_DEV,
                 version=VERSION, config=UPDATE_CONFIG):
        self.data_dir = data_dir or app_data_dir()
        self.version = version
        self.config = config
        self.product = config["product"]
        self.dev = dev
        self.frozen = getattr(sys, "frozen", False) if frozen is None else frozen
        exe = exe or (sys.executable if self.frozen else None)
        self.layout = install.Layout(exe) if exe else None
        try:
            self.label = mf.platform_label()
        except RuntimeError:
            self.label = None

        self.page = UPDATE_PAGE
        self.marker = os.path.join(self.data_dir, MARKER_FILE)
        self.selftest_out = os.path.join(self.data_dir, SELFTEST_FILE)
        self.trust = TrustStore(self.product, config["keys"], os.path.join(self.data_dir, TRUST_FILE))
        self.state = self._read_state()

        self.restart_requested = False
        self._lock = threading.RLock()
        self._wake = threading.Event()
        self._thread = None
        self._notify = None
        self._manual = False
        self._install_requested = False
        self._download_requested = False
        self._frozen_state = False     # set while an install owns the state file
        self._block = None             # cached self_update_block()

        self._phase = "idle"
        self._candidate = None
        self._error = None
        self._progress = None
        self._answering_manual = False
        self._event = None

    # --- state file -----------------------------------------------------

    def _read_state(self):
        state = dict(_DEFAULT_STATE)
        try:
            with open(os.path.join(self.data_dir, STATE_FILE), "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict):
                state.update({k: v for k, v in data.items() if k in _DEFAULT_STATE})
        except (OSError, ValueError):
            pass
        if not isinstance(state["rejected"], list):
            state["rejected"] = []
        return state

    def _save(self, force=False):
        if self._frozen_state and not force:
            return
        path = os.path.join(self.data_dir, STATE_FILE)
        tmp = path + ".tmp"
        try:
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(self.state, f, ensure_ascii=False, indent=1)
            os.replace(tmp, path)
        except OSError as e:
            log.warning("state not saved: %s", e)

    # --- capability -----------------------------------------------------

    def self_update_block(self):
        """None when this copy can replace itself, otherwise why not."""
        if self._block is None:
            if not self.frozen or not self.layout:
                self._block = "source"
            elif self.dev:
                self._block = "dev"
            elif os.name != "nt" or not self.label:
                self._block = "platform"
            elif not install.dir_writable(self.layout.dir):
                self._block = "readonly"
            else:
                self._block = ""
        return self._block or None

    # --- start-up -------------------------------------------------------

    def setup_logging(self):
        if any(getattr(h, "_um_update", False) for h in log.handlers):
            return
        try:
            handler = RotatingFileHandler(os.path.join(self.data_dir, LOG_FILE),
                                          maxBytes=256 * 1024, backupCount=1, encoding="utf-8")
        except OSError:
            return
        handler._um_update = True
        handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
        log.addHandler(handler)
        log.setLevel(logging.INFO)
        log.propagate = False

    def startup(self):
        """Before the window: recover a half-done install, clear leftovers, pick up messages."""
        self.setup_logging()
        self._recover_pending()
        if not self.state["pending"]:
            self._cleanup()
        self._event = self.state.get("event")
        self.state["event"] = None
        if not self._downloaded_entry():
            self.state["downloaded"] = None   # installed by hand, or the file is gone
        self._save()

    def _recover_pending(self):
        p = self.state.get("pending")
        if not isinstance(p, dict):
            self.state["pending"] = None
            return
        if p.get("version") == self.version:
            return  # we are the new version; confirm_started() finishes the job
        if time.time() - float(p.get("started_at") or 0) < UPDATE_READY_TIMEOUT + 60:
            return  # a watchdog may still be running: leave its files alone
        # The watching process died half-way. Put the program back if it is missing.
        exe, old = p.get("exe"), p.get("old")
        if exe and old and not os.path.exists(exe) and os.path.exists(old):
            try:
                os.replace(old, exe)
                log.warning("recovered %s after an interrupted update", os.path.basename(exe))
            except OSError as e:
                log.error("could not recover after an interrupted update: %s", e)
        self.state["pending"] = None

    def _cleanup(self):
        install.remove_quietly(self.marker)
        install.remove_quietly(self.selftest_out)
        if not self.layout:
            return
        lay = self.layout
        install.remove_quietly(lay.old)
        install.remove_quietly(lay.failed)
        try:
            for name in os.listdir(lay.dir):
                if name.startswith(lay.part_prefix) and name.endswith(".part"):
                    install.remove_quietly(os.path.join(lay.dir, name))
        except OSError:
            pass
        staged = self.state.get("staged")
        if not (isinstance(staged, dict) and mf.is_newer(staged.get("version"), self.version)
                and os.path.exists(lay.staged)):
            self.state["staged"] = None
            install.remove_quietly(lay.staged)

    def apply_at_start(self):
        """Install a staged update before the window opens. True = the new version runs; exit."""
        if not (self.state.get("auto") and self.state.get("staged")
                and not self.state.get("pending") and self.self_update_block() is None):
            return False
        log.info("installing staged %s at start", self.state["staged"].get("version"))
        if self._install_staged():
            return True
        # Rolled back or refused: this process carries on, so the message is shown now.
        self._event = self.state.get("event") or self._event
        self.state["event"] = None
        self._save()
        return False

    def restart_into_update(self):
        """After the window closed on "restart now": install, or start the old program again."""
        if not self.restart_requested:
            return
        if self._install_staged():
            return
        if self.layout and os.path.exists(self.layout.exe):
            try:
                install.launch(self.layout.exe)
            except OSError as e:
                log.error("could not restart: %s", e)

    def _install_staged(self):
        staged = self.state.get("staged")
        lay = self.layout
        if not isinstance(staged, dict) or not lay or self.self_update_block():
            return False
        version = staged.get("version")
        try:
            if version in self.state["rejected"]:
                raise mf.ReleaseRejected("version was rejected before")
            mf.recheck_staged(staged, self.trust, self.product, self.version,
                              self.state["released_floor"], self.label)
            f = staged["file"]
            if not net.file_matches(lay.staged, f["size"], f["sha256"]):
                raise mf.ReleaseRejected("staged file changed on disk")
        except (mf.ReleaseRejected, KeyError, TypeError) as e:
            log.error("staged %s not installed: %s", version, e)
            self.state["staged"] = None
            install.remove_quietly(lay.staged)
            self._save()
            return False

        with self._lock:
            self._frozen_state = True
        self.state["pending"] = {
            "version": version,
            "from": self.version,
            "released": staged["released"],
            "kid": staged["kid"],
            "signed": staged["signed"],
            "signature": staged["signature"],
            "exe": lay.exe,
            "old": lay.old,
            "started_at": time.time(),
        }
        self._save(force=True)

        t0 = time.monotonic()
        try:
            ok = install.install_and_watch(lay, lay.staged, self.marker, UPDATE_READY_TIMEOUT)
        except OSError as e:
            log.error("install of %s failed before start, nothing changed: %s", version, e)
            self.state = self._read_state()
            self.state["pending"] = None
            self._save(force=True)
            self._frozen_state = False
            return False

        if ok:
            log.info("installed %s (from %s) in %.1fs", version, self.version, time.monotonic() - t0)
            return True  # the new process owns the state file now

        self.state = self._read_state()
        if version not in self.state["rejected"]:
            self.state["rejected"].append(version)
        self.state["staged"] = None
        self.state["pending"] = None
        self.state["event"] = {"type": "rolled_back", "version": version}
        self._save(force=True)
        self._frozen_state = False
        log.error("%s did not start; restored %s and will not install %s automatically again",
                  version, self.version, version)
        return False

    def confirm_started(self):
        """Called by the new version once its window has loaded."""
        self.state = self._read_state()
        p = self.state.get("pending")
        if not isinstance(p, dict) or p.get("version") != self.version:
            return
        if not self.layout or not _same_path(p.get("exe"), self.layout.exe):
            return
        if not install.claim(self.marker, install.READY) and install.read_verdict(self.marker) != install.READY:
            log.error("started too late: the previous version is rolling back")
            return
        self.state["installed"] = {
            "version": self.version,
            "released": p.get("released"),
            "kid": p.get("kid"),
            "signed": p.get("signed"),
            "signature": p.get("signature"),
            "installed_at": int(time.time()),
        }
        self.state["released_floor"] = max(self.state["released_floor"] or "", p.get("released") or "")
        self.state["pending"] = None
        self.state["staged"] = None
        self.state["rejected"] = [v for v in self.state["rejected"] if mf.is_newer(v, self.version)]
        self._save()
        log.info("running %s, update from %s confirmed", self.version, p.get("from"))
        with self._lock:
            self._event = {"type": "updated", "version": self.version, "from": p.get("from")}
        self._push()
        threading.Thread(target=self._late_cleanup, daemon=True).start()

    def _late_cleanup(self):
        # The old process exits right after seeing "ready"; its file is free a moment later.
        install.remove_quietly(self.layout.old, attempts=240, delay=0.5)
        install.remove_quietly(self.marker)

    # --- UI-facing ------------------------------------------------------

    def start(self, notify=None):
        """Start the background schedule (idempotent). Returns the current status."""
        with self._lock:
            if notify is not None:
                self._notify = notify
            if self._thread is None:
                self._thread = threading.Thread(target=self._run, name="updater", daemon=True)
                self._thread.start()
        return self.status()

    def check_now(self):
        with self._lock:
            self._manual = True
        self._wake.set()
        self.start()

    def request_install(self):
        with self._lock:
            self._install_requested = True
            self._manual = True
        self._wake.set()
        self.start()

    def request_download(self):
        """Read-only program folder: save the new version to the Downloads folder."""
        with self._lock:
            self._download_requested = True
            self._manual = True
        self._wake.set()
        self.start()

    def set_auto(self, on):
        with self._lock:
            self.state["auto"] = bool(on)
            self._save()
            fetch = bool(on) and self._phase == "available" and self.self_update_block() is None
        if fetch:
            self.request_install()
        return self.status()

    def request_restart(self, monitor_running):
        """"Restart now": refuse while measuring or without a usable staged update."""
        if monitor_running:
            return {"ok": False, "error": "busy"}
        if not self.state.get("staged") or self.self_update_block():
            return {"ok": False, "error": "not_ready"}
        self.restart_requested = True
        return {"ok": True}

    def status(self):
        with self._lock:
            staged = self.state.get("staged") if isinstance(self.state.get("staged"), dict) else None
            cand = self._candidate
            phase = self._phase
            saved = self._downloaded_entry()
            if phase in ("idle", "up_to_date", "error") and staged:
                phase = "ready"
            elif saved and (phase in ("idle", "up_to_date", "error")
                            or (phase == "available" and (cand or {}).get("version") == saved["version"])):
                phase = "downloaded"
            if phase == "downloaded" and saved and not cand:
                cand = {"version": saved["version"]}
            latest = (cand or {}).get("version") or (staged or {}).get("version")
            released = (cand or {}).get("released") or (staged or {}).get("released")
            size = ((cand or staged or {}).get("file") or {}).get("size")
            event, self._event = self._event, None
            manual, self._answering_manual = self._answering_manual, False
            return {
                "ok": True,
                "phase": phase,
                "current": self.version,
                "latest": latest,
                "released_at": released,
                "size": size,
                "progress": self._progress,
                "auto": bool(self.state.get("auto")),
                "can_install": self.self_update_block() is None,
                "blocked": self.self_update_block(),
                "rejected": bool(latest and latest in self.state["rejected"]),
                "page": self.page,
                "downloaded": saved["path"] if phase == "downloaded" and saved else None,
                "error": self._error,
                "manual": manual,
                "event": event,
            }

    def _push(self):
        notify = self._notify
        if notify:
            try:
                notify(self.status())
            except Exception:
                pass

    def _set(self, **fields):
        with self._lock:
            for key, value in fields.items():
                setattr(self, "_" + key, value)
        self._push()

    # --- worker ---------------------------------------------------------

    def _run(self):
        while not self._frozen_state:
            self._wake.clear()
            with self._lock:
                manual = self._manual
                due = float(self.state.get("next_check_at") or 0)
            now = time.time()
            if manual or now >= due:
                with self._lock:
                    self._manual = False
                self._cycle(manual)
                continue
            self._wake.wait(min(due - now, 3600))

    def _cycle(self, manual):
        if self._frozen_state:
            return  # an install owns the files and the state now
        now = time.time()
        if manual and now < float(self.state.get("blocked_until") or 0):
            # Retry-After holds for manual checks too.
            self._set(phase=self._phase if self._phase != "checking" else "idle",
                      error="rate_limited", answering_manual=True)
            return

        t0 = time.monotonic()
        with self._lock:
            install_wanted = self._install_requested
            download_wanted = self._download_requested
            self._install_requested = self._download_requested = False
        self._set(phase="checking", error=None, progress=None)
        found = None
        try:
            self._refresh_keys(force=False)
            candidate = self._query_and_verify()
            found = candidate and candidate["version"]
            self.state["failures"] = 0
            self.state["next_check_at"] = now + UPDATE_CHECK_INTERVAL + random.uniform(0, UPDATE_CHECK_JITTER)
            self._decide(candidate, install_wanted, download_wanted)
        except net.RetryLater as e:
            until = time.time() + e.seconds
            self.state["blocked_until"] = self.state["next_check_at"] = until
            err = "maintenance" if e.maintenance else ("rate_limited" if e.code == "rate_limited" else "unavailable")
            log.warning("check: %s, retry in %ss", err, e.seconds)
            self._set(phase="error", error=err, progress=None)
        except net.Transient as e:
            self.state["failures"] = int(self.state.get("failures") or 0) + 1
            delay = backoff_delay(self.state["failures"])
            self.state["next_check_at"] = time.time() + delay
            log.warning("check: network/server error (%s), retry in %.0fs", e, delay)
            self._set(phase="error", error="network", progress=None)
        except net.Fatal as e:
            self.state["next_check_at"] = time.time() + UPDATE_CHECK_INTERVAL
            log.error("check: HTTP %s %s, not retried before the next daily check", e.status, e.code)
            self._set(phase="error", error=e.code or "http", progress=None)
        except net.LinkExpired as e:
            self.state["next_check_at"] = time.time() + BACKOFF_START
            log.warning("download: %s twice in a row", e.code)
            self._set(phase="error", error="network", progress=None)
        except mf.ReleaseRejected as e:
            self.state["next_check_at"] = time.time() + UPDATE_CHECK_INTERVAL
            log.error("check: release rejected: %s", e)
            self._set(phase="error", error="verification", progress=None)
        except Exception as e:  # never let the worker die or spin
            self.state["next_check_at"] = time.time() + BACKOFF_MAX
            log.exception("check: unexpected error: %s", e)
            self._set(phase="error", error="internal", progress=None)
        finally:
            if float(self.state.get("next_check_at") or 0) <= time.time():
                self.state["next_check_at"] = time.time() + BACKOFF_START
            self._save()
            log.info("check done: installed=%s found=%s phase=%s error=%s in %.1fs",
                     self.version, found, self._phase, self._error, time.monotonic() - t0)
            with self._lock:
                self._answering_manual = manual
            self._push()

    def _decide(self, candidate, install_wanted, download_wanted=False):
        if candidate is None:
            self._set(phase="up_to_date", candidate=None, progress=None)
            return
        self._set(candidate=candidate)
        version = candidate["version"]
        if self.self_update_block() == "readonly":
            # Cannot replace itself: offer the verified file in Downloads (on request only).
            saved = self._downloaded_entry()
            if saved and saved.get("version") == version:
                self._set(phase="downloaded", progress=None)
            elif download_wanted:
                self._save_to_downloads(candidate)
            else:
                self._set(phase="available", progress=None)
        elif version in self.state["rejected"] or self.self_update_block():
            self._set(phase="available", progress=None)
        elif self._staged_matches(candidate):
            self._set(phase="ready", progress=None)
        elif self.state.get("auto") or install_wanted:
            self._stage(candidate)
        else:
            self._set(phase="available", progress=None)

    def _staged_matches(self, candidate):
        staged = self.state.get("staged")
        return (isinstance(staged, dict) and staged.get("version") == candidate["version"]
                and staged.get("file") == candidate["file"] and os.path.exists(self.layout.staged))

    # --- network steps --------------------------------------------------

    def _updates_url(self):
        return f"{self.config['api']}/products/{self.product}/updates?version={self.version}"

    def _query_and_verify(self, fresh=False):
        url = self._updates_url()
        etag = None if fresh or self.state.get("etag_url") != url else self.state.get("etag")
        try:
            body, new_etag = net.get_json(url, etag=etag, timeout=UPDATE_TIMEOUT)
            # Only answers without an offer are cached: an offer carries signed download
            # addresses (short-lived, and not something to keep on disk). A 304 with
            # nothing cached simply asks again without If-None-Match.
            keep = body.get("code") != "update_available"
            self.state.update({"etag": new_etag if keep else None, "etag_url": url,
                               "cached": body if keep else None})
        except net.NotModified:
            body = self.state.get("cached")
            if not isinstance(body, dict):
                return self._query_and_verify(fresh=True)

        code = body.get("code")
        data = body.get("data") if isinstance(body.get("data"), dict) else {}
        product = data.get("product") if isinstance(data.get("product"), dict) else {}
        page = product.get("page")
        if isinstance(page, str) and page.startswith("https://"):
            self.page = page
        release = data.get("release") if isinstance(data.get("release"), dict) else None
        log.info("updates: code=%s installed=%s offered=%s", code, self.version,
                 release.get("version") if release else None)
        if code != "update_available":
            return None  # up_to_date, no_release, latest_release, anything new: nothing to do

        if not self.label:
            raise mf.ReleaseRejected("unsupported platform")
        try:
            candidate = mf.verify_release(release, self.trust, self.product, self.version,
                                          self.state["released_floor"], self.label)
        except mf.UnknownKey:
            if not self._refresh_keys(force=True):
                raise
            candidate = mf.verify_release(release, self.trust, self.product, self.version,
                                          self.state["released_floor"], self.label)
        log.info("release %s verified (kid %s)", candidate["version"], candidate["kid"])
        return candidate

    def _refresh_keys(self, force):
        """Daily, or on an unknown kid (at most once an hour). True when keys were added/revoked."""
        now = time.time()
        if force:
            if now - self.trust.attempted_at < UPDATE_KEYS_MIN_INTERVAL:
                return False
        elif now - self.trust.fetched_at < UPDATE_KEYS_INTERVAL:
            return False
        self.trust.attempted_at = now
        changed = False
        try:
            body, _ = net.get_json(f"{self.config['api']}/products/{self.product}/keys",
                                   timeout=UPDATE_TIMEOUT)
            if body.get("code") != "keyset":
                raise ValueError(f"unexpected code {body.get('code')}")
            changed = self.trust.apply_keyset(body.get("data"))
            self.trust.fetched_at = now
            log.info("keys refreshed: %d trusted, changed=%s", len(self.trust.keys), changed)
        except (net.RetryLater, net.Transient, net.Fatal, net.NotModified, ValueError) as e:
            log.warning("keys not refreshed: %s", e)
        self.trust.save()
        return changed

    def _on_progress(self, done, total):
        fraction = round(done / total, 2) if total else None
        if fraction != self._progress:
            self._set(progress=fraction)

    def _fetch(self, candidate, directory, prefix):
        """Download the candidate's file into `directory`, checked against the signed size
        and SHA-256. Returns (temp path, candidate) or (None, None) when there is nothing
        to install any more or the file was rejected (status already set)."""
        self._set(phase="downloading", progress=0.0)
        for attempt in (1, 2):
            f = candidate["file"]
            try:
                part = net.download(candidate["url"], f["size"], f["sha256"], directory, prefix,
                                    timeout=UPDATE_DOWNLOAD_TIMEOUT, on_progress=self._on_progress)
                log.info("downloaded %s (%d bytes), SHA-256 ok", candidate["version"], f["size"])
                return part, candidate
            except net.LinkExpired as e:
                if attempt == 2:
                    raise
                log.info("download: %s, asking for a fresh address", e.code)
                candidate = self._query_and_verify(fresh=True)
                if candidate is None:
                    self._set(phase="up_to_date", candidate=None, progress=None)
                    return None, None
                self._set(candidate=candidate)
            except net.DownloadRejected as e:
                log.error("download of %s rejected: %s (file deleted)", candidate["version"], e)
                self._set(phase="error", error="verification", progress=None)
                return None, None
        return None, None

    def _downloaded_entry(self):
        """The copy saved to Downloads, while it is still newer than this program and on disk."""
        d = self.state.get("downloaded")
        if (isinstance(d, dict) and mf.is_newer(d.get("version"), self.version)
                and isinstance(d.get("path"), str) and os.path.isfile(d["path"])):
            return d
        return None

    def _save_to_downloads(self, candidate):
        """Read-only program folder: put the verified new version in the user's Downloads."""
        directory = downloads_dir()
        try:
            os.makedirs(directory, exist_ok=True)
        except OSError as e:
            log.error("downloads folder unavailable: %s", e)
            self._set(phase="error", error="save_failed", progress=None)
            return
        part, candidate = self._fetch(candidate, directory, ".UsageMonitor-")
        if not part:
            return
        f = candidate["file"]
        stem, ext = os.path.splitext(f["name"])
        target, n = os.path.join(directory, f["name"]), 1
        while os.path.exists(target) and not net.file_matches(target, f["size"], f["sha256"]):
            n += 1
            target = os.path.join(directory, f"{stem} ({n}){ext}")
        try:
            if os.path.exists(target):
                install.remove_quietly(part)   # the same file is already there
            else:
                os.replace(part, target)
        except OSError as e:
            install.remove_quietly(part)
            log.error("cannot save to downloads: %s", e)
            self._set(phase="error", error="save_failed", progress=None)
            return
        self.state["downloaded"] = {"version": candidate["version"], "path": target}
        self._save()
        log.info("%s saved to the downloads folder", candidate["version"])
        self._set(phase="downloaded", progress=None)

    def _stage(self, candidate):
        """Download, verify, self-test and keep the update next to the program."""
        lay = self.layout
        part, candidate = self._fetch(candidate, lay.dir, lay.part_prefix)
        if not part:
            return

        try:
            os.replace(part, lay.staged)
        except OSError as e:
            install.remove_quietly(part)
            log.error("cannot stage update: %s", e)
            self._set(phase="available", error="readonly", progress=None)
            return

        if not install.self_test(lay.staged, candidate["version"], self.selftest_out,
                                 UPDATE_SELFTEST_TIMEOUT):
            if not os.path.exists(lay.staged):
                # Another instance starting up cleared it: not the new version's fault.
                log.warning("staged file disappeared during the self-test; trying again later")
                self.state["next_check_at"] = time.time() + BACKOFF_START
                self._set(phase="error", error="network", progress=None)
                return
            install.remove_quietly(lay.staged)
            self.state["rejected"].append(candidate["version"])
            log.error("self-test of %s failed: not installed, will not retry it", candidate["version"])
            self._set(phase="available", error="selftest", progress=None)
            return

        self.state["staged"] = {
            "version": candidate["version"],
            "released": candidate["released"],
            "file": candidate["file"],
            "signed": candidate["signed"],
            "kid": candidate["kid"],
            "signature": candidate["signature"],
            "staged_at": int(time.time()),
        }
        self._save()
        log.info("%s staged and self-tested", candidate["version"])
        self._set(phase="ready", progress=None)
