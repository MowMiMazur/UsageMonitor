"""Release manifest checks (maznet.pl API v2, sections 5 and 7a).

The signature is verified over the bytes of `release.signed` exactly as they came
in the JSON; only then is the text parsed. Everything the installer relies on
(version, release date, file name, size, SHA-256) comes from that signed text,
never from the unsigned `files[]`, which only supplies the download URL.
"""

import re
import sys
import platform

HEADER = "maznet-release:v2"

SEMVER = re.compile(r"^(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)$")
FILE_NAME = re.compile(r"^[A-Za-z0-9._-]{1,128}$")
SHA256_HEX = re.compile(r"^[0-9a-f]{64}$")
SIZE = re.compile(r"^[1-9]\d{0,11}$")
PLATFORM = re.compile(r"^(-|[a-z0-9]+-[a-z0-9_]+)$")
# Always this exact shape, so string order is chronological order.
RELEASED = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\+00:00$")

MAX_FILE_SIZE = 512 * 1024 * 1024


class ReleaseRejected(Exception):
    """The release must not be installed (reason in str(e))."""


class UnknownKey(ReleaseRejected):
    """The signing kid is not in the trust store: refresh /keys and try once more."""


def parse_version(text):
    match = SEMVER.match(text or "")
    if not match:
        raise ValueError(f"not X.Y.Z: {text!r}")
    return tuple(int(x) for x in match.groups())


def is_newer(candidate, installed):
    try:
        return parse_version(candidate) > parse_version(installed)
    except ValueError:
        return False


def platform_label(sys_platform=None, machine=None):
    """'windows-x86_64', 'linux-aarch64', 'macos-arm64', ... (section 7a)."""
    sys_platform = sys.platform if sys_platform is None else sys_platform
    machine = (platform.machine() if machine is None else machine).lower()
    os_name = {"win32": "windows", "darwin": "macos"}.get(
        sys_platform, "linux" if sys_platform.startswith("linux") else "")
    if machine in ("amd64", "x86_64"):
        arch = "x86_64"
    elif machine in ("arm64", "aarch64"):
        arch = "aarch64" if os_name == "linux" else "arm64"
    else:
        arch = ""
    if not os_name or not arch:
        raise RuntimeError(f"unsupported platform: {sys_platform}/{machine}")
    return f"{os_name}-{arch}"


def parse_manifest(signed, product):
    """Strict parse of an already signature-checked manifest."""
    lines = signed.split("\n")
    if len(lines) < 5 or lines[0] != HEADER:
        raise ReleaseRejected("bad manifest header")
    head = {}
    for line, key in zip(lines[1:4], ("product", "version", "released")):
        name, _, value = line.partition(" ")
        if name != key or not value:
            raise ReleaseRejected(f"bad manifest line: {key}")
        head[key] = value
    if head["product"] != product:
        raise ReleaseRejected("manifest for another product")
    try:
        parse_version(head["version"])
    except ValueError:
        raise ReleaseRejected("bad version in manifest") from None
    if not RELEASED.match(head["released"]):
        raise ReleaseRejected("bad release date in manifest")

    files, names = [], set()
    for line in lines[4:]:
        parts = line.split(" ")
        if len(parts) != 5 or parts[0] != "file":
            raise ReleaseRejected("bad file line")
        _, sha256, size, plat, name = parts
        if not (SHA256_HEX.match(sha256) and SIZE.match(size)
                and PLATFORM.match(plat) and FILE_NAME.match(name)):
            raise ReleaseRejected("bad file line")
        if name in names:
            raise ReleaseRejected("duplicate file name")
        names.add(name)
        files.append({
            "sha256": sha256,
            "size": int(size),
            "platform": None if plat == "-" else plat,
            "name": name,
        })
    return {"product": head["product"], "version": head["version"],
            "released": head["released"], "files": files}


def select_file(files, label):
    """Exactly one file for this platform, else exactly one for all; never a guess."""
    exact = [f for f in files if f["platform"] == label]
    if len(exact) == 1:
        return exact[0]
    if not exact:
        generic = [f for f in files if f["platform"] is None]
        if len(generic) == 1:
            return generic[0]
    raise ReleaseRejected(f"no release file for this platform ({label})")


def check_manifest(manifest, installed, released_floor):
    """Anti-rollback: strictly newer version, release date not before the last installed one."""
    if not is_newer(manifest["version"], installed):
        raise ReleaseRejected(f"version {manifest['version']} is not newer than {installed}")
    if released_floor and manifest["released"] < released_floor:
        raise ReleaseRejected("release date earlier than the installed release")


def verify_release(release, trust, product, installed, released_floor, label):
    """Section 5, in order. Returns the candidate to install or raises ReleaseRejected.

    The returned dict holds only signed data plus the download URL looked up by name.
    """
    if not isinstance(release, dict):
        raise ReleaseRejected("no release in response")
    signed = release.get("signed")
    signature = release.get("signature") or {}
    kid, value = signature.get("kid"), signature.get("value")
    if not isinstance(signed, str) or not isinstance(kid, str) or not isinstance(value, str):
        raise ReleaseRejected("release is not signed")

    if not trust.has(kid, "release"):
        if kid in trust.keys or kid in trust.revoked:
            raise ReleaseRejected("signing key is not a trusted release key")
        raise UnknownKey("unknown signing key")
    if not trust.verify("release", kid, signed.encode("utf-8"), value):
        raise ReleaseRejected("release signature invalid")

    manifest = parse_manifest(signed, product)
    check_manifest(manifest, installed, released_floor)
    target = select_file(manifest["files"], label)

    url = None
    for f in release.get("files") or []:
        if isinstance(f, dict) and f.get("name") == target["name"]:
            url = f.get("url")
            break
    if not isinstance(url, str) or not url.startswith("https://"):
        raise ReleaseRejected("no download address for the release file")
    if target["size"] > MAX_FILE_SIZE:
        raise ReleaseRejected("release file too large")

    return {
        "version": manifest["version"],
        "released": manifest["released"],
        "file": dict(target),
        "url": url,
        "signed": signed,
        "kid": kid,
        "signature": value,
    }


def recheck_staged(staged, trust, product, installed, released_floor, label):
    """Re-verify a stored candidate (signature, manifest, file entry) before installing it."""
    signed, kid, value = staged.get("signed"), staged.get("kid"), staged.get("signature")
    if not all(isinstance(v, str) for v in (signed, kid, value)):
        raise ReleaseRejected("staged update has no signature")
    if not trust.verify("release", kid, signed.encode("utf-8"), value):
        raise ReleaseRejected("staged update signature invalid")
    manifest = parse_manifest(signed, product)
    check_manifest(manifest, installed, released_floor)
    target = select_file(manifest["files"], label)
    if target != staged.get("file") or manifest["version"] != staged.get("version"):
        raise ReleaseRejected("staged update does not match its manifest")
    return manifest
