"""Tests for the self-updater (maznet.pl API v2, section 11).

Run: python -m unittest discover -s tests -v
"""

import io
import os
import sys
import time
import logging
import base64
import hashlib
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from nacl.signing import SigningKey  # noqa: E402

from core.updater import install, net  # noqa: E402
from core.updater import manifest as mf  # noqa: E402
from core.updater import service  # noqa: E402
from core.updater.trust import TrustStore, key_id, endorsement_text, revocation_text  # noqa: E402

# --- contract test vector (section 11; test keys, not for production) ----

V_PRODUCT = "3f9a6c1e8b2d4a70"
V_PUBLIC = "k4.public.OuyITTYI1WpSa446IgpOW9j31eQHIrrazyFmQB2S0Dc"
V_KID = "k4.pid.95yM0sWOXxyexRrMVPO61eENJ-ceodN61NkNQQmjRF_H"
V_SIGNED = (
    "maznet-release:v2\n"
    "product 3f9a6c1e8b2d4a70\n"
    "version 1.4.0\n"
    "released 2026-11-30T18:00:00+00:00\n"
    "file 767e765ada7934af73300bd5ba396085614b43e9f8370c4923e2ce441f85faa9 1048576 linux-x86_64 example-app-1.4.0-linux-x86_64.tar.gz\n"
    "file c651cc280143f58bf42b01285af54a04eb68301bc21b8c607df098c8fb7da735 2097152 windows-x86_64 example-app-1.4.0-windows-x86_64.zip"
)
V_SIGNATURE = "Scr0usp3ymInFdapXCY7kk5puT_WulAPp6U6S1DiXONIFDYhjYp8QA854xrEzEXpOOdhMvKJOWbTLe66MZQfBQ"
V_NEW_PUBLIC = "k4.public.YWnWQxXRBdGwSqYJaUyh5mgWUhcqKNj70V17E4z7FI4"
V_NEW_NOT_BEFORE = "2027-01-01T00:00:00+00:00"
V_ENDORSEMENT = "77DCDpsPD1CTbDs6GrK7ic8SyHOzeBlMvdtqkJqe7l_P-vf2lsu3af6CqzOIgprA0PTqPO7QhmuqfUfBpD-jBA"

VECTOR_KEY = {"kid": V_KID, "use": "release", "public": V_PUBLIC}

# Expected warnings (rejections, rollbacks) stay out of the test output.
_log = logging.getLogger("usagemonitor.update")
_log.addHandler(logging.NullHandler())
_log.propagate = False


def b64url(raw):
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


class Key:
    """A throw-away signing key with its PASERK public form and kid."""

    def __init__(self, use="release"):
        self.sk = SigningKey.generate()
        self.public = "k4.public." + b64url(bytes(self.sk.verify_key))
        self.kid = key_id(self.public)
        self.use = use

    def pinned(self):
        return {"kid": self.kid, "use": self.use, "public": self.public}

    def sign(self, text):
        data = text.encode("utf-8") if isinstance(text, str) else text
        return b64url(self.sk.sign(data).signature)


def manifest_text(product=V_PRODUCT, version="1.4.0", released="2026-11-30T18:00:00+00:00", files=None):
    if files is None:
        files = [("ab" * 32, 10, "windows-x86_64", "app-1.4.0-windows-x86_64.exe")]
    lines = ["maznet-release:v2", f"product {product}", f"version {version}", f"released {released}"]
    lines += [f"file {sha} {size} {plat} {name}" for sha, size, plat, name in files]
    return "\n".join(lines)


def release_for(key, signed, names=None):
    names = names or [line.split(" ")[-1] for line in signed.split("\n")[4:] if line]
    return {
        "version": "x", "signed": signed,
        "signature": {"kid": key.kid, "value": key.sign(signed)},
        "files": [{"name": n, "url": f"https://example.invalid/d/{n}?sig=x"} for n in names],
    }


def flip(text, index):
    c = text[index]
    return text[:index] + ("A" if c != "A" else "B") + text[index + 1:]


# --- 1. signature vector ---------------------------------------------------

class SignatureVectorTest(unittest.TestCase):
    def setUp(self):
        self.trust = TrustStore(V_PRODUCT, [VECTOR_KEY])

    def test_kid_is_derived_from_the_key(self):
        self.assertEqual(key_id(V_PUBLIC), V_KID)

    def test_vector_signature_verifies(self):
        self.assertTrue(self.trust.verify("release", V_KID, V_SIGNED.encode(), V_SIGNATURE))

    def test_one_changed_byte_in_text_is_rejected(self):
        for i in (0, 25, len(V_SIGNED) // 2, len(V_SIGNED) - 1):
            data = bytearray(V_SIGNED.encode())
            data[i] ^= 0x01
            self.assertFalse(self.trust.verify("release", V_KID, bytes(data), V_SIGNATURE))

    def test_one_changed_byte_in_signature_is_rejected(self):
        for i in (0, 40, 84):
            self.assertFalse(self.trust.verify("release", V_KID, V_SIGNED.encode(), flip(V_SIGNATURE, i)))

    def test_vector_release_selects_the_platform_file(self):
        release = release_for(Key(), V_SIGNED)
        release["signature"] = {"kid": V_KID, "value": V_SIGNATURE}
        cand = mf.verify_release(release, self.trust, V_PRODUCT, "1.3.0", "", "windows-x86_64")
        self.assertEqual(cand["version"], "1.4.0")
        self.assertEqual(cand["file"]["name"], "example-app-1.4.0-windows-x86_64.zip")
        self.assertEqual(cand["file"]["size"], 2097152)
        self.assertTrue(cand["url"].startswith("https://"))

    def test_pinned_key_with_wrong_kid_is_refused(self):
        with self.assertRaises(ValueError):
            TrustStore(V_PRODUCT, [{"kid": "k4.pid.wrong", "use": "release", "public": V_PUBLIC}])


# --- 2. unknown kid, token kid -------------------------------------------

class KeySelectionTest(unittest.TestCase):
    def test_unknown_kid_is_rejected(self):
        trust = TrustStore(V_PRODUCT, [VECTOR_KEY])
        stranger = Key()
        with self.assertRaises(mf.UnknownKey):
            mf.verify_release(release_for(stranger, manifest_text()), trust, V_PRODUCT, "1.3.0", "", "windows-x86_64")

    def test_token_key_cannot_sign_a_release(self):
        token = Key(use="token")
        trust = TrustStore(V_PRODUCT, [VECTOR_KEY, token.pinned()])
        with self.assertRaises(mf.ReleaseRejected) as ctx:
            mf.verify_release(release_for(token, manifest_text()), trust, V_PRODUCT, "1.3.0", "", "windows-x86_64")
        self.assertNotIsInstance(ctx.exception, mf.UnknownKey)
        self.assertFalse(trust.verify("release", token.kid, b"x", token.sign(b"x")))


# --- 3. manifest content ---------------------------------------------------

class ManifestTest(unittest.TestCase):
    def setUp(self):
        self.key = Key()
        self.trust = TrustStore(V_PRODUCT, [self.key.pinned()])

    def verify(self, signed, installed="1.3.0", floor="", label="windows-x86_64"):
        return mf.verify_release(release_for(self.key, signed), self.trust, V_PRODUCT, installed, floor, label)

    def test_valid_manifest_passes(self):
        self.assertEqual(self.verify(manifest_text())["version"], "1.4.0")

    def test_other_product_is_rejected(self):
        with self.assertRaises(mf.ReleaseRejected):
            self.verify(manifest_text(product="0000000000000000"))

    def test_same_or_lower_version_is_rejected(self):
        for installed in ("1.4.0", "1.4.1", "2.0.0"):
            with self.assertRaises(mf.ReleaseRejected):
                self.verify(manifest_text(), installed=installed)

    def test_earlier_release_date_is_rejected(self):
        with self.assertRaises(mf.ReleaseRejected):
            self.verify(manifest_text(), floor="2026-12-01T00:00:00+00:00")
        self.assertEqual(self.verify(manifest_text(), floor="2026-11-30T18:00:00+00:00")["version"], "1.4.0")

    def test_tampered_manifest_is_rejected(self):
        release = release_for(self.key, manifest_text())
        release["signed"] = release["signed"].replace("1.4.0", "9.9.9")
        with self.assertRaises(mf.ReleaseRejected):
            mf.verify_release(release, self.trust, V_PRODUCT, "1.3.0", "", "windows-x86_64")

    def test_no_file_for_platform_is_rejected(self):
        signed = manifest_text(files=[("ab" * 32, 10, "linux-x86_64", "app.tar.gz")])
        with self.assertRaises(mf.ReleaseRejected):
            self.verify(signed)

    def test_two_files_for_platform_are_rejected(self):
        signed = manifest_text(files=[("ab" * 32, 10, "windows-x86_64", "a.exe"),
                                      ("cd" * 32, 10, "windows-x86_64", "b.exe")])
        with self.assertRaises(mf.ReleaseRejected):
            self.verify(signed)

    def test_generic_file_is_the_fallback(self):
        signed = manifest_text(files=[("ab" * 32, 10, "linux-x86_64", "a.tar.gz"),
                                      ("cd" * 32, 10, "-", "b.zip")])
        self.assertEqual(self.verify(signed)["file"]["name"], "b.zip")

    def test_size_and_hash_come_from_the_signed_text(self):
        release = release_for(self.key, manifest_text())
        release["files"][0].update({"size": 999999, "sha256": "00" * 32})
        cand = mf.verify_release(release, self.trust, V_PRODUCT, "1.3.0", "", "windows-x86_64")
        self.assertEqual((cand["file"]["size"], cand["file"]["sha256"]), (10, "ab" * 32))

    def test_bad_lines_are_rejected(self):
        for signed in (
            manifest_text().replace("maznet-release:v2", "maznet-release:v1"),
            manifest_text(version="v1.4.0"),
            manifest_text(released="2026-11-30 18:00"),
            manifest_text(files=[("ab" * 32, 10, "windows-x86_64", "bad name.exe")]),
            manifest_text(files=[("AB" * 32, 10, "windows-x86_64", "a.exe")]),
            manifest_text() + "\n",
        ):
            with self.assertRaises(mf.ReleaseRejected, msg=signed):
                self.verify(signed)

    def test_platform_label(self):
        self.assertEqual(mf.platform_label("win32", "AMD64"), "windows-x86_64")
        self.assertEqual(mf.platform_label("linux", "aarch64"), "linux-aarch64")
        self.assertEqual(mf.platform_label("darwin", "arm64"), "macos-arm64")
        with self.assertRaises(RuntimeError):
            mf.platform_label("win32", "x86")


# --- 4. download limits -----------------------------------------------------

class _FakeResponse(io.BytesIO):
    status = 200
    headers = {}


class DownloadTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.payload = os.urandom(200_000)
        self.sha = hashlib.sha256(self.payload).hexdigest()

    def tearDown(self):
        for name in os.listdir(self.dir):
            os.remove(os.path.join(self.dir, name))
        os.rmdir(self.dir)

    def fetch(self, body, size, sha):
        with mock.patch.object(net, "_open", return_value=_FakeResponse(body)):
            return net.download("https://example.invalid/f", size, sha, self.dir, ".t.")

    def test_matching_file_is_kept(self):
        path = self.fetch(self.payload, len(self.payload), self.sha)
        with open(path, "rb") as f:
            self.assertEqual(f.read(), self.payload)

    def test_longer_file_aborts_and_is_deleted(self):
        with mock.patch.object(net, "_open", return_value=_FakeResponse(self.payload + b"x" * 100_000)), \
                mock.patch.object(net, "CHUNK", 1024):
            with self.assertRaises(net.DownloadRejected):
                net.download("https://example.invalid/f", len(self.payload), self.sha, self.dir, ".t.")
        self.assertEqual(os.listdir(self.dir), [])

    def test_wrong_hash_deletes_the_file(self):
        with self.assertRaises(net.DownloadRejected):
            self.fetch(self.payload, len(self.payload), "00" * 32)
        self.assertEqual(os.listdir(self.dir), [])

    def test_shorter_file_is_rejected(self):
        with self.assertRaises(net.DownloadRejected):
            self.fetch(self.payload[:-1], len(self.payload), self.sha)
        self.assertEqual(os.listdir(self.dir), [])

    def test_plain_http_is_refused(self):
        with self.assertRaises(net.Fatal):
            net.get_json("http://maznet.pl/api/v2/x")


# --- 5. retry / back-off ----------------------------------------------------

class RetryTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.key = Key()
        config = {"api": "https://example.invalid/api/v2", "product": V_PRODUCT, "keys": [self.key.pinned()]}
        self.up = service.Updater(data_dir=self.dir, frozen=False, version="1.3.0", config=config)
        self.up.trust.fetched_at = time.time()  # no /keys request in these tests

    def tearDown(self):
        for name in os.listdir(self.dir):
            os.remove(os.path.join(self.dir, name))
        os.rmdir(self.dir)

    def test_classify_errors(self):
        e = net.classify_error(503, None, {"Retry-After": "120"})
        self.assertIsInstance(e, net.RetryLater)
        self.assertEqual(e.seconds, 120)
        self.assertEqual(net.classify_error(503, None, {}).seconds, 600)
        self.assertEqual(net.classify_error(429, {"code": "rate_limited"}, {"Retry-After": "30"}).seconds, 30)
        self.assertTrue(net.classify_error(503, {"code": "unavailable", "data": {"maintenance": True}}, {}).maintenance)
        self.assertIsInstance(net.classify_error(500, {"code": "internal_error"}, {}), net.Transient)
        self.assertIsInstance(net.classify_error(403, {"code": "link_invalid"}, {}), net.LinkExpired)
        self.assertIsInstance(net.classify_error(404, {"code": "file_gone"}, {}), net.LinkExpired)
        for status in (400, 403, 404, 409, 413, 415, 422):
            self.assertIsInstance(net.classify_error(status, {"code": "x"}, {}), net.Fatal)

    def test_retry_after_is_respected_even_for_manual_checks(self):
        with mock.patch.object(net, "get_json", side_effect=net.RetryLater(120, "unavailable")) as get:
            t0 = time.time()
            self.up._cycle(manual=False)
            self.assertEqual(get.call_count, 1)
            self.assertGreaterEqual(self.up.state["next_check_at"], t0 + 120)
            self.assertGreaterEqual(self.up.state["blocked_until"], t0 + 120)
            self.up._cycle(manual=True)
            self.assertEqual(get.call_count, 1)  # no request while Retry-After holds

    def test_network_errors_back_off_exponentially(self):
        with mock.patch.object(net, "get_json", side_effect=net.Transient("down")):
            delays = []
            for _ in range(10):
                t0 = time.time()
                self.up._cycle(manual=False)
                delays.append(self.up.state["next_check_at"] - t0)
        self.assertTrue(48 <= delays[0] <= 73, delays[0])
        self.assertTrue(96 <= delays[1] <= 145, delays[1])
        self.assertTrue(all(d <= 6 * 3600 * 1.2 + 1 for d in delays))
        self.assertGreater(delays[-1], 6 * 3600 * 0.8 - 1)

    def test_backoff_formula(self):
        self.assertEqual(service.backoff_delay(1, rand=lambda a, b: 1.0), 60)
        self.assertEqual(service.backoff_delay(4, rand=lambda a, b: 1.0), 480)
        self.assertEqual(service.backoff_delay(50, rand=lambda a, b: 1.0), 6 * 3600)

    def test_fatal_errors_wait_for_the_next_daily_check(self):
        with mock.patch.object(net, "get_json", side_effect=net.Fatal(404, "not_found")):
            t0 = time.time()
            self.up._cycle(manual=False)
        self.assertGreaterEqual(self.up.state["next_check_at"], t0 + 24 * 3600)
        self.assertEqual(self.up.status()["error"], "not_found")

    def test_success_schedules_next_day_with_jitter(self):
        body = {"ok": True, "code": "up_to_date", "data": {}}
        with mock.patch.object(net, "get_json", return_value=(body, None)):
            t0 = time.time()
            self.up._cycle(manual=True)
        delay = self.up.state["next_check_at"] - t0
        self.assertTrue(24 * 3600 <= delay <= 25 * 3600 + 1, delay)
        self.assertEqual(self.up.status()["phase"], "up_to_date")

    def test_unknown_kid_refreshes_keys_once(self):
        stranger = Key()
        body = {"ok": True, "code": "update_available",
                "data": {"release": release_for(stranger, manifest_text())}}
        keyset = {"ok": True, "code": "keyset", "data": {"product": V_PRODUCT, "keys": [], "revocations": []}}

        def fake_get(url, etag=None, timeout=None):
            return (keyset if url.endswith("/keys") else body), None

        with mock.patch.object(net, "get_json", side_effect=fake_get) as get:
            self.up._cycle(manual=False)
            self.up._cycle(manual=True)
        urls = [c.args[0] for c in get.call_args_list]
        self.assertEqual(sum(u.endswith("/keys") for u in urls), 1)  # at most once an hour
        self.assertEqual(self.up.status()["error"], "verification")


# --- 6. install, start failure, rollback -------------------------------------

class _Proc:
    def __init__(self, code=None):
        self.code = code
        self.pid = 0

    def poll(self):
        return self.code

    def wait(self, timeout=None):
        return self.code


class InstallTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.lay = install.Layout(os.path.join(self.dir, "UsageMonitor.exe"))
        self.marker = os.path.join(self.dir, "verdict")
        self.write(self.lay.exe, b"old version")
        self.write(self.lay.staged, b"new version")

    def tearDown(self):
        for name in os.listdir(self.dir):
            os.remove(os.path.join(self.dir, name))
        os.rmdir(self.dir)

    @staticmethod
    def write(path, data):
        with open(path, "wb") as f:
            f.write(data)

    @staticmethod
    def read(path):
        with open(path, "rb") as f:
            return f.read()

    def fast_wait(self, proc, marker, timeout):
        return install.wait_for_verdict(proc, marker, 0.3, poll=0.01)

    def test_new_version_that_dies_is_rolled_back(self):
        ok = install.install_and_watch(self.lay, self.lay.staged, self.marker, 60,
                                       launch_fn=lambda exe: _Proc(code=1), wait_fn=self.fast_wait)
        self.assertFalse(ok)
        self.assertEqual(self.read(self.lay.exe), b"old version")
        self.assertFalse(os.path.exists(self.lay.old))
        self.assertFalse(os.path.exists(self.lay.failed))
        self.assertEqual(install.read_verdict(self.marker), install.FAILED)

    def test_new_version_that_stays_silent_is_rolled_back(self):
        with mock.patch.object(install, "kill_tree") as kill:
            ok = install.install_and_watch(self.lay, self.lay.staged, self.marker, 60,
                                           launch_fn=lambda exe: _Proc(), wait_fn=self.fast_wait)
        self.assertFalse(ok)
        kill.assert_called_once()
        self.assertEqual(self.read(self.lay.exe), b"old version")

    def test_new_version_that_reports_ready_stays(self):
        def launch(exe):
            self.assertEqual(self.read(exe), b"new version")
            self.assertTrue(install.claim(self.marker, install.READY))
            return _Proc()

        ok = install.install_and_watch(self.lay, self.lay.staged, self.marker, 60,
                                       launch_fn=launch, wait_fn=self.fast_wait)
        self.assertTrue(ok)
        self.assertEqual(self.read(self.lay.exe), b"new version")
        self.assertEqual(self.read(self.lay.old), b"old version")

    def test_ready_after_timeout_loses_the_race(self):
        self.assertFalse(install.wait_for_verdict(_Proc(), self.marker, 0.05, poll=0.01))
        self.assertFalse(install.claim(self.marker, install.READY))

    def test_failed_swap_leaves_the_program_in_place(self):
        os.remove(self.lay.staged)
        with self.assertRaises(OSError):
            install.install_and_watch(self.lay, self.lay.staged, self.marker, 60,
                                      launch_fn=lambda exe: _Proc(), wait_fn=self.fast_wait)
        self.assertEqual(self.read(self.lay.exe), b"old version")
        self.assertFalse(os.path.exists(self.lay.old))


class ServiceInstallTest(unittest.TestCase):
    """The updater around install_and_watch: re-verification, rejection, confirmation."""

    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.data = os.path.join(self.dir, "data")
        os.mkdir(self.data)
        self.key = Key()
        self.config = {"api": "https://example.invalid/api/v2", "product": V_PRODUCT, "keys": [self.key.pinned()]}
        self.exe = os.path.join(self.dir, "UsageMonitor.exe")
        with open(self.exe, "wb") as f:
            f.write(b"old version")
        self.payload = b"new version"
        sha = hashlib.sha256(self.payload).hexdigest()
        signed = manifest_text(files=[(sha, len(self.payload), "windows-x86_64", "UsageMonitor-1.4.0-windows-x86_64.exe")])
        self.staged = {
            "version": "1.4.0", "released": "2026-11-30T18:00:00+00:00",
            "file": {"sha256": sha, "size": len(self.payload), "platform": "windows-x86_64",
                     "name": "UsageMonitor-1.4.0-windows-x86_64.exe"},
            "signed": signed, "kid": self.key.kid, "signature": self.key.sign(signed),
        }

    def tearDown(self):
        for root, dirs, files in os.walk(self.dir, topdown=False):
            for name in files:
                os.remove(os.path.join(root, name))
            for name in dirs:
                os.rmdir(os.path.join(root, name))
        os.rmdir(self.dir)

    def updater(self, version="1.3.0"):
        up = service.Updater(data_dir=self.data, exe=self.exe, frozen=True, dev=False,
                             version=version, config=self.config)
        up.setup_logging = lambda: None  # no log file holding the temp dir open
        up.label = "windows-x86_64"
        up._block = ""  # can replace itself
        return up

    def stage(self, up):
        with open(up.layout.staged, "wb") as f:
            f.write(self.payload)
        up.state["staged"] = dict(self.staged)
        up.state["auto"] = True
        up._save()

    def test_start_failure_rolls_back_and_rejects_the_version(self):
        up = self.updater()
        self.stage(up)

        def fail(lay, staged_path, marker, timeout):
            install.swap(lay, staged_path)
            install.restore(lay)
            return False

        with mock.patch.object(install, "install_and_watch", side_effect=fail):
            self.assertFalse(up.apply_at_start())
        with open(self.exe, "rb") as f:
            self.assertEqual(f.read(), b"old version")
        self.assertIn("1.4.0", up.state["rejected"])
        self.assertIsNone(up.state["staged"])
        self.assertIsNone(up.state["pending"])
        self.assertEqual(up.status()["event"], {"type": "rolled_back", "version": "1.4.0"})

        # Offered again later: not installed automatically.
        self.stage(up)
        with mock.patch.object(install, "install_and_watch") as again:
            self.assertFalse(up.apply_at_start())
        again.assert_not_called()

    def test_tampered_staged_file_is_not_installed(self):
        up = self.updater()
        self.stage(up)
        with open(up.layout.staged, "wb") as f:
            f.write(b"evil version")
        with mock.patch.object(install, "install_and_watch") as inst:
            self.assertFalse(up.apply_at_start())
        inst.assert_not_called()
        self.assertFalse(os.path.exists(up.layout.staged))

    def test_successful_install_is_confirmed_by_the_new_version(self):
        old = self.updater()
        self.stage(old)

        def succeed(lay, staged_path, marker, timeout):
            install.swap(lay, staged_path)
            new = self.updater(version="1.4.0")
            new.startup()
            self.assertFalse(new.apply_at_start())  # pending: the new one must not install again
            with mock.patch.object(threading_module(), "Thread"):
                new.confirm_started()
            return install.read_verdict(marker) == install.READY

        with mock.patch.object(install, "install_and_watch", side_effect=succeed):
            self.assertTrue(old.apply_at_start())

        state = self.updater(version="1.4.0").state
        self.assertEqual(state["installed"]["version"], "1.4.0")
        self.assertEqual(state["installed"]["signed"], self.staged["signed"])
        self.assertEqual(state["released_floor"], "2026-11-30T18:00:00+00:00")
        self.assertIsNone(state["pending"])
        self.assertIsNone(state["staged"])

    def test_late_ready_after_rollback_is_not_recorded(self):
        up = self.updater(version="1.4.0")
        up.state["pending"] = {"version": "1.4.0", "from": "1.3.0", "released": "2026-11-30T18:00:00+00:00",
                               "exe": self.exe, "old": up.layout.old, "started_at": time.time()}
        up._save()
        install.claim(up.marker, install.FAILED)
        up.confirm_started()
        self.assertIsNone(up._read_state()["installed"])


def threading_module():
    return service.threading


class ReadOnlyFolderTest(unittest.TestCase):
    """Program folder not writable (e.g. Program Files): the new version goes to Downloads on request."""

    NAME = "UsageMonitor-1.4.0-windows-x86_64.exe"

    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.data = os.path.join(self.dir, "data")
        self.downloads = os.path.join(self.dir, "Downloads")
        os.mkdir(self.data)
        self.key = Key()
        self.payload = os.urandom(50_000)
        sha = hashlib.sha256(self.payload).hexdigest()
        signed = manifest_text(files=[(sha, len(self.payload), "windows-x86_64", self.NAME)])
        self.body = {"ok": True, "code": "update_available", "data": {"release": release_for(self.key, signed)}}
        config = {"api": "https://example.invalid/api/v2", "product": V_PRODUCT, "keys": [self.key.pinned()]}
        self.up = service.Updater(data_dir=self.data, exe=os.path.join(self.dir, "UsageMonitor.exe"),
                                  frozen=True, dev=False, version="1.3.0", config=config)
        self.up.label = "windows-x86_64"
        self.up._block = "readonly"
        self.up.trust.fetched_at = time.time()
        patches = [
            mock.patch.object(service, "downloads_dir", return_value=self.downloads),
            mock.patch.object(net, "get_json", return_value=(self.body, None)),
            mock.patch.object(net, "_open", side_effect=lambda *a, **k: _FakeResponse(self.payload)),
        ]
        self.mocks = [p.start() for p in patches]
        for p in patches:
            self.addCleanup(p.stop)

    def tearDown(self):
        for root, dirs, files in os.walk(self.dir, topdown=False):
            for name in files:
                os.remove(os.path.join(root, name))
            for name in dirs:
                os.rmdir(os.path.join(root, name))
        os.rmdir(self.dir)

    def ask_download(self):
        self.up._download_requested = True
        self.up._cycle(manual=True)

    def test_nothing_is_downloaded_without_asking(self):
        self.up._cycle(manual=False)
        status = self.up.status()
        self.assertEqual((status["phase"], status["blocked"], status["can_install"]), ("available", "readonly", False))
        self.assertFalse(os.path.exists(self.downloads))
        self.mocks[2].assert_not_called()

    def test_requested_download_lands_in_downloads(self):
        self.ask_download()
        target = os.path.join(self.downloads, self.NAME)
        with open(target, "rb") as f:
            self.assertEqual(f.read(), self.payload)
        self.assertEqual(os.listdir(self.downloads), [self.NAME])  # no temp files left
        status = self.up.status()
        self.assertEqual((status["phase"], status["downloaded"], status["latest"]), ("downloaded", target, "1.4.0"))

        # The next check sees it is already there and does not download again.
        self.mocks[2].reset_mock()
        self.up._cycle(manual=False)
        self.mocks[2].assert_not_called()
        self.assertEqual(self.up.status()["phase"], "downloaded")

    def test_different_file_with_the_same_name_is_kept(self):
        os.mkdir(self.downloads)
        with open(os.path.join(self.downloads, self.NAME), "wb") as f:
            f.write(b"something else")
        self.ask_download()
        self.assertEqual(self.up.status()["downloaded"],
                         os.path.join(self.downloads, "UsageMonitor-1.4.0-windows-x86_64 (2).exe"))

    def test_bad_download_leaves_nothing(self):
        self.mocks[2].side_effect = lambda *a, **k: _FakeResponse(b"x" * len(self.payload))
        self.ask_download()
        self.assertEqual(os.listdir(self.downloads), [])
        self.assertEqual(self.up.status()["error"], "verification")

    def test_installed_by_hand_forgets_the_download(self):
        self.ask_download()
        newer = service.Updater(data_dir=self.data, exe=os.path.join(self.dir, "UsageMonitor.exe"),
                                frozen=True, dev=False, version="1.4.0", config=self.up.config)
        newer.setup_logging = lambda: None
        newer.startup()
        self.assertIsNone(newer.state["downloaded"])


# --- 7. key rotation --------------------------------------------------------

class RotationTest(unittest.TestCase):
    def test_vector_endorsement_extends_the_store(self):
        trust = TrustStore(V_PRODUCT, [VECTOR_KEY])
        new_kid = key_id(V_NEW_PUBLIC)
        keyset = {"product": V_PRODUCT, "keys": [{
            "kid": new_kid, "use": "release", "public": V_NEW_PUBLIC, "status": "next",
            "not_before": V_NEW_NOT_BEFORE, "not_after": None,
            "endorsements": [{"kid": V_KID, "signature": V_ENDORSEMENT}],
        }], "revocations": []}
        self.assertTrue(trust.apply_keyset(keyset))
        self.assertTrue(trust.has(new_kid, "release"))

    def test_endorsement_by_unknown_key_is_ignored(self):
        trust = TrustStore(V_PRODUCT, [VECTOR_KEY])
        stranger, new = Key(), Key()
        text = endorsement_text(V_PRODUCT, "release", new.public, V_NEW_NOT_BEFORE)
        keyset = {"product": V_PRODUCT, "keys": [{
            "kid": new.kid, "use": "release", "public": new.public, "not_before": V_NEW_NOT_BEFORE,
            "endorsements": [{"kid": stranger.kid, "signature": stranger.sign(text)}],
        }], "revocations": []}
        self.assertFalse(trust.apply_keyset(keyset))
        self.assertFalse(trust.has(new.kid, "release"))

    def test_endorsement_with_tampered_not_before_is_ignored(self):
        trust = TrustStore(V_PRODUCT, [VECTOR_KEY])
        keyset = {"product": V_PRODUCT, "keys": [{
            "kid": key_id(V_NEW_PUBLIC), "use": "release", "public": V_NEW_PUBLIC,
            "not_before": "2026-01-01T00:00:00+00:00",
            "endorsements": [{"kid": V_KID, "signature": V_ENDORSEMENT}],
        }], "revocations": []}
        self.assertFalse(trust.apply_keyset(keyset))

    def test_cross_use_endorsement_is_ignored(self):
        token = Key(use="token")
        trust = TrustStore(V_PRODUCT, [token.pinned()])
        new = Key()
        text = endorsement_text(V_PRODUCT, "release", new.public, V_NEW_NOT_BEFORE)
        keyset = {"product": V_PRODUCT, "keys": [{
            "kid": new.kid, "use": "release", "public": new.public, "not_before": V_NEW_NOT_BEFORE,
            "endorsements": [{"kid": token.kid, "signature": token.sign(text)}],
        }], "revocations": []}
        self.assertFalse(trust.apply_keyset(keyset))

    def test_chain_is_followed_in_any_order(self):
        k1, k2, k3 = Key(), Key(), Key()
        trust = TrustStore(V_PRODUCT, [k1.pinned()])

        def entry(new, signer):
            text = endorsement_text(V_PRODUCT, "release", new.public, V_NEW_NOT_BEFORE)
            return {"kid": new.kid, "use": "release", "public": new.public, "not_before": V_NEW_NOT_BEFORE,
                    "endorsements": [{"kid": signer.kid, "signature": signer.sign(text)}]}

        keyset = {"product": V_PRODUCT, "keys": [entry(k3, k2), entry(k2, k1)], "revocations": []}
        self.assertTrue(trust.apply_keyset(keyset))
        self.assertTrue(trust.has(k3.kid, "release"))

    def test_revocation_by_another_trusted_key_sticks(self):
        k1, k2 = Key(), Key()
        path = os.path.join(tempfile.mkdtemp(), "trust.json")
        trust = TrustStore(V_PRODUCT, [k1.pinned(), k2.pinned()], path)
        revoked_at = "2026-12-01T00:00:00+00:00"
        rev = {"kid": k1.kid, "use": "release", "revoked_at": revoked_at, "signed_by": k2.kid,
               "signature": k2.sign(revocation_text(V_PRODUCT, "release", k1.kid, revoked_at))}
        self.assertTrue(trust.apply_keyset({"product": V_PRODUCT, "keys": [], "revocations": [rev]}))
        self.assertFalse(trust.has(k1.kid, "release"))
        trust.save()
        reloaded = TrustStore(V_PRODUCT, [k1.pinned(), k2.pinned()], path)  # pinned again by config
        self.assertFalse(reloaded.has(k1.kid, "release"))
        self.assertTrue(reloaded.has(k2.kid, "release"))
        os.remove(path)
        os.rmdir(os.path.dirname(path))

    def test_self_signed_or_foreign_revocation_is_ignored(self):
        k1, other = Key(), Key()
        trust = TrustStore(V_PRODUCT, [k1.pinned()])
        revoked_at = "2026-12-01T00:00:00+00:00"
        text = revocation_text(V_PRODUCT, "release", k1.kid, revoked_at)
        self_signed = {"kid": k1.kid, "use": "release", "revoked_at": revoked_at,
                       "signed_by": k1.kid, "signature": k1.sign(text)}
        foreign = {"kid": k1.kid, "use": "release", "revoked_at": revoked_at,
                   "signed_by": other.kid, "signature": other.sign(text)}
        self.assertFalse(trust.apply_keyset({"product": V_PRODUCT, "keys": [], "revocations": [self_signed, foreign]}))
        self.assertTrue(trust.has(k1.kid, "release"))

    def test_keyset_for_another_product_is_refused(self):
        trust = TrustStore(V_PRODUCT, [VECTOR_KEY])
        with self.assertRaises(ValueError):
            trust.apply_keyset({"product": "0000000000000000", "keys": [], "revocations": []})


# --- production configuration -------------------------------------------------

class ConfigTest(unittest.TestCase):
    def test_pinned_production_key_is_consistent(self):
        from core.constants import UPDATE_CONFIG
        self.assertTrue(UPDATE_CONFIG["api"].startswith("https://"))
        store = TrustStore(UPDATE_CONFIG["product"], UPDATE_CONFIG["keys"])
        self.assertTrue(all(store.has(k["kid"], "release") for k in UPDATE_CONFIG["keys"]))

    def test_production_release_2_0_3_verifies(self):
        """Signed manifest of the published v2.0.3 (copied from the API)."""
        from core.constants import UPDATE_CONFIG
        signed = ("maznet-release:v2\nproduct 2a96844e9191fb62\nversion 2.0.3\n"
                  "released 2026-11-29T12:10:32+00:00\n"
                  "file 4628e8ca14155dd7d8f5f59b151a5a1812125ee133345ec0535490945cd8b86f 13712825 "
                  "windows-x86_64 UsageMonitor-v2.0.3.exe")
        release = {"signed": signed,
                   "signature": {"kid": "k4.pid.lmIOppOlF-76B37SaboXCmqB9VPqNS4fYAYx3o4oV_ia",
                                 "value": "4LloibwfiFWTG3cfYKnTfHBLqvKQp6hoZl6Z-xLEyP-Fa-DMWMcA9I3gA2BrAxOMMdvp6DS24XgCsZVirgTLAQ"},
                   "files": [{"name": "UsageMonitor-v2.0.3.exe", "url": "https://maznet.pl/api/v2/downloads/x"}]}
        store = TrustStore(UPDATE_CONFIG["product"], UPDATE_CONFIG["keys"])
        cand = mf.verify_release(release, store, UPDATE_CONFIG["product"], "2.0.2", "", "windows-x86_64")
        self.assertEqual(cand["file"]["size"], 13712825)


if __name__ == "__main__":
    unittest.main()
