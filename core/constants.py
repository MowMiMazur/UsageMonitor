from core import APP_NAME, APP_VERSION, APP_DISPLAY_VERSION, IS_DEV  # noqa: F401

# Plain x.y.z (no dev marks) — what the update check sends and compares.
# The version itself is set in core/__init__.py (APP_VERSION).
VERSION = APP_VERSION

AUTHOR_NAME = "MAZNET"
AUTHOR_URL = "https://maznet.pl"

WINDOW_WIDTH = 760
WINDOW_HEIGHT = 800

# --- Updates (maznet.pl API v2, core/updater) ---
# Pinned configuration from the maznet.pl panel. Public keys only - nothing secret.
# Further keys are accepted only when endorsed by a key already trusted
# (core/updater/trust.py); this list is the starting point of that chain.
UPDATE_CONFIG = {
    "api": "https://maznet.pl/api/v2",
    "issuer": "https://maznet.pl",
    "product": "2a96844e9191fb62",
    "access": "public",
    "keys": [
        {
            "kid": "k4.pid.lmIOppOlF-76B37SaboXCmqB9VPqNS4fYAYx3o4oV_ia",
            "use": "release",
            "public": "k4.public.hQziOLC0adMxejp-T-rUz_KLfpA9sKv48e9lQ2k1eIs",
        },
    ],
}
UPDATE_PAGE = f"{AUTHOR_URL}/aplikacje/usagemonitor"   # fallback when the API gives none
UPDATE_TIMEOUT = 15              # seconds, one API request
UPDATE_DOWNLOAD_TIMEOUT = 60     # seconds without data while downloading
UPDATE_CHECK_INTERVAL = 24 * 3600
UPDATE_CHECK_JITTER = 3600       # random extra delay on top of the daily check
UPDATE_KEYS_INTERVAL = 24 * 3600
UPDATE_KEYS_MIN_INTERVAL = 3600  # unknown kid: refresh /keys at most this often
UPDATE_READY_TIMEOUT = 60        # new version must report "ready" within this
UPDATE_SELFTEST_TIMEOUT = 60


def get_full_version():
    """'v2.0.2' for a release, 'v2.0.2-dev+abc1234' for anything else."""
    return f"v{APP_DISPLAY_VERSION}"
