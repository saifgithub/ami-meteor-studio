"""AMI Meteor Studio as a desktop app: the local server in a background thread, shown in a native window.

Run:  python3 desktop.py [optional/path/to/file.xisf]
Without pywebview installed it opens your default browser instead and keeps running until Ctrl+C.
"""
from __future__ import annotations

import multiprocessing

if __name__ == "__main__":
    import paths
    paths.ensure_stdio()                 # windowed Windows exe: sys.stdout/stderr are None
    multiprocessing.freeze_support()     # must come first: frozen spawn workers re-enter here

import base64
import os
import socket
import sys
import threading
import time
import urllib.request
from pathlib import Path

TITLE = "AMI Meteor Studio"


def _start_server(app_mod):
    import uvicorn
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))                      # port 0: the OS picks a free port
    port = sock.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(app_mod.app, host="127.0.0.1", port=port, log_level="warning"))
    th = threading.Thread(target=lambda: server.run(sockets=[sock]), name="uvicorn", daemon=True)
    th.start()
    url = f"http://127.0.0.1:{port}/"
    for _ in range(300):                             # wait until it answers (max ~30 s)
        try:
            urllib.request.urlopen(url, timeout=1).read(1)
            break
        except Exception:                            # noqa: BLE001
            if not th.is_alive():
                raise RuntimeError("the local server failed to start")
            time.sleep(0.1)
    return server, th, url


class Api:
    """Exposed to the page as window.pywebview.api (downloads cannot work in an embedded webview)."""

    def __init__(self):
        self.window = None

    def save_file(self, name, b64):
        import webview
        kind = getattr(getattr(webview, "FileDialog", None), "SAVE", None) or webview.SAVE_DIALOG
        start = Path.home() / "Downloads"
        res = self.window.create_file_dialog(kind, directory=str(start if start.is_dir() else Path.home()),
                                             save_filename=name)
        if not res:
            return ""
        path = res if isinstance(res, str) else res[0]
        Path(path).write_bytes(base64.b64decode(b64))
        return str(path)


def _shutdown(app_mod, server, th):
    app_mod.BATCH_CANCEL.set()
    app_mod.EXPORT_CANCEL.set()
    server.should_exit = True
    th.join(timeout=5)
    for p in multiprocessing.active_children():      # scan workers
        try:
            p.terminate()
        except Exception:                            # noqa: BLE001
            pass
    for p in multiprocessing.active_children():
        p.join(timeout=2)


def _run_in_browser(app_mod, server, th, url, why):
    print(f"{why}: opening {url} in your browser (Ctrl+C to quit)")
    import webbrowser
    webbrowser.open(url)
    try:
        while th.is_alive():
            time.sleep(0.5)
    except KeyboardInterrupt:
        pass
    _shutdown(app_mod, server, th)


def main():
    import paths
    paths.ensure_stdio()
    multiprocessing.freeze_support()
    import app as app_mod
    if len(sys.argv) > 1:
        app_mod.S.doc = app_mod.open_xisf(sys.argv[1])
    server, th, url = _start_server(app_mod)
    try:
        import webview
    except Exception as e:                           # noqa: BLE001  not installed, or its backend (pythonnet, GTK) fails to load
        _run_in_browser(app_mod, server, th, url, f"pywebview is not available ({e})")
        return
    api = Api()
    try:
        api.window = webview.create_window(TITLE, url, js_api=api, width=1500, height=950, min_size=(1100, 700))
        webview.start()                              # returns when the window is closed
    except Exception as e:                           # noqa: BLE001  backend missing/failed (e.g. no WebView2 or GTK)
        import traceback
        traceback.print_exc()
        _run_in_browser(app_mod, server, th, url, f"the native window could not start ({e})")
        return
    _shutdown(app_mod, server, th)
    sys.stdout.flush()
    os._exit(0)


if __name__ == "__main__":
    main()
