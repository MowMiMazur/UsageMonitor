import sys


def main():
    # Trial run of a freshly downloaded version (core/updater/install.py): no window.
    if len(sys.argv) >= 2 and sys.argv[1] == "--self-test":
        from core.selftest import run
        sys.exit(run(sys.argv[1:]))

    from core.updater.service import Updater

    updater = Updater()
    updater.startup()
    if updater.apply_at_start():
        return  # the new version is running and has confirmed it started

    import webview

    from core.api import Api
    from core.utils import resource_path
    from core.constants import APP_NAME, IS_DEV, get_full_version, WINDOW_WIDTH, WINDOW_HEIGHT

    api = Api(updater)

    window = webview.create_window(
        title=f"{APP_NAME} {get_full_version()}" + (" [DEV]" if IS_DEV else ""),
        url=resource_path("web/index.html"),
        js_api=api,
        width=WINDOW_WIDTH,
        height=WINDOW_HEIGHT,
        min_size=(WINDOW_WIDTH, WINDOW_HEIGHT),  # can't shrink below the initial size
        background_color="#0b0d11",
        text_select=False,
    )
    api.set_window(window)
    # The window is up: a version just installed by the updater reports "ready".
    window.events.loaded += updater.confirm_started

    webview.start(gui="edgechromium")

    # "Restart now" in the update dialog closed the window: install and hand over.
    updater.restart_into_update()


if __name__ == "__main__":
    main()
