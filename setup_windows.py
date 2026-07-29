#!/usr/bin/env python3
"""
setup_windows.py — one-command setup for the Claude status ring on Windows.

    python setup_windows.py

What it does:
  1. Wires four async hooks into ~/.claude/settings.json so every Claude Code
     session reports thinking / waiting / done / gone to the ring
     (a timestamped backup of settings.json is written first).
  2. Sets CLAUDE_RING_URL (defaults to the local emulator; set the env var
     before running to add a hardware ring, comma-separated).
  3. Creates "Claude Ring" shortcuts on the Desktop and Start Menu that run
     the emulator windowless via pythonw.

Then restart your Claude Code sessions — hooks load at session start.
"""
import json
import os
import shutil
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
BRIDGE = os.path.join(HERE, "bridge_wifi_ring_bridge.py")
EMULATOR = os.path.join(HERE, "ring_emulator.py")
ICON = os.path.join(HERE, "ring.ico")
SETTINGS = os.path.expanduser("~/.claude/settings.json")
RING_URL = os.environ.get("CLAUDE_RING_URL", "http://localhost:8787/status")

EVENTS = {"UserPromptSubmit": "thinking", "Notification": "waiting",
          "Stop": "done", "SessionEnd": "gone"}


def pythonw():
    w = os.path.join(os.path.dirname(sys.executable), "pythonw.exe")
    return w if os.path.isfile(w) else sys.executable


def is_ring_hook(entry):
    try:
        return any("ring_bridge" in a or "bridge_wifi_ring_bridge" in a
                   for h in entry.get("hooks", []) for a in (h.get("args") or []))
    except Exception:
        return False


def merge_hooks():
    settings = {}
    if os.path.isfile(SETTINGS):
        try:
            with open(SETTINGS, encoding="utf-8") as fh:
                settings = json.load(fh)
        except Exception:
            sys.exit(f"ERROR: {SETTINGS} exists but is not valid JSON - "
                     "fix it first, nothing was changed.")
        shutil.copy2(SETTINGS, SETTINGS + time.strftime(".%Y%m%d-%H%M%S.bak"))
    hooks = settings.setdefault("hooks", {})
    for event, state in EVENTS.items():
        entries = [e for e in hooks.get(event, []) if not is_ring_hook(e)]
        entries.append({"hooks": [{"type": "command", "command": sys.executable,
                                   "args": [BRIDGE, state],
                                   "timeout": 5, "async": True}]})
        hooks[event] = entries
    settings.setdefault("env", {})["CLAUDE_RING_URL"] = RING_URL
    os.makedirs(os.path.dirname(SETTINGS), exist_ok=True)
    with open(SETTINGS, "w", encoding="utf-8") as fh:
        json.dump(settings, fh, indent=2)
    print(f"hooks + env merged into {SETTINGS}")


def set_user_env():
    subprocess.run(["setx", "CLAUDE_RING_URL", RING_URL],
                   capture_output=True, check=False)
    print(f"user env CLAUDE_RING_URL = {RING_URL}")


def make_shortcuts():
    ps = r"""
$ws = New-Object -ComObject WScript.Shell
foreach ($dest in @([Environment]::GetFolderPath('Desktop'),
                    "$env:APPDATA\Microsoft\Windows\Start Menu\Programs")) {
  $l = $ws.CreateShortcut((Join-Path $dest "Claude Ring.lnk"))
  $l.TargetPath = "{PYW}"
  $l.Arguments = '"{SCRIPT}"'
  $l.WorkingDirectory = "{HERE}"
  if (Test-Path "{ICO}") { $l.IconLocation = "{ICO}" }
  $l.Description = "Claude status ring emulator"
  $l.Save()
  Write-Output ("shortcut: " + (Join-Path $dest "Claude Ring.lnk"))
}
""".replace("{PYW}", pythonw()).replace("{SCRIPT}", EMULATOR) \
   .replace("{HERE}", HERE).replace("{ICO}", ICON)
    r = subprocess.run(["powershell", "-NoProfile", "-Command", ps],
                       capture_output=True, text=True)
    print(r.stdout.strip() or r.stderr.strip())


def main():
    if os.name != "nt":
        sys.exit("This setup script is Windows-only. On other platforms, wire "
                 "the hooks per README.md.")
    merge_hooks()
    set_user_env()
    make_shortcuts()
    print()
    print("Done. Launch the ring from the 'Claude Ring' shortcut, then")
    print("restart your Claude Code sessions (hooks load at session start).")


if __name__ == "__main__":
    main()
