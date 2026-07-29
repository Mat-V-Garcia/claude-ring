#!/usr/bin/env python3
"""
ring_bridge.py — pushes Claude Code session state to the WiFi status ring.

No dependencies (stdlib urllib). Point it at the device:
    export CLAUDE_RING_URL=http://claude-ring.local/status
(or the IP the ring shows on boot, if mDNS is flaky on your network)

Usage from a Claude Code hook:
    ring_bridge.py thinking | waiting | done | gone
Reads the hook JSON payload on stdin (session_id, cwd, message).
Never raises and never blocks longer than TIMEOUT — a sleeping ring must
never stall your Claude session.

Manual test:  echo '{}' | ring_bridge.py waiting --id test --title inbox
Demo loop:    ring_bridge.py --demo
Find it:      ring_bridge.py --ping
"""
import json
import os
import re
import sys
import tempfile
import time
import urllib.request

# comma-separated list: emulator and hardware ring can both receive updates
URLS = [u.strip() for u in
        os.environ.get("CLAUDE_RING_URL", "http://claude-ring.local/status").split(",")
        if u.strip()]
TIMEOUT = 1.0  # seconds per target; keep short


def send(payload: dict):
    data = json.dumps(payload, separators=(",", ":")).encode()
    for url in URLS:
        try:
            req = urllib.request.Request(
                url, data=data, headers={"Content-Type": "application/json"},
                method="POST")
            urllib.request.urlopen(req, timeout=TIMEOUT).read()
        except Exception:
            pass  # silent by design


def ping():
    for url in URLS:
        health = url.rsplit("/", 1)[0] + "/health"
        try:
            body = urllib.request.urlopen(health, timeout=2).read().decode().strip()
            print(f"{health} -> {body}")
        except Exception as e:
            print(f"{health} -> unreachable ({e})")
            print("Try the raw IP shown on the ring's boot screen or serial log:")
            print("  export CLAUDE_RING_URL=http://192.168.x.x/status")


# The Claude desktop app stores per-session metadata (incl. the generated
# session title) as local_*.json files keyed by cliSessionId. Scan file heads
# only — must stay well inside the hook's time budget, and never raise.
SESSION_STORES = [
    os.path.join(os.environ.get("APPDATA", ""), "Claude", "claude-code-sessions"),
    os.path.expanduser("~/Library/Application Support/Claude/claude-code-sessions"),
    os.path.expanduser("~/.config/Claude/claude-code-sessions"),
]


TITLE_CACHE = os.path.join(tempfile.gettempdir(), "claude_ring_title_cache.json")


def _title_from_file(path: str, pat) -> str:
    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            head = fh.read(16384)
        if not pat.search(head):
            return ""
        m = re.search(r'"title"\s*:\s*"((?:[^"\\]|\\.)*)"', head)
        return json.loads('"' + m.group(1) + '"') if m else ""
    except Exception:
        return ""


def session_title(sid: str):
    if not sid:
        return None
    pat = re.compile(r'"cliSessionId"\s*:\s*"' + re.escape(sid) + '"')
    cache = {}
    try:
        with open(TITLE_CACHE, encoding="utf-8") as fh:
            cache = json.load(fh)
    except Exception:
        pass
    cached = cache.get(sid)
    if cached:  # fresh read so renames are picked up without a rescan
        title = _title_from_file(cached, pat)
        if title:
            return title
    best = None  # (mtime, title, path)
    try:
        for store in SESSION_STORES:
            if not os.path.isdir(store):
                continue
            for root, _dirs, files in os.walk(store):
                for name in files:
                    if not name.endswith(".json"):
                        continue
                    path = os.path.join(root, name)
                    title = _title_from_file(path, pat)
                    if not title:
                        continue
                    try:
                        mt = os.path.getmtime(path)
                    except Exception:
                        mt = 0
                    if best is None or mt > best[0]:
                        best = (mt, title, path)
    except Exception:
        pass
    if best:
        cache[sid] = best[2]
        try:
            with open(TITLE_CACHE, "w", encoding="utf-8") as fh:
                json.dump(cache, fh)
        except Exception:
            pass
        return best[1]
    return None


def label_from(hook: dict) -> str:
    title = session_title(hook.get("session_id", ""))
    if not title:
        cwd = hook.get("cwd") or os.getcwd()
        title = os.path.basename(cwd.rstrip("/")) or "claude"
    return title[:21]


def context_pct(hook: dict) -> str:
    """How full this session's context window is, from the transcript tail."""
    try:
        tp = hook.get("transcript_path") or ""
        if not tp or not os.path.isfile(tp):
            return ""
        window = int(os.environ.get("CLAUDE_RING_CTX_WINDOW", "200000"))
        with open(tp, "rb") as fh:
            size = os.path.getsize(tp)
            if size > 262144:
                fh.seek(-262144, 2)
            tail = fh.read().decode("utf-8", "replace")
        for line in reversed(tail.splitlines()):
            if '"usage"' not in line or '"isSidechain":true' in line:
                continue
            try:
                obj = json.loads(line)
            except Exception:
                continue
            u = (obj.get("message") or {}).get("usage") or {}
            tot = sum(int(u.get(k) or 0) for k in
                      ("input_tokens", "cache_read_input_tokens",
                       "cache_creation_input_tokens"))
            if tot > 0:
                return str(min(99, round(tot * 100 / window)))
    except Exception:
        pass
    return ""


def git_branch(cwd: str) -> str:
    try:
        g = os.path.join(cwd, ".git")
        if os.path.isfile(g):  # worktree: .git is a pointer file
            with open(g, encoding="utf-8") as fh:
                gd = fh.read().strip()
            if not gd.startswith("gitdir:"):
                return ""
            g = gd.split(":", 1)[1].strip()
            if not os.path.isabs(g):
                g = os.path.join(cwd, g)
        with open(os.path.join(g, "HEAD"), encoding="utf-8") as fh:
            h = fh.read().strip()
        if h.startswith("ref:"):
            return h.rsplit("/", 1)[-1][:20]
        return h[:8]  # detached head
    except Exception:
        return ""


# turn timing: remember when each session started thinking so the done
# card can say how long the turn took
TURN_FILE = os.path.join(tempfile.gettempdir(), "claude_ring_turns.json")


def _load_turns() -> dict:
    try:
        with open(TURN_FILE, encoding="utf-8") as fh:
            return json.load(fh)
    except Exception:
        return {}


def _save_turns(d: dict):
    try:
        with open(TURN_FILE, "w", encoding="utf-8") as fh:
            json.dump(d, fh)
    except Exception:
        pass


def mark_thinking(sid: str):
    d = _load_turns()
    d[sid] = time.time()
    _save_turns(d)


def turn_duration(sid: str) -> str:
    d = _load_turns()
    t0 = d.pop(sid, None)
    if t0 is None:
        return ""
    _save_turns(d)
    secs = int(time.time() - t0)
    if secs < 60:
        return f"took {secs}s"
    if secs < 3600:
        return f"took {secs // 60}m {secs % 60:02d}s"
    return f"took {secs // 3600}h {(secs % 3600) // 60:02d}m"


def demo():
    seq = [
        ({"id": "a", "title": "pray-serve", "state": "thinking"}, 3),
        ({"id": "b", "title": "magisai", "state": "thinking"}, 2),
        ({"id": "a", "state": "waiting", "note": "approve edit?"}, 4),
        ({"id": "a", "state": "thinking"}, 3),
        ({"id": "b", "state": "done"}, 3),
        ({"id": "a", "state": "done"}, 3),
        ({"id": "a", "state": "gone"}, 1),
        ({"id": "b", "state": "gone"}, 1),
    ]
    for payload, wait in seq:
        print("->", payload)
        send(payload)
        time.sleep(wait)


def main():
    args = sys.argv[1:]
    if "--ping" in args:
        return ping()
    if "--demo" in args:
        return demo()

    state = args[0] if args else "done"
    raw = sys.stdin.read()
    try:  # tolerate BOMs or shell junk before the JSON object
        hook = json.loads(raw[raw.find("{"):] if "{" in raw else "{}")
    except Exception:
        hook = {}

    sid_full = hook.get("session_id", "local")
    sid = sid_full[:8]
    note = ""
    if state == "waiting":
        note = (hook.get("message") or "needs input")[:25]
    elif state == "thinking":
        note = " ".join((hook.get("prompt") or "").split())[:25]
        mark_thinking(sid_full)
    elif state == "done":
        note = turn_duration(sid_full)

    def opt(flag, default):
        return args[args.index(flag) + 1] if flag in args else default

    send({
        "id": opt("--id", sid),
        "title": opt("--title", label_from(hook)),
        "state": state,
        "note": note,
        "branch": git_branch(hook.get("cwd") or os.getcwd()),
        "ctx": context_pct(hook),  # string so the firmware's parser can read it
    })


if __name__ == "__main__":
    main()
