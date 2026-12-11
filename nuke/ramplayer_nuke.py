"""Open the selected Read/Write node(s) in RamPlayer (two nodes = A/B wipe).

install.ps1 copies this file into your .nuke folder with the RamPlayer folder filled in
below, and adds a menu entry (Alt+Shift+E) to menu.py.
"""
import os
import subprocess

import nuke

RAMPLAYER_DIR = os.environ.get("RAMPLAYER_DIR") or r"__RAMPLAYER_DIR__"
if RAMPLAYER_DIR.startswith("__"):  # not filled in by the installer: assume .nuke/ramplayer
    RAMPLAYER_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "ramplayer")
PYTHONW = os.path.join(RAMPLAYER_DIR, ".venv", "Scripts", "pythonw.exe")
SCRIPT = os.path.join(RAMPLAYER_DIR, "ramplayer.py")
LAUNCHER = os.path.join(RAMPLAYER_DIR, "RamPlayer.exe")  # hands off to the background player


def _selected_paths():
    paths = []
    for node in reversed(nuke.selectedNodes()):
        if node.knob("file") is None:
            continue
        path = nuke.filename(node)
        if path and path not in paths:
            paths.append(path)
    return paths[:2]


def launch(paths=None):
    paths = paths or _selected_paths()
    if not paths:
        nuke.message("RamPlayer: select a Read or Write node (two for an A/B wipe).")
        return
    if not os.path.exists(PYTHONW):
        nuke.message("RamPlayer is not installed here:\n" + RAMPLAYER_DIR + "\n\nRun install.bat in the RamPlayer folder.")
        return
    # Nuke's own Python/Qt settings must not leak into the player's Python.
    env = {k: v for k, v in os.environ.items()
           if not k.upper().startswith(("PYTHON", "QT_", "PYSIDE"))}
    cmd = [LAUNCHER] if os.path.exists(LAUNCHER) else [PYTHONW, SCRIPT]
    DETACHED_PROCESS, NEW_GROUP = 0x00000008, 0x00000200
    print("RamPlayer: opening " + " | ".join(paths))  # shows in the Script Editor
    try:
        subprocess.Popen(cmd + paths, env=env, cwd=RAMPLAYER_DIR,
                         creationflags=DETACHED_PROCESS | NEW_GROUP, close_fds=True)
    except Exception as exc:
        nuke.message("RamPlayer could not start:\n%s\n\n%s" % (cmd[0], exc))
        return
    log = os.path.join(os.environ.get("LOCALAPPDATA", RAMPLAYER_DIR), "RamPlayer", "launch_log.txt")
    try:
        import time
        os.makedirs(os.path.dirname(log), exist_ok=True)
        with open(log, "a") as fh:
            fh.write("%s  nuke: %s\n" % (time.strftime("%Y-%m-%d %H:%M:%S"), " ".join(paths)))
    except OSError:
        pass
