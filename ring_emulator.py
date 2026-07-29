#!/usr/bin/env python3
"""
ring_emulator.py — software stand-in for the XIAO ESP32-S3 status ring.

Opens a round-display window (240x240, scaled) and serves the same API
as the firmware, so ring_bridge.py and your Claude Code hooks work
against it unchanged:

    POST /status   {"id":"a1","title":"pray-serve","state":"thinking"}
                   {"id":"a1","state":"waiting","note":"approve edit?"}
                   {"id":"a1","state":"gone"}
    GET  /health   -> ok

No dependencies (stdlib tkinter + http.server).

Run:            python ring_emulator.py
Point hooks:    export CLAUDE_RING_URL=http://localhost:8787/status
                (PowerShell:  $env:CLAUDE_RING_URL = "http://localhost:8787/status")
Self demo:      python ring_emulator.py --demo
Options:        --port 8787   --scale 2

Click the ring to cycle sessions (that's the touch screen).
"""
import argparse
import json
import math
import os
import random
import threading
import time
import tkinter as tk
import tkinter.font as tkfont
import urllib.request
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

# ---------- state (mirrors the firmware) ----------
S_IDLE, S_THINKING, S_WAITING, S_DONE = 0, 1, 2, 3

STATE_NAMES = {"thinking": S_THINKING, "waiting": S_WAITING, "done": S_DONE}
COLORS = {
    S_THINKING: "#6ec8f5",   # cyan, matches the corona glow
    S_WAITING:  "#ffa528",   # 255,165, 40
    S_DONE:     "#46dc82",   #  70,220,130
    S_IDLE:     "#5a5a64",   #  90, 90,100
}
CORONA_RIM = "#c9f2ff"       # near-white cyan at the eclipse rim
CORONA_MID = "#38c4f2"
LABELS = {S_THINKING: "THINKING", S_WAITING: "NEEDS YOU", S_DONE: "DONE", S_IDLE: "IDLE"}

# idle-screen cyberpunk palette
NEON_C = "#00e5ff"
NEON_M = "#ff2bd6"
NEON_P = "#8a5cff"
NEON_G = "#39ff88"
COMET_TRAIL = ["#00e5ff", "#00c4dd", "#0096ad", "#066f80", "#084a55", "#0a3038"]
GLITCH_CHARS = "▓▒░#%<>/\\*"
IDLE_MSGS = ["AWAITING UPLINK", "SCANNING GRID", "NEURAL LINK IDLE",
             "NO CARRIER", "PORT WATCH ACTIVE", "SIGNAL: LOST"]

MAX_S = 8

# emulator-only comfort features
DONE_TTL_MS = 180_000   # done cards fade out after 3 minutes
DONE_FADE_MS = 20_000   # dimming window at the end of the TTL
SLIDE_MS = 240          # carousel slide duration
SNAP_MS = 160           # snap-back after a short drag
PAD = 8                 # transparent margin so halos aren't clipped at window edges


def dim(hexcol, f):
    r = int(int(hexcol[1:3], 16) * f)
    g = int(int(hexcol[3:5], 16) * f)
    b = int(int(hexcol[5:7], 16) * f)
    return f"#{r:02x}{g:02x}{b:02x}"


def mix(c1, c2, t):
    a = [int(c1[i:i + 2], 16) for i in (1, 3, 5)]
    b = [int(c2[i:i + 2], 16) for i in (1, 3, 5)]
    return "#%02x%02x%02x" % tuple(int(a[i] + (b[i] - a[i]) * t) for i in range(3))


class Session:
    __slots__ = ("id", "title", "note", "branch", "ctx", "state", "changed", "used")

    def __init__(self):
        self.id = ""
        self.title = ""
        self.note = ""
        self.branch = ""
        self.ctx = 0
        self.state = S_IDLE
        self.changed = 0.0
        self.used = False


# plan usage rows for the nested-rings slide: {"label","pct","reset"}
plan_rows = []

# persisted UI prefs: face scale and window position
SETTINGS_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                             "ring_settings.json")


def load_settings():
    try:
        with open(SETTINGS_PATH, encoding="utf-8") as fh:
            return json.load(fh)
    except Exception:
        return {}


def save_settings(d):
    try:
        with open(SETTINGS_PATH, "w", encoding="utf-8") as fh:
            json.dump(d, fh)
    except Exception:
        pass


def norm_plan(j):
    rows = []

    def iso_epoch(ra):
        if isinstance(ra, str):
            try:
                return datetime.fromisoformat(ra.replace("Z", "+00:00")).timestamp()
            except Exception:
                return 0.0
        return float(ra) if isinstance(ra, (int, float)) else 0.0

    # preferred: the API's `limits` array (has clean percents and model names)
    lims = j.get("limits")
    if isinstance(lims, list) and lims:
        for L in lims:
            if not isinstance(L, dict) or L.get("percent") is None:
                continue
            label = {"session": "5H", "weekly_all": "WK"}.get(L.get("kind"))
            if label is None:
                sc = ((L.get("scope") or {}).get("model") or {}).get("display_name")
                label = str(sc or L.get("kind") or "?")[:6].upper()
            rows.append({"label": label, "pct": int(L["percent"]),
                         "reset": iso_epoch(L.get("resets_at"))})
        if rows:
            return rows[:3]

    def add(label, v):
        if not isinstance(v, dict):
            return
        pct = v.get("utilization")
        if pct is None:
            return
        if isinstance(pct, float) and pct <= 1.0:
            pct *= 100
        reset = 0.0
        ra = v.get("resets_at")
        if isinstance(ra, str):
            try:
                reset = datetime.fromisoformat(ra.replace("Z", "+00:00")).timestamp()
            except Exception:
                pass
        elif isinstance(ra, (int, float)):
            reset = float(ra)
        rows.append({"label": label, "pct": int(round(pct)), "reset": reset})

    add("5H", j.get("five_hour"))
    add("WK", j.get("seven_day"))
    for k, v in j.items():
        if k.startswith("seven_day_"):
            add(k[len("seven_day_"):][:6].upper(), v)
            break
    return rows


OAUTH_CLIENT_ID = "9d1c250a-e61b-44d9-88ed-5944d1962f5e"  # Claude Code public client
CREDS_PATH = os.path.expanduser("~/.claude/.credentials.json")


def _creds_token():
    """claude.ai OAuth token from `claude auth login`, refreshed when stale."""
    try:
        with open(CREDS_PATH, encoding="utf-8") as fh:
            creds = json.load(fh)
    except Exception:
        return ""
    oa = creds.get("claudeAiOauth") or {}
    tok = oa.get("accessToken", "")
    exp = oa.get("expiresAt") or 0
    if tok and exp and exp / 1000.0 > time.time() + 300:
        return tok
    rt = oa.get("refreshToken", "")
    if not rt:
        return tok
    try:
        data = json.dumps({"grant_type": "refresh_token", "refresh_token": rt,
                           "client_id": OAUTH_CLIENT_ID}).encode()
        req = urllib.request.Request("https://console.anthropic.com/v1/oauth/token",
                                     data=data,
                                     headers={"Content-Type": "application/json"})
        r = json.loads(urllib.request.urlopen(req, timeout=15).read())
        if r.get("access_token"):
            oa["accessToken"] = r["access_token"]
            if r.get("refresh_token"):
                oa["refreshToken"] = r["refresh_token"]
            if r.get("expires_in"):
                oa["expiresAt"] = int((time.time() + r["expires_in"]) * 1000)
            creds["claudeAiOauth"] = oa
            with open(CREDS_PATH, "w", encoding="utf-8") as fh:
                json.dump(creds, fh, indent=2)
        return oa.get("accessToken", tok)
    except Exception:
        return tok


def fetch_plan():
    # 1) live: try each token source against the usage API; first success wins
    tokens = []
    t = _creds_token()
    if t:
        tokens.append(t)
    for k in ("CLAUDE_RING_OAUTH_TOKEN", "CLAUDE_CODE_OAUTH_TOKEN"):
        v = os.environ.get(k)
        if v:
            tokens.append(v)
    for tok in tokens:
        try:
            req = urllib.request.Request(
                "https://api.anthropic.com/api/oauth/usage",
                headers={"Authorization": "Bearer " + tok,
                         "anthropic-beta": "oauth-2025-04-20"})
            rows = norm_plan(json.loads(urllib.request.urlopen(req, timeout=10).read()))
            if rows:
                return rows
        except Exception:
            continue
    # 2) fallback: plan.json next to this script (same shape as the API reply)
    try:
        with open(os.path.join(os.path.dirname(os.path.abspath(__file__)),
                               "plan.json"), encoding="utf-8") as fh:
            return norm_plan(json.load(fh))
    except Exception:
        return []


def plan_poller():
    while True:
        rows = fetch_plan()
        if rows:
            with lock:
                plan_rows[:] = rows
        time.sleep(300)


# today's tally, shown on the ambient slide
stats = {"day": time.strftime("%Y-%m-%d"), "done": 0, "think_ms": 0.0}


def roll_day():
    day = time.strftime("%Y-%m-%d")
    if stats["day"] != day:
        stats.update(day=day, done=0, think_ms=0.0)


ses = [Session() for _ in range(MAX_S)]
lock = threading.Lock()
cur = 0
auto_cycle = True
last_touch = 0.0
last_cycle = 0.0


def millis():
    return time.monotonic() * 1000.0


def find_or_make(sid):
    for i in range(MAX_S):
        if ses[i].used and ses[i].id == sid:
            return i
    for i in range(MAX_S):
        if not ses[i].used:
            s = ses[i]
            s.id, s.title, s.note = sid, sid[:21], ""
            s.state, s.changed, s.used = S_IDLE, millis(), True
            return i
    return -1


def apply_payload(body):
    global cur, auto_cycle, last_cycle
    try:
        d = json.loads(body)
    except Exception:
        return
    sid = str(d.get("id", ""))[:23]
    if not sid:
        return
    with lock:
        if d.get("state") == "gone":
            for s in ses:
                if s.used and s.id == sid:
                    if s.state == S_THINKING:
                        roll_day()
                        stats["think_ms"] += millis() - s.changed
                    s.used = False
            return
        i = find_or_make(sid)
        if i < 0:
            return
        s = ses[i]
        if "title" in d:
            s.title = str(d["title"])[:21]
        s.note = str(d.get("note", ""))[:25]
        s.branch = str(d.get("branch", ""))[:20]
        try:
            s.ctx = max(0, min(100, int(str(d.get("ctx") or "0"))))
        except Exception:
            s.ctx = 0
        if "state" in d:
            st = STATE_NAMES.get(str(d["state"]), S_IDLE)
            if st != s.state:
                roll_day()
                if s.state == S_THINKING:
                    stats["think_ms"] += millis() - s.changed
                if st == S_DONE:
                    stats["done"] += 1
                s.changed = millis()
            s.state = st
            if st in (S_WAITING, S_DONE):
                cur = i
                auto_cycle = True
                last_cycle = millis()


def live_count():
    return sum(1 for s in ses if s.used)


def slides():
    lst = [i for i in range(MAX_S) if ses[i].used]
    if not lst:
        return [-1, -2] if plan_rows else [-1]
    if all(ses[i].state == S_DONE for i in lst):
        lst.append(-1)  # ambient slide joins the rotation once everything is done
    if plan_rows:
        lst.append(-2)  # plan-usage rings, always reachable by swipe
    return lst


def peek_slide(direction=1):
    lst = slides()
    if cur not in lst:
        return lst[0]
    return lst[(lst.index(cur) + direction) % len(lst)]


# ---------- http ----------
class Handler(BaseHTTPRequestHandler):
    def do_POST(self):
        n = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(n).decode("utf-8", "replace")
        if self.path == "/status":
            apply_payload(body)
            self._reply(200, '{"ok":true}', "application/json")
        elif self.path == "/plan":  # push plan usage (same shape as the API reply)
            try:
                rows = norm_plan(json.loads(body))
            except Exception:
                rows = []
            if rows:
                with lock:
                    plan_rows[:] = rows
            self._reply(200, '{"ok":%s}' % ("true" if rows else "false"),
                        "application/json")
        else:
            self._reply(404, "not found")

    def do_GET(self):
        if self.path == "/health":
            self._reply(200, "ok")
        elif self.path == "/sessions":  # emulator-only debug view of the cards
            names = ["idle", "thinking", "waiting", "done"]
            with lock:
                out = [{"id": s.id, "title": s.title, "state": names[s.state],
                        "note": s.note, "branch": s.branch, "ctx": s.ctx,
                        "age_s": int((millis() - s.changed) / 1000)}
                       for s in ses if s.used]
            self._reply(200, json.dumps(out), "application/json")
        elif self.path == "/plan":
            with lock:
                out = plan_rows[:]
            self._reply(200, json.dumps(out), "application/json")
        else:
            self._reply(404, "not found")

    def _reply(self, code, body, ctype="text/plain"):
        data = body.encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *a):  # quiet, like the real ring
        pass


# ---------- drawing ----------
class RingUI:
    def __init__(self, root, scale, url, widget=True, topmost=True):
        self.S = scale
        self.url = url
        self.boot_until = millis() + 1800
        self.root = root
        self._move = None
        root.title("Claude Ring — emulator")
        root.configure(bg="#181820")
        root.resizable(False, False)
        self.cv = tk.Canvas(root, bg="#181820", highlightthickness=0)
        self.cv.pack()
        self.cv.bind("<ButtonPress-1>", self.press)
        self.cv.bind("<B1-Motion>", self.motion)
        self.cv.bind("<ButtonRelease-1>", self.release)
        self.cv.bind("<MouseWheel>", self.wheel)  # scroll over the face to resize
        # TFT_eSPI font 4 (~26px) and font 2 (~16px), scaled; negative = pixels
        self.f4 = tkfont.Font(family="Segoe UI", size=-20, weight="bold")
        self.f2 = tkfont.Font(family="Segoe UI", size=-12)
        self.fm4 = tkfont.Font(family="Consolas", size=-18, weight="bold")
        self.fm2 = tkfont.Font(family="Consolas", size=-11)
        px = self._apply_scale()
        if widget:
            # frameless desk widget: the bezel color turns transparent and
            # click-through, leaving just the round face floating on screen
            try:
                root.overrideredirect(True)
                root.wm_attributes("-transparentcolor", "#181820")
                if topmost:
                    root.wm_attributes("-topmost", True)
            except Exception:
                pass  # transparentcolor is Windows-only; stay a normal window
            saved = load_settings()
            if "x" in saved and "y" in saved:
                root.geometry("%dx%d+%d+%d" % (px, px, int(saved["x"]), int(saved["y"])))
            else:
                sw, sh = root.winfo_screenwidth(), root.winfo_screenheight()
                root.geometry("%dx%d+%d+%d" % (px, px, sw - px - 48, sh - px - 120))
            root.bind("<ButtonPress-3>", self.move_start)
            root.bind("<B3-Motion>", self.move_window)
            root.bind("<ButtonRelease-3>", lambda _e: self.persist())
            root.bind("<Double-Button-3>", self.close)
        # carousel state
        self.anim = None
        self.drag = None
        self.halo = None
        # idle animation state
        self.glitch_until = 0.0
        self.next_glitch = millis() + 2000
        self.status_msg = IDLE_MSGS[0]
        self.status_next = 0.0

    def _apply_scale(self):
        px = int(round((240 + 2 * PAD) * self.S))
        self.cv.config(width=px, height=px)
        self.f4.config(size=int(-20 * self.S))
        self.f2.config(size=int(-12 * self.S))
        self.fm4.config(size=int(-18 * self.S))
        self.fm2.config(size=int(-11 * self.S))
        return px

    # scroll wheel = live resize, anchored on the face's center
    def wheel(self, ev):
        s = max(0.75, min(4.0,
                          round((self.S + (0.25 if ev.delta > 0 else -0.25)) * 4) / 4))
        if s == self.S:
            return
        old_px = int(round((240 + 2 * PAD) * self.S))
        cx = self.root.winfo_x() + old_px // 2
        cy = self.root.winfo_y() + old_px // 2
        self.S = s
        px = self._apply_scale()
        self.root.geometry("%dx%d+%d+%d" % (px, px, cx - px // 2, cy - px // 2))
        self.persist()

    def persist(self):
        save_settings({"scale": self.S,
                       "x": self.root.winfo_x(), "y": self.root.winfo_y()})

    def close(self, _ev=None):
        self.persist()
        self.root.destroy()

    # widget mode: right-drag moves the ring, double-right-click closes it
    def move_start(self, ev):
        self._move = (ev.x_root - self.root.winfo_x(), ev.y_root - self.root.winfo_y())

    def move_window(self, ev):
        if self._move:
            self.root.geometry("+%d+%d" % (ev.x_root - self._move[0],
                                           ev.y_root - self._move[1]))

    # mouse = touch screen: tap cycles, drag swipes like a carousel
    def press(self, ev):
        self.drag = {"x0": ev.x, "dx": 0.0}

    def motion(self, ev):
        if self.drag:
            self.drag["dx"] = (ev.x - self.drag["x0"]) / self.S

    def release(self, _ev):
        global cur, auto_cycle, last_touch, last_cycle
        if not self.drag:
            return
        dx = self.drag["dx"]
        self.drag = None
        now = millis()
        with lock:
            if abs(dx) > 40:                      # swipe: left = next, right = prev
                auto_cycle = False
                last_touch = last_cycle = now
                d = 1 if dx < 0 else -1
                tgt = peek_slide(d)
                if tgt != cur:
                    self.anim = {"kind": "slide", "out": cur, "in": tgt, "dir": d,
                                 "p0": min(1.0, abs(dx) / 240.0), "start": now}
                    cur = tgt
                else:
                    self.anim = {"kind": "snap", "ox0": dx, "start": now}
            elif abs(dx) > 4:                     # short drag: settle back
                self.anim = {"kind": "snap", "ox0": dx, "start": now}
            else:                                 # tap: next slide
                if now - last_touch <= 350:
                    return
                auto_cycle = False
                last_touch = last_cycle = now
                tgt = peek_slide(1)
                if tgt != cur:
                    self.anim = {"kind": "slide", "out": cur, "in": tgt, "dir": 1,
                                 "p0": 0.0, "start": now}
                    cur = tgt

    def c(self, v):  # firmware coordinate -> canvas px (adds transparent margin)
        return (v + PAD) * self.S

    def dot(self, x, y, r, fill):
        self.cv.create_oval(self.c(x - r), self.c(y - r), self.c(x + r), self.c(y + r),
                            fill=fill, outline="")

    def ring(self, cx, radius_outer, width, color):
        # firmware draws circles at radii (outer-width+1 .. outer); one thick oval matches
        mid = radius_outer - (width - 1) / 2
        self.cv.create_oval(self.c(cx - mid), self.c(120 - mid),
                            self.c(cx + mid), self.c(120 + mid),
                            outline=color, width=width * self.S)

    def mask(self):
        # cover everything outside the round face so sliding cards stay "inside the glass"
        m = 270
        self.cv.create_oval(self.c(120 - m), self.c(120 - m),
                            self.c(120 + m), self.c(120 + m),
                            outline="#181820", width=300 * self.S)

    def text(self, x, y, s, color, font):
        self.cv.create_text(self.c(x), self.c(y), text=s, fill=color, font=font)

    def arc(self, cx, radius, width, color, start, extent):
        self.cv.create_arc(self.c(cx - radius), self.c(120 - radius),
                           self.c(cx + radius), self.c(120 + radius),
                           start=start % 360.0, extent=extent, style=tk.ARC,
                           outline=color, width=width * self.S)

    def render_idle(self, now, cx=120):
        # sweeping scanline band drifting down the face
        sy = (now / 9.0) % 264.0 - 12.0
        for dy in (0.0, 2.5, 5.0):
            y = sy + dy
            if 2 < y < 238:
                half = math.sqrt(max(0.0, 120.0 ** 2 - (y - 120.0) ** 2)) - 2
                self.cv.create_line(self.c(cx - half), self.c(y),
                                    self.c(cx + half), self.c(y),
                                    fill="#0a2e38", width=self.S)

        # counter-rotating neon arcs
        self.arc(cx, 112, 5, NEON_C, now / 18.0, 70)
        self.arc(cx, 112, 5, NEON_C, now / 18.0 + 180, 70)
        self.arc(cx, 103, 3, NEON_M, -now / 11.0, 40)
        self.arc(cx, 103, 3, NEON_M, -now / 11.0 + 180, 40)
        self.arc(cx, 95, 2, NEON_P, now / 7.0, 120)

        # comet riding the outer ring, trail fading behind it
        base = now / 6.0
        for k, col in enumerate(COMET_TRAIL):
            t = math.radians(base - k * 5)
            self.dot(cx + math.cos(t) * 112, 120 + math.sin(t) * 112,
                     max(1.2, 3 - k * 0.4), col)

        # glitching title with RGB-split ghosts
        if now >= self.next_glitch:
            self.glitch_until = now + random.uniform(100, 240)
            self.next_glitch = now + random.uniform(1600, 4200)
        txt = "NO SESSIONS" if live_count() == 0 else "ALL DONE"
        if now < self.glitch_until:
            txt = "".join(c if random.random() > 0.22 else random.choice(GLITCH_CHARS)
                          for c in txt)
            self.text(cx + 2, 111, txt, NEON_M, self.fm4)
            self.text(cx - 2, 113, txt, NEON_C, self.fm4)
        self.text(cx, 112, txt, "#e8f6ff", self.fm4)

        # clock above the title
        self.text(cx, 46, time.strftime("%H:%M"), dim(CORONA_RIM, 0.9), self.fm4)

        # rotating status line + today's tally
        if now >= self.status_next:
            self.status_next = now + random.uniform(2200, 3600)
            self.status_msg = random.choice(IDLE_MSGS)
        self.text(cx, 140, self.status_msg, NEON_G, self.fm2)

        roll_day()
        mins = int(stats["think_ms"] / 60000)
        tally = "%d done · %dh %02dm thinking" % (stats["done"], mins // 60, mins % 60)
        self.text(cx, 158, tally, "#1f7f8f", self.fm2)

        self.text(cx, 184, self.url, "#3c4854", self.fm2)

    def render(self):
        self.cv.delete("all")
        now = millis()

        # round face on the bezel background
        self.dot(120, 120, 120, "#000000")

        if now < self.boot_until:  # boot splash, like the device
            self.text(120, 110, "ready", "#ffffff", self.f4)
            self.text(120, 140, self.url, "#7882ff", self.f2)
            return

        self.halo = None
        with lock:
            self.draw_active(now)
            self.draw_dots()

        self.mask()
        if self.halo:
            self.draw_halo(now)
        # link indicator (always up — the server lives in-process)
        self.dot(120, 26, 3, "#3c5a46")

    def draw_active(self, now):
        a = self.anim
        if a and a["kind"] == "slide":
            p = a["p0"] + (1 - a["p0"]) * min(1.0, (now - a["start"]) / SLIDE_MS)
            if p >= 1.0:
                self.anim = None
                self.draw_slide(cur, now, 0)
                return
            e = 1 - (1 - p) ** 3
            self.draw_slide(a["out"], now, -a["dir"] * 240 * e)
            self.draw_slide(a["in"], now, a["dir"] * 240 * (1 - e))
        elif a and a["kind"] == "snap":
            p = min(1.0, (now - a["start"]) / SNAP_MS)
            ox = a["ox0"] * (1 - p * (2 - p))
            if p >= 1.0:
                self.anim = None
                ox = 0
            self.draw_slide(cur, now, ox)
        elif self.drag and abs(self.drag["dx"]) > 2:
            dx = max(-240.0, min(240.0, self.drag["dx"]))
            self.draw_slide(cur, now, dx)
            nb = peek_slide(1 if dx < 0 else -1)
            if nb != cur:
                self.draw_slide(nb, now, dx + (240 if dx < 0 else -240))
        else:
            self.draw_slide(cur, now, 0)

    def draw_slide(self, idx, now, ox):
        # a slide is a session card, (-1) the ambient screen, or (-2) plan usage
        if idx == -1:
            self.render_idle(now, 120 + ox)
        elif idx == -2:
            self.render_usage(now, 120 + ox)
        elif ses[idx].used:
            self.draw_card(ses[idx], now, ox)

    def render_usage(self, now, cx=120):
        # nested rings, one per plan limit, filling clockwise from 12 o'clock
        rows = plan_rows[:3]
        if not rows:
            self.text(cx, 112, "no plan data", "#5a5a64", self.fm4)
            return
        radii = (110, 96, 82)
        colors = (NEON_C, NEON_M, NEON_G)
        self.text(cx, 62, "PLAN USAGE", "#e8f6ff", self.fm2)
        for row, r, col in zip(rows, radii, colors):
            self.arc(cx, r, 6, mix(col, "#000000", 0.82), 0, 359.9)
            if row["pct"] > 0:
                self.arc(cx, r, 6, col, 90.0, -3.6 * min(100, row["pct"]))
        y = 98
        for row, col in zip(rows, colors):
            self.text(cx, y, "%s %d%%" % (row["label"], row["pct"]), col, self.fm2)
            y += 18
        k = int(now / 3000) % len(rows)
        self.text(cx, y + 8, self.reset_txt(rows[k]), "#9696a0", self.fm2)

    @staticmethod
    def reset_txt(row):
        if not row.get("reset"):
            return ""
        d = row["reset"] - time.time()
        if d <= 0:
            return row["label"] + " resets soon"
        if d < 86400:
            return "%s resets in %dh %02dm" % (row["label"], d // 3600, (d % 3600) // 60)
        return row["label"] + " resets " + time.strftime("%a %H:%M",
                                                         time.localtime(row["reset"]))

    def draw_card(self, s, now, ox):
        col = COLORS[s.state]
        f = 1.0
        if s.state == S_DONE:
            rem = DONE_TTL_MS - (now - s.changed)
            f = max(0.0, min(1.0, rem / DONE_FADE_MS))
            col = dim(col, f)
        cx = 120 + ox

        if s.state == S_THINKING:
            self.draw_corona(cx, now, ox == 0)
        elif s.state == S_DONE:
            self.draw_done_ring(cx, now, f, ox == 0)
        else:
            self.ring(cx, 118, 8, col)

        # NEEDS YOU: flash the whole ring
        if s.state == S_WAITING and int(now / 400) % 2 == 0:
            self.ring(cx, 118, 16, col)

        self.text(cx, 72, LABELS[s.state], col, self.f4)
        self.text(cx, 112, s.title, dim("#ffffff", f), self.f4)
        if s.note:
            self.text(cx, 142, s.note, dim("#9696a0", f), self.f2)

        secs = int((now - s.changed) / 1000)
        age = f"{secs}s" if secs < 60 else f"{secs // 60}m"
        self.text(cx, 166, age, dim("#9696a0", f), self.f2)

        if s.branch:
            self.text(cx, 187, s.branch, dim("#6b7f8c", f), self.fm2)

        # context-window gauge: thin arc filling clockwise from 12 o'clock
        if s.ctx > 0:
            cc = "#ff4d4d" if s.ctx >= 85 else ("#ffa528" if s.ctx >= 60 else "#3fd0c9")
            cc = dim(cc, f)
            self.arc(cx, 97, 3, dim("#26262e", f), 0, 359.9)
            self.arc(cx, 97, 3, cc, 90.0, -3.6 * s.ctx)
            self.text(cx, 48, f"CTX {s.ctx}%", cc, self.fm2)

    def draw_corona(self, cx, now, centered):
        # eclipse-style loading glow: black disc, breathing luminous rim,
        # a bright flare orbiting the edge
        breath = 0.8 + 0.2 * math.sin(now / 900.0)
        for i in range(12, 0, -1):
            g = 1 - i / 12.0
            self.ring(cx, 118 - i, 2, dim(mix("#000000", CORONA_MID, g * g), breath))
        self.ring(cx, 118, 3, dim(CORONA_RIM, breath))

        th = (now / 7.0) % 360.0
        for dg in range(-26, 27, 2):
            g = 1 - abs(dg) / 26.0
            t = math.radians(th + dg)
            self.dot(cx + math.cos(t) * 113, 120 + math.sin(t) * 113,
                     3 if g > 0.6 else 2, mix(CORONA_MID, "#ffffff", g * g))
        if centered:
            self.halo = ("thinking", th, breath)

    def draw_done_ring(self, cx, now, f, centered):
        # breathing green glow instead of a flat ring; f is the fade-out factor
        breath = 0.72 + 0.28 * math.sin(now / 700.0)
        glow = f * breath
        for i in range(10, 0, -1):
            g = 1 - i / 10.0
            self.ring(cx, 118 - i, 2, dim(mix("#000000", "#2fbf6f", g * g), glow))
        self.ring(cx, 118, 3 + int(2 * breath), dim("#7dffb5", glow))
        if centered:
            self.halo = ("done", glow)

    def draw_halo(self, now):
        # drawn after the bezel mask so the glow bleeds past the glass edge
        if self.halo[0] == "thinking":
            _, th, breath = self.halo
            # the glow itself orbits with the flare — tight, steep falloff
            for i in range(1, 7):
                t = i / 6.0
                ext = 130 * (1 - t) + 26
                col = mix(dim(CORONA_MID, breath), "#181820", t ** 0.5)
                self.arc(120, 118 + i * 1.2, 3, col, -th - ext / 2, ext)
        else:
            _, glow = self.halo
            # done: even green glow hugging the rim
            for i in range(1, 6):
                t = i / 5.0
                self.ring(120, 118 + i * 1.2, 2,
                          mix(dim("#2fbf6f", glow), "#181820", t ** 0.5))

    def draw_dots(self):
        lst = slides()
        if len(lst) <= 1:
            return
        for k, idx in enumerate(lst):
            x = 120 - (len(lst) - 1) * 7 + k * 14
            if idx == cur:
                self.dot(x, 205, 4, "#ffffff")
            else:
                self.dot(x, 205, 2, "#50505a")


def tick(root, ui):
    global auto_cycle, last_cycle, cur
    now = millis()
    with lock:
        # done cards fade out after a few minutes (emulator only)
        for s in ses:
            if s.used and s.state == S_DONE and now - s.changed > DONE_TTL_MS:
                s.used = False
        if cur not in slides():
            cur = slides()[0]
        if not auto_cycle and now - last_touch > 15000:
            auto_cycle = True
        if auto_cycle and now - last_cycle > 4000:
            if cur < 0 or ses[cur].state != S_WAITING:
                t = peek_slide(1)
                # don't auto-rotate onto the plan rings while sessions are busy
                busy = any(s.used and s.state != S_DONE for s in ses)
                if t == -2 and busy:
                    lst = slides()
                    t = lst[(lst.index(t) + 1) % len(lst)]
                if t != cur:
                    ui.anim = {"kind": "slide", "out": cur, "in": t, "dir": 1,
                               "p0": 0.0, "start": now}
                    cur = t
            last_cycle = now
    ui.render()
    root.after(33, tick, root, ui)


# ---------- demo (same script as ring_bridge.py --demo) ----------
def demo(port):
    import urllib.request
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
    time.sleep(2.5)  # let the splash pass
    for payload, wait in seq:
        try:
            req = urllib.request.Request(
                f"http://127.0.0.1:{port}/status",
                data=json.dumps(payload).encode(),
                headers={"Content-Type": "application/json"}, method="POST")
            urllib.request.urlopen(req, timeout=2).read()
        except Exception:
            pass
        time.sleep(wait)


def main():
    ap = argparse.ArgumentParser(description="Claude status ring emulator")
    ap.add_argument("--port", type=int, default=8787)
    ap.add_argument("--scale", type=float, default=None,
                    help="face scale 0.75-4 (default: last used size)")
    ap.add_argument("--demo", action="store_true", help="play the demo session loop")
    ap.add_argument("--window", action="store_true",
                    help="classic framed opaque window instead of the desk widget")
    ap.add_argument("--no-top", action="store_true",
                    help="widget mode: don't keep the ring above other windows")
    args = ap.parse_args()

    server = ThreadingHTTPServer(("0.0.0.0", args.port), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    threading.Thread(target=plan_poller, daemon=True).start()

    url = f"http://localhost:{args.port}"
    print(f"ring emulator listening on {url}")
    print(f'  export CLAUDE_RING_URL={url}/status')
    print(f'  $env:CLAUDE_RING_URL = "{url}/status"   (PowerShell)')

    if args.demo:
        threading.Thread(target=demo, args=(args.port,), daemon=True).start()

    scale = args.scale if args.scale else load_settings().get("scale", 1.0)
    scale = max(0.75, min(4.0, float(scale)))
    root = tk.Tk()
    ui = RingUI(root, scale, url,
                widget=not args.window, topmost=not args.no_top)
    tick(root, ui)
    root.mainloop()


if __name__ == "__main__":
    main()
