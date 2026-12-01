"""Self-replacement of the running program (section 8, Windows .exe).

Windows will not overwrite a running .exe but will rename it, so the swap is:

    <name>.exe      -> <name>.old.exe        (the running process keeps working)
    .<name>.new.exe -> <name>.exe            (same directory = same volume, atomic)

The new program is then started and must report "ready" within READY_TIMEOUT.
The old process watches it; if the new one exits early or stays silent it is
killed, <name>.old.exe is renamed back and the caller marks that version as
rejected. Who wins between "ready" and "failed" is decided by creating one
marker file with O_EXCL, so the two processes can never both win.

Every function takes explicit paths so the tests can drive it with plain files.
"""

import os
import json
import time
import logging
import tempfile
import subprocess

log = logging.getLogger("usagemonitor.update")

READY = "ready"
FAILED = "failed"

_CREATE_NO_WINDOW = 0x08000000
_CREATE_NEW_PROCESS_GROUP = 0x00000200


class Layout:
    """Where the program, its previous version and the staged update live."""

    def __init__(self, exe):
        self.exe = os.path.abspath(exe)
        self.dir = os.path.dirname(self.exe)
        stem, ext = os.path.splitext(os.path.basename(self.exe))
        ext = ext or ".exe"
        self.stem = stem
        self.old = os.path.join(self.dir, f"{stem}.old{ext}")
        self.staged = os.path.join(self.dir, f".{stem}.new{ext}")
        self.failed = os.path.join(self.dir, f".{stem}.failed{ext}")
        self.part_prefix = f".{stem}."


def dir_writable(directory):
    try:
        fd, path = tempfile.mkstemp(prefix=".write-test-", dir=directory)
        os.close(fd)
        os.unlink(path)
        return True
    except OSError:
        return False


def remove_quietly(path, attempts=1, delay=0.5):
    for i in range(attempts):
        try:
            if os.path.exists(path):
                os.remove(path)
            return True
        except OSError:
            if i + 1 < attempts:
                time.sleep(delay)
    return False


def clean_env():
    """Environment for starting another PyInstaller one-file program from this one.

    Without this the child inherits the bootloader's variables and treats itself as
    a sub-process of *this* program, running from this program's unpacked files.
    """
    env = dict(os.environ)
    for key in list(env):
        if key.startswith("_PYI_") or key == "_MEIPASS2":
            env.pop(key, None)
    env["PYINSTALLER_RESET_ENVIRONMENT"] = "1"
    return env


def launch(exe, args=()):
    flags = _CREATE_NEW_PROCESS_GROUP if os.name == "nt" else 0
    return subprocess.Popen(
        [exe, *args],
        cwd=os.path.dirname(exe),
        env=clean_env(),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        creationflags=flags,
    )


def kill_tree(proc):
    """A one-file program is two processes (bootloader + app): kill both."""
    if proc.poll() is not None:
        return
    try:
        if os.name == "nt":
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                           creationflags=_CREATE_NO_WINDOW, timeout=15)
        else:
            proc.kill()
    except (OSError, subprocess.SubprocessError):
        pass
    try:
        proc.wait(timeout=10)
    except subprocess.TimeoutExpired:
        proc.kill()


def self_test(exe, expected_version, out_path, timeout=60):
    """Run `<exe> --self-test <out_path>`; it must report the manifest version as a release."""
    remove_quietly(out_path)
    try:
        proc = launch(exe, ["--self-test", out_path])
    except OSError as e:
        log.warning("self-test: cannot start: %s", e)
        return False
    try:
        try:
            code = proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            kill_tree(proc)
            log.warning("self-test: timed out after %ss", timeout)
            return False
        if code != 0:
            log.warning("self-test: exit code %s", code)
            return False
        try:
            with open(out_path, "r", encoding="utf-8") as f:
                report = json.load(f)
        except (OSError, ValueError):
            log.warning("self-test: no report")
            return False
        ok = (isinstance(report, dict) and report.get("version") == expected_version
              and report.get("channel") == "release")
        if not ok:
            log.warning("self-test: reported %r, expected %s release", report, expected_version)
        return ok
    finally:
        remove_quietly(out_path)


# --- ready / failed verdict ---------------------------------------------

def claim(marker, verdict):
    """Create the marker with `verdict`. False when the other side got there first."""
    try:
        fd = os.open(marker, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
    except FileExistsError:
        return False
    with os.fdopen(fd, "w", encoding="ascii") as f:
        f.write(verdict)
    return True


def read_verdict(marker):
    try:
        with open(marker, "r", encoding="ascii") as f:
            value = f.read().strip()
    except OSError:
        return None
    return value if value in (READY, FAILED) else None


def wait_for_verdict(proc, marker, timeout, poll=0.25, clock=time.monotonic, sleep=time.sleep):
    """True when the new program said "ready" before exiting or timing out."""
    deadline = clock() + timeout
    while True:
        verdict = read_verdict(marker)
        if verdict is not None:
            return verdict == READY
        if proc.poll() is not None or clock() >= deadline:
            if claim(marker, FAILED):
                return False
            return read_verdict(marker) == READY
        sleep(poll)


# --- swap / restore -----------------------------------------------------

def swap(layout, staged_path):
    """Running exe -> .old, staged -> exe. On failure the original is put back and OSError raised."""
    if os.path.exists(layout.old):
        os.remove(layout.old)
    os.replace(layout.exe, layout.old)
    try:
        os.replace(staged_path, layout.exe)
    except OSError:
        os.replace(layout.old, layout.exe)
        raise


def restore(layout, attempts=40, delay=0.25):
    """Put <name>.old back in place of a new version that did not come up."""
    for i in range(attempts):
        try:
            if os.path.exists(layout.exe):
                if os.path.exists(layout.failed):
                    os.remove(layout.failed)
                os.replace(layout.exe, layout.failed)
            os.replace(layout.old, layout.exe)
            break
        except OSError:
            if i + 1 == attempts:
                raise
            time.sleep(delay)  # the killed process may still hold its file for a moment
    remove_quietly(layout.failed, attempts=8)


def install_and_watch(layout, staged_path, marker, ready_timeout,
                      launch_fn=launch, wait_fn=wait_for_verdict):
    """Swap, start the new version and watch it. True = it is up; False = rolled back.

    OSError from the swap itself propagates (nothing was changed in that case).
    """
    remove_quietly(marker)
    swap(layout, staged_path)
    try:
        proc = launch_fn(layout.exe)
    except OSError as e:
        log.error("install: new version did not start: %s", e)
        restore(layout)
        return False
    if wait_fn(proc, marker, ready_timeout):
        return True
    log.error("install: new version exited or stayed silent for %ss, rolling back", ready_timeout)
    kill_tree(proc)
    restore(layout)
    return False
