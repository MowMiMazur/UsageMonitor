"""Trust store for release signatures (maznet.pl API v2, section 6).

The store starts from the keys pinned in core/constants.py and lives in a JSON
file in the per-user data directory (%LOCALAPPDATA%\\UsageMonitor), which only
the user can write. A key that is not in the store is accepted only when a key
already in the store, of the same `use`, endorses it; a revocation is applied
only when another trusted key of the same `use` signed it.

Key ids are never taken from the server: a kid is the PASERK `k4.pid` of the
public key, computed here, so a key cannot be paired with someone else's kid.
Status and validity dates sent by the server are not signed, so they are not
used to drop keys (section 6.5 makes pruning optional).
"""

import os
import re
import json
import base64
import hashlib
import logging

from nacl.signing import VerifyKey
from nacl.exceptions import BadSignatureError

log = logging.getLogger("usagemonitor.update")

PUBLIC_PREFIX = "k4.public."
PID_PREFIX = "k4.pid."
USES = ("release", "token")

_B64URL = re.compile(r"^[A-Za-z0-9_-]*$")


def b64url_decode(text):
    """base64url without padding -> bytes. Anything else is a ValueError."""
    if not isinstance(text, str) or not _B64URL.match(text) or len(text) % 4 == 1:
        raise ValueError("not base64url")
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def raw_public_key(paserk):
    """'k4.public.<base64url(32 bytes)>' -> the 32 raw Ed25519 key bytes."""
    if not isinstance(paserk, str) or not paserk.startswith(PUBLIC_PREFIX):
        raise ValueError("not a k4.public key")
    raw = b64url_decode(paserk[len(PUBLIC_PREFIX):])
    if len(raw) != 32:
        raise ValueError("bad key length")
    return raw


def key_id(paserk):
    """PASERK k4.pid of a k4.public key: 'k4.pid.' + base64url(BLAKE2b-264(header + key))."""
    raw_public_key(paserk)  # validates the format
    digest = hashlib.blake2b((PID_PREFIX + paserk).encode("ascii"), digest_size=33).digest()
    return PID_PREFIX + base64.urlsafe_b64encode(digest).decode("ascii").rstrip("=")


def verify_signature(paserk, message, signature):
    """Pure Ed25519 (no prehash) over the exact message bytes. Never raises."""
    try:
        sig = b64url_decode(signature)
        if len(sig) != 64:
            return False
        VerifyKey(raw_public_key(paserk)).verify(message, sig)
        return True
    except (BadSignatureError, ValueError, TypeError):
        return False


def endorsement_text(product, use, public, not_before):
    return (f"maznet-key:v2\nproduct {product}\nuse {use}\n"
            f"key {public}\nnot_before {not_before}").encode("utf-8")


def revocation_text(product, use, kid, revoked_at):
    return (f"maznet-key-revoke:v2\nproduct {product}\nuse {use}\n"
            f"kid {kid}\nrevoked {revoked_at}").encode("utf-8")


def _is_text(value):
    return isinstance(value, str) and value != "" and "\n" not in value


class TrustStore:
    """kid -> {use, public}; plus the kids revoked so far (they never come back)."""

    def __init__(self, product, pinned_keys, path=None):
        self.product = product
        self.path = path
        self.keys = {}
        self.revoked = {}
        self.fetched_at = 0.0     # last successful /keys
        self.attempted_at = 0.0   # last /keys attempt (rate limit for unknown kids)
        self._load()
        for entry in pinned_keys:
            public, use = entry["public"], entry["use"]
            kid = key_id(public)
            if kid != entry["kid"] or use not in USES:
                raise ValueError(f"pinned key {entry['kid']} does not match its public key")
            if kid not in self.revoked:
                self.keys.setdefault(kid, {"use": use, "public": public})

    # --- persistence ---

    def _load(self):
        if not self.path:
            return
        try:
            with open(self.path, "r", encoding="utf-8") as f:
                data = json.load(f)
        except (OSError, ValueError):
            return
        if not isinstance(data, dict) or data.get("product") != self.product:
            return
        for kid, entry in (data.get("keys") or {}).items():
            try:
                if entry["use"] in USES and key_id(entry["public"]) == kid:
                    self.keys[kid] = {"use": entry["use"], "public": entry["public"]}
            except (KeyError, TypeError, ValueError):
                continue
        revoked = data.get("revoked") or {}
        if isinstance(revoked, dict):
            self.revoked = {k: str(v) for k, v in revoked.items() if isinstance(k, str)}
        for kid in self.revoked:
            self.keys.pop(kid, None)
        self.fetched_at = float(data.get("fetched_at") or 0)
        self.attempted_at = float(data.get("attempted_at") or 0)

    def save(self):
        if not self.path:
            return
        data = {
            "product": self.product,
            "keys": self.keys,
            "revoked": self.revoked,
            "fetched_at": self.fetched_at,
            "attempted_at": self.attempted_at,
        }
        tmp = self.path + ".tmp"
        try:
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(data, f, indent=1)
            os.replace(tmp, self.path)
        except OSError as e:
            log.warning("trust store not saved: %s", e)

    # --- queries ---

    def has(self, kid, use):
        entry = self.keys.get(kid)
        return entry is not None and entry["use"] == use

    def verify(self, use, kid, message, signature):
        """True only for a trusted key of exactly this `use` and a valid signature."""
        entry = self.keys.get(kid)
        if entry is None or entry["use"] != use:
            return False
        return verify_signature(entry["public"], message, signature)

    # --- rotation ---

    def apply_keyset(self, data):
        """Merge a `keyset` response. Returns True when the store changed."""
        if not isinstance(data, dict) or data.get("product") != self.product:
            raise ValueError("keyset for another product")
        keys = data.get("keys") if isinstance(data.get("keys"), list) else []
        revocations = data.get("revocations") if isinstance(data.get("revocations"), list) else []

        changed_any = False
        while True:  # K1 -> K2 -> K3 ...: repeat until nothing new arrives
            changed = self._apply_revocations(revocations)
            changed = self._apply_endorsements(keys) or changed
            if not changed:
                break
            changed_any = True
        return changed_any

    def _apply_revocations(self, revocations):
        changed = False
        for r in revocations:
            if not isinstance(r, dict):
                continue
            kid, use, revoked_at = r.get("kid"), r.get("use"), r.get("revoked_at")
            signed_by, signature = r.get("signed_by"), r.get("signature")
            if not all(_is_text(v) for v in (kid, use, revoked_at, signed_by, signature)):
                continue
            if use not in USES or kid in self.revoked or signed_by == kid:
                continue
            target = self.keys.get(kid)
            if target is not None and target["use"] != use:
                continue
            if not self.verify(use, signed_by, revocation_text(self.product, use, kid, revoked_at), signature):
                continue
            self.keys.pop(kid, None)
            self.revoked[kid] = revoked_at
            log.info("key revoked: %s (%s), signed by %s", kid, use, signed_by)
            changed = True
        return changed

    def _apply_endorsements(self, keys):
        changed = False
        for k in keys:
            if not isinstance(k, dict):
                continue
            public, use, not_before = k.get("public"), k.get("use"), k.get("not_before")
            if use not in USES or not _is_text(public) or not _is_text(not_before):
                continue
            try:
                kid = key_id(public)
            except ValueError:
                continue
            if k.get("kid") != kid or kid in self.keys or kid in self.revoked:
                continue
            text = endorsement_text(self.product, use, public, not_before)
            for e in k.get("endorsements") or []:
                if not isinstance(e, dict):
                    continue
                signer, signature = e.get("kid"), e.get("signature")
                if signer == kid or not _is_text(signer) or not _is_text(signature):
                    continue
                if self.verify(use, signer, text, signature):
                    self.keys[kid] = {"use": use, "public": public}
                    log.info("key added: %s (%s), endorsed by %s", kid, use, signer)
                    changed = True
                    break
        return changed
