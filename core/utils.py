import os
import sys
import psutil


def resource_path(relative_path):
    """Resolve a bundled resource path, both from source and from a PyInstaller build."""
    if hasattr(sys, "_MEIPASS"):
        return os.path.join(sys._MEIPASS, relative_path)
    base = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    return os.path.join(base, relative_path)


def app_base_dir():
    """Directory next to the running program (where logs are written)."""
    return os.path.dirname(os.path.abspath(sys.argv[0]))


def get_process_list():
    """[(pid, ppid, name), ...] sorted by name; ppid lets the UI build process trees."""
    processes = []
    for proc in psutil.process_iter(['pid', 'ppid', 'name']):
        try:
            info = proc.info
            processes.append((info['pid'], info['ppid'], info['name'] or "?"))
        except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
            pass
    return sorted(processes, key=lambda x: x[2].lower())


def downloads_dir():
    """The user's Downloads folder; follows it when it was moved (Windows Known Folder)."""
    if os.name == "nt":
        try:
            import ctypes
            import uuid
            from ctypes import wintypes

            class GUID(ctypes.Structure):
                _fields_ = [("Data1", wintypes.DWORD), ("Data2", wintypes.WORD),
                            ("Data3", wintypes.WORD), ("Data4", ctypes.c_ubyte * 8)]

            folder_id = GUID.from_buffer_copy(uuid.UUID("{374DE290-123F-4565-9164-39C4925E467B}").bytes_le)
            path = ctypes.c_wchar_p()
            get_path = ctypes.windll.shell32.SHGetKnownFolderPath
            get_path.argtypes = [ctypes.POINTER(GUID), wintypes.DWORD, wintypes.HANDLE,
                                 ctypes.POINTER(ctypes.c_wchar_p)]
            if get_path(ctypes.byref(folder_id), 0, None, ctypes.byref(path)) == 0:
                try:
                    if path.value:
                        return path.value
                finally:
                    ctypes.windll.ole32.CoTaskMemFree(path)
        except (OSError, AttributeError, ValueError):
            pass
    return os.path.join(os.path.expanduser("~"), "Downloads")


def app_data_dir():
    """Per-user writable directory for caches (the program dir may be read-only)."""
    base = os.environ.get("LOCALAPPDATA") or os.environ.get("APPDATA")
    if not base:
        base = os.path.join(os.path.expanduser("~"), ".cache")
    path = os.path.join(base, "UsageMonitor")
    try:
        os.makedirs(path, exist_ok=True)
    except OSError:
        return app_base_dir()
    return path
