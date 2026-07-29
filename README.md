# Claude Ring

A round desk widget (and optional ESP32-S3 hardware ring) that shows what
your Claude Code sessions are doing, live: a glowing cyan corona while a
session thinks, an amber flash when one needs you, a breathing green glow
when it's done.

```
 ┌─────────────┐   hook fires    ┌──────────────┐   HTTP POST    ┌──────────────┐
 │ Claude Code │ ──────────────► │ring_bridge.py│ ─────────────► │ XIAO ESP32-S3│
 │  session(s) │   hook JSON     │ (stdlib only)│ /status  json  │ or emulator  │
 └─────────────┘                 └──────────────┘   over WiFi    └──────────────┘

   UserPromptSubmit → thinking     glowing cyan corona, orbiting flare
   Notification     → waiting      AMBER, whole ring flashes
   Stop             → done         breathing green glow, fades out after 3 min
   SessionEnd       → gone         card removed
```

Each card shows the session's real title, what you asked it (while thinking),
how long the turn took (when done), the git branch, a context-window gauge,
and how long it's been in that state. Up to 8 concurrent sessions,
carousel-style. No dependencies beyond Python's standard library.

## Quick start (Windows)
1. Install Python 3.10+ from python.org (check "Add python.exe to PATH").
2. Clone and run the setup:
   ```bash
   git clone https://github.com/Mat-V-Garcia/claude-ring.git
   cd claude-ring
   python setup_windows.py
   ```
   This wires the Claude Code hooks, sets `CLAUDE_RING_URL`, and creates
   "Claude Ring" shortcuts on the Desktop and Start Menu (backing up your
   `~/.claude/settings.json` first).
3. Launch the **Claude Ring** shortcut.
4. Restart any running Claude Code sessions — hooks load at session start.
   Your sessions appear on the ring the next time you send them a prompt.

## Emulator
`ring_emulator.py` is a software twin of the hardware ring (stdlib only —
tkinter + http.server). Same API, so the hooks and bridge work against either.

```bash
python ring_emulator.py    # --demo / --port 8787 / --scale 0.75-4 / --window / --no-top
```

By default it runs as a frameless, always-on-top desk widget (Windows): the
square bezel is transparent and click-through, so just the round face floats
on screen, glow spilling past the glass. Controls:
- **left tap** — next card · **left drag** — swipe the carousel
- **scroll wheel** — resize the face live (0.75×–4×)
- **right drag** — move the widget · **double right-click** — close it
- size and position persist in `ring_settings.json`; `--window` gives a
  classic framed window

Drop a copy of the shortcut in `shell:startup` to launch it at login.

Emulator extras the hardware doesn't have (yet):
- animated carousel slide between cards
- cyberpunk ambient screen — glitch title, neon arcs, comet, scanline, clock,
  and today's "N done · Xh Ym thinking" tally; joins the rotation when all
  sessions are done ("ALL DONE") or none exist ("NO SESSIONS")
- PLAN USAGE slide with nested account-limit rings (see below)
- `GET /sessions` and `GET /plan` — debug dumps as JSON

## Hooks (what setup_windows.py wires)
Four **async** hooks in `~/.claude/settings.json` drive the ring — async so a
dead ring can never slow a session down. Exec form avoids shell-quoting
issues (paths are filled in automatically by the setup script):

```json
"env": { "CLAUDE_RING_URL": "http://localhost:8787/status" },
"hooks": {
  "UserPromptSubmit": [{ "hooks": [{ "type": "command",
    "command": "C:\\path\\to\\python.exe",
    "args": ["C:\\path\\to\\claude-ring\\bridge_wifi_ring_bridge.py", "thinking"],
    "timeout": 5, "async": true }] }],
  "Notification":  [ /* same, arg "waiting" */ ],
  "Stop":          [ /* same, arg "done"    */ ],
  "SessionEnd":    [ /* same, arg "gone"    */ ]
}
```

`CLAUDE_RING_URL` is a comma-separated list — the bridge fans every update
out to all targets, so the emulator and a hardware ring stay in sync with
no config change when the device comes online. Hooks load at session start —
restart running sessions after wiring. Any machine on the LAN can push;
every session appears as its own card.

## Bridge
`bridge_wifi_ring_bridge.py` turns hook JSON (stdin) into card updates.
No dependencies. What it fills in automatically:
- **title** — the session's real name, looked up in the Claude desktop app's
  session store by `cliSessionId` (head-reads only, cached in %TEMP%; falls
  back to the cwd folder name for CLI-only sessions)
- **note** — prompt snippet while thinking · notification message while
  waiting · "took 4m 12s" when done (turn start times stashed in %TEMP%)
- **branch** — from `.git/HEAD`, worktree pointer files handled
- **ctx** — context-window fullness %, from the last main-thread usage
  record in the session transcript (window defaults to 200k tokens;
  override with `CLAUDE_RING_CTX_WINDOW`)

Manual tests:
```bash
python bridge_wifi_ring_bridge.py --ping     # find the ring
python bridge_wifi_ring_bridge.py --demo     # fake sessions on screen
echo '{}' | python bridge_wifi_ring_bridge.py waiting --id test --title inbox
```

## API
```
POST /status   {"id":"a1","title":"pray-serve","state":"thinking",
                "note":"add a handoff sheet…","branch":"main","ctx":"42"}
               {"id":"a1","state":"gone"}
GET  /health   -> ok
GET  /sessions -> current cards as JSON       (emulator only)
POST /plan     -> push plan-usage limits      (emulator only)
GET  /plan     -> current plan rows as JSON   (emulator only)
```
`state` ∈ `thinking | waiting | done | gone`. `ctx` is a string ("0"–"100")
so the firmware's dependency-free JSON parser can read it. Cards render on a
240×240 round face: state label, title, note, age, branch, and a thin
context gauge arc that fills clockwise (teal → amber → red).

## Plan usage rings
The PLAN USAGE slide shows account limits as three nested rings — 5-hour
session (outer, cyan), weekly all-models (magenta), weekly per-model (green,
labeled from the API) — filling clockwise from 12 o'clock, with reset
countdowns cycling underneath. Data sources, first hit wins:

1. **`~/.claude/.credentials.json`** — run `claude auth login --claudeai`
   once (standalone CLI login, separate from the desktop app's auth). The
   emulator auto-refreshes the token before it expires and persists the
   rotation, so this is set-and-forget. This is the only token type the
   usage API accepts — `claude setup-token` tokens are inference-scoped
   and get **403** from `api.anthropic.com/api/oauth/usage`.
2. `CLAUDE_RING_OAUTH_TOKEN` / `CLAUDE_CODE_OAUTH_TOKEN` env vars (tried,
   same scope caveat).
3. `POST /plan` — anything can push rows (same JSON shape as the usage API).
4. `plan.json` next to the script — offline fallback / manual numbers.

Live data refreshes every 5 minutes. The slide never auto-rotates in while
any session is thinking or waiting — it's always one swipe away.

## Hardware (optional): XIAO ESP32-S3 + Round Display
1. Arduino IDE → Boards Manager → **esp32 (Espressif)** → select **XIAO_ESP32S3**.
2. Tools: **PSRAM = OPI PSRAM**, **USB CDC On Boot = Enabled**.
3. Library Manager → **Seeed_GFX** (not in the library index — clone
   https://github.com/Seeed-Studio/Seeed_GFX into your Arduino libraries
   folder). No NeoPixel library needed — the S3 has no onboard RGB.
4. Copy `secrets.h.example` to `secrets.h` and fill in your WiFi (up to
   three networks — the ring joins the strongest one it knows).
   `driver.h` (`BOARD_SCREEN_COMBO 501`) must stay next to the sketch.
5. Open `claude_status_ring_s3.ino` and upload. The boot screen (and USB
   serial) shows the IP — note it in case mDNS misbehaves.
6. Add `http://claude-ring.local/status` to `CLAUDE_RING_URL`
   (comma-separated) and re-run `setup_windows.py`.

## Notes
- Done cards linger 3 minutes, breathe dimmer over the last 20 s, then free
  their slot (firmware and emulator). `waiting` cards never expire.
- Alert is visual only (ring flash) — the S3 has no onboard RGB LED. For a
  light you can see with the screen facing away, add a NeoPixel on **D0**.
- Small dot at the top of the screen: red when the device loses WiFi
  (auto-reconnects); always green on the emulator.
- Hooks are async and the bridge caps its POST at 1 s with all failures
  swallowed — an unplugged ring can't slow you down.
- The clock, daily tally, and plan rings are emulator-only for now; the
  firmware would need an NTP fetch and a `/plan` push to match.
- The ring shows sessions from machines on the same network it's on.
- Powering the device from a USB brick rather than the laptop is the whole
  point — do that.
