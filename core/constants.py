from core import APP_NAME, APP_VERSION, APP_DISPLAY_VERSION, IS_DEV  # noqa: F401

# Plain x.y.z (no dev marks) — what the update check sends and compares.
# The version itself is set in core/__init__.py (APP_VERSION).
VERSION = APP_VERSION

AUTHOR_NAME = "MAZNET"
AUTHOR_URL = "https://maznet.pl"

WINDOW_WIDTH = 760
WINDOW_HEIGHT = 800

# --- Update check (maznet.pl public API) ---
UPDATE_SLUG = "usagemonitor"
UPDATE_API_URL = "https://maznet.pl/api/v1/updates"
UPDATE_FALLBACK_PAGE = f"{AUTHOR_URL}/aplikacje/{UPDATE_SLUG}"
UPDATE_TIMEOUT = 8          # seconds for a single HTTP request
UPDATE_MIN_INTERVAL = 3600       # don't hit the network more often than this


def get_full_version():
    """'v2.0.2' for a release, 'v2.0.2-dev+abc1234' for anything else."""
    return f"v{APP_DISPLAY_VERSION}"
