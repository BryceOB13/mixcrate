"""The parts of the web UI that touch this computer: folder dialogs, the file manager, the browser."""
from __future__ import annotations

import http.client
import json
import socket
import subprocess
import sys
import threading
import time
import urllib.request
import webbrowser
from pathlib import Path

from .errors import MixCrateError

PICK = '''on run argv
tell me to activate
return POSIX path of (choose folder with prompt (item 2 of argv) default location POSIX file (item 1 of argv))
end run'''


def can_pick() -> bool:
    return sys.platform == "darwin"


def pick_folder(start: Path, prompt: str) -> Path | None:
    """Show the system folder dialog. None means the user cancelled."""
    if not can_pick():
        raise MixCrateError("There is no folder dialog on this system.", "Type the folder's path instead.")
    start = next((p for p in (start, *start.parents) if p.is_dir()), Path.home())
    r = subprocess.run(["osascript", "-e", PICK, str(start), prompt], capture_output=True, text=True)
    if r.returncode:
        if "-128" in r.stderr:  # AppleScript's "user cancelled"
            return None
        raise MixCrateError("The folder dialog could not be opened.", "Type the folder's path instead.")
    return Path(r.stdout.rstrip("\n"))


def reveal(path: Path) -> None:
    """Show a folder, or a file selected in its folder."""
    if sys.platform == "darwin":
        cmd = ["open", str(path)] if path.is_dir() else ["open", "-R", str(path)]
    else:
        cmd = ["xdg-open", str(path if path.is_dir() else path.parent)]
    try:
        subprocess.run(cmd, check=True, capture_output=True)
    except (OSError, subprocess.CalledProcessError) as e:
        raise MixCrateError("The folder could not be opened.", f"It is at {path}") from e


def _is_mixcrate(port: int) -> bool:
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/setup", timeout=1) as r:
            return json.load(r).get("app") == "mixcrate"
    except (OSError, ValueError, AttributeError, http.client.HTTPException):
        return False


def _free(port: int) -> bool:
    with socket.socket() as s:
        return s.connect_ex(("127.0.0.1", port)) != 0


def find_port(port: int, tries: int = 20) -> tuple[int, bool]:
    """(port, already_running): MixCrate if it is already up nearby, else the first free port."""
    ports = range(port, port + tries)
    taken = [p for p in ports if not _free(p)]
    if running := next((p for p in taken if _is_mixcrate(p)), None):
        return running, True
    if free := next((p for p in ports if p not in taken), None):
        return free, False
    raise MixCrateError(f"Ports {port} to {port + tries - 1} are all in use.", "Pass a different --port.")


def open_when_ready(port: int) -> None:
    def wait():
        for _ in range(100):
            if not _free(port):
                webbrowser.open(f"http://127.0.0.1:{port}")
                return
            time.sleep(0.1)

    threading.Thread(target=wait, daemon=True).start()
