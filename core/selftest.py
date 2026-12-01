"""`UsageMonitor.exe --self-test <report.json>`: the updater's trial run of a new version.

Imports everything the program needs to start (UI toolkit, sampling, signatures),
checks the bundled UI files and writes {"version", "channel"} to the given path.
Exit code 0 only when all of that worked. No window is opened.
"""

import os
import json


def run(argv):
    if len(argv) != 2 or not argv[1]:
        return 2
    out_path = argv[1]
    try:
        import webview  # noqa: F401
        import psutil  # noqa: F401
        import nacl.signing  # noqa: F401
        from core import APP_VERSION, APP_CHANNEL
        from core.api import Api  # noqa: F401
        from core.updater.service import Updater  # noqa: F401
        from core.utils import resource_path

        for rel in ("web/index.html", "web/js/app.js", "assets/icon.ico"):
            if not os.path.isfile(resource_path(rel)):
                return 3
        psutil.Process().memory_info()

        with open(out_path, "w", encoding="utf-8") as f:
            json.dump({"version": APP_VERSION, "channel": APP_CHANNEL}, f)
        return 0
    except Exception:
        return 1
