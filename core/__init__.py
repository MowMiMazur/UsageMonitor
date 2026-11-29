"""UsageMonitor. Process sampling backend (psutil) split from the webview UI."""

APP_NAME = "UsageMonitor"
APP_AUTHOR = "MAZNET Mateusz Mazur"

# Release version (x.y.z) — the single source of truth. A release is cut by
# pushing the tag v<APP_VERSION>; the release workflow refuses any other tag.
APP_VERSION = "2.0.3"

# Build stamp. build.ps1 writes core/_build_info.py for the duration of a build
# (dev locally, release only on GitHub Actions). Running from source has no
# stamp and counts as a dev build.
APP_CHANNEL = "dev"
APP_BUILD = ""
try:
    from ._build_info import APP_BUILD, APP_CHANNEL  # type: ignore[import-not-found]
except ImportError:
    pass

IS_DEV = APP_CHANNEL != "release"

# What the user sees: "2.0.2" for a release, "2.0.2-dev+abc1234" otherwise.
# APP_VERSION stays plain x.y.z — the update check compares against it.
# The window title gets " [DEV]" on top of that (main.py).
if IS_DEV:
    APP_DISPLAY_VERSION = f"{APP_VERSION}-dev" + (f"+{APP_BUILD}" if APP_BUILD else "")
else:
    APP_DISPLAY_VERSION = APP_VERSION
