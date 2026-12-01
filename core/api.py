import os
import json
import webbrowser
import subprocess

from core.group import ProcessGroup
from core.monitor import Monitor
from core.report import write_html_log
from core.utils import get_process_list, app_base_dir
from core.constants import get_full_version, VERSION, AUTHOR_NAME, AUTHOR_URL


class Api:
    """JS <-> Python bridge exposed to the webview as js_api."""

    def __init__(self, updater):
        self._window = None
        self._monitor = None
        self._lang = "pl"
        self._updater = updater  # private: pywebview exposes public attributes to JS

    def set_window(self, window):
        self._window = window

    def set_lang(self, lang):
        if lang in ("pl", "en"):
            self._lang = lang

    def get_app_info(self):
        return {
            "version": get_full_version(),
            "version_number": VERSION,
            "author_name": AUTHOR_NAME,
            "author_url": AUTHOR_URL,
        }

    # --- updates (core/updater) ---

    def start_update_check(self, force=False):
        """Start the daily schedule; `force` checks right away. Returns the current status;
        later changes arrive through UM.onUpdate."""
        status = self._updater.start(notify=self._push_update)
        if force:
            self._updater.check_now()
        return status

    def install_update(self):
        """Download, verify and stage the offered version (automatic updates switched off)."""
        self._updater.request_install()
        return self._updater.status()

    def download_update(self):
        """Program folder is read-only: save the new version to the Downloads folder."""
        self._updater.request_download()
        return self._updater.status()

    def set_update_auto(self, on):
        return self._updater.set_auto(bool(on))

    def restart_to_update(self):
        """Close the window; main.py installs the staged version and starts it."""
        result = self._updater.request_restart(monitor_running=self._monitor is not None)
        if result.get("ok") and self._window is not None:
            self._window.destroy()
        return result

    def _push_update(self, status):
        self._js(f"window.UM && UM.onUpdate({json.dumps(status, ensure_ascii=False)});")

    def get_process_list(self):
        return [{"pid": pid, "ppid": ppid, "name": name} for pid, ppid, name in get_process_list()]

    def resolve_target(self, target):
        """Preview a target without starting a session: how many processes it covers."""
        try:
            group = ProcessGroup.from_spec(target)
        except Exception:
            return {"ok": False, "error_key": "invalid_pid"}
        if group.mode == "single" and group.pid is None:
            return {"ok": False, "error_key": "invalid_pid"}

        described = group.describe()
        if not described["count"]:
            return {"ok": False, "error_key": "process_missing", "pid": group.pid}
        # A long list only feeds a preview chip; the session resolves membership itself.
        described["members"] = described["members"][:200]
        described["ok"] = True
        return described

    def start_monitoring(self, target):
        try:
            group = ProcessGroup.from_spec(target)
        except Exception:
            return {"ok": False, "error_key": "invalid_pid"}
        if group.mode == "single" and group.pid is None:
            return {"ok": False, "error_key": "invalid_pid"}

        described = group.describe()
        if not described["count"]:
            return {"ok": False, "error_key": "process_missing", "pid": group.pid}

        proc_name = described["label"] or "process"

        monitor = Monitor(group, proc_name=proc_name)
        monitor.on_sample = self._on_sample
        monitor.on_finished = self._on_finished
        monitor.on_error = self._on_error
        self._monitor = monitor
        monitor.start()

        return {
            "ok": True,
            "pid": group.pid,
            "proc_name": proc_name,
            "mode": group.mode,
            "is_group": group.is_group,
            "count": described["count"],
            "cpu_count": monitor.cpu_count,
        }

    def request_stop(self):
        if self._monitor:
            self._monitor.stop()

    def open_path(self, path):
        try:
            os.startfile(path)  # Windows
        except Exception:
            webbrowser.open("file://" + str(path))

    def reveal_path(self, path):
        try:
            subprocess.Popen(["explorer", "/select,", os.path.normpath(str(path))])
        except Exception:
            try:
                os.startfile(os.path.dirname(str(path)))
            except Exception:
                pass

    def open_url(self, url):
        webbrowser.open(url)

    # --- Monitor callbacks -> JS ---

    def _js(self, code):
        if self._window is not None:
            try:
                self._window.evaluate_js(code)
            except Exception:
                pass

    def _on_sample(self, sample):
        self._js(f"window.UM && UM.onSample({json.dumps(sample, ensure_ascii=False)});")

    def _on_finished(self, report):
        if report.get("has_data"):
            try:
                write_html_log(report, os.path.join(app_base_dir(), "logs"), self._lang)
            except Exception as e:
                report.setdefault("meta", {})["output_file"] = ""
                print(f"[UsageMonitor] Failed to write HTML report: {e}")
        self._monitor = None
        self._js(f"window.UM && UM.onFinished({json.dumps(report, ensure_ascii=False)});")

    def _on_error(self, message):
        self._monitor = None
        self._js(f"window.UM && UM.onError({json.dumps(message, ensure_ascii=False)});")
