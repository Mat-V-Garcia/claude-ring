// claude_status_ring_s3.ino
// Seeed XIAO ESP32-S3 + Seeed Round Display for XIAO (GC9A01, 240x240)
//
// Same status ring, but network-fed: the host POSTs JSON to this device
// instead of writing to a USB serial port. Display can live anywhere on
// your desk and survives the laptop sleeping or unplugging.
//
// Libraries: Seeed_GFX  (Library Manager)
// Board: esp32 by Espressif -> "XIAO_ESP32S3"
//   Tools > PSRAM: "OPI PSRAM"   Tools > USB CDC On Boot: Enabled
//
// Endpoints:
//   POST /status   body: {"id":"a1","title":"pray-serve","state":"thinking"}
//                        {"id":"a1","state":"waiting","note":"approve edit?"}
//                        {"id":"a1","state":"gone"}
//   GET  /health   -> ok
// Reachable at http://claude-ring.local/  (mDNS) or the IP shown on boot.

// network headers must come before TFT_eSPI: the display lib defines
// FS_NO_GLOBALS, which breaks WebServer.h if it is included first
#include <WiFi.h>
#include <WiFiMulti.h>
#include <WebServer.h>
#include <ESPmDNS.h>
#include "driver.h"
#include <TFT_eSPI.h>
#include "secrets.h"

TFT_eSPI tft = TFT_eSPI();
TFT_eSprite fb = TFT_eSprite(&tft);
WebServer server(80);
WiFiMulti wifiMulti;

// ---------- state ----------
enum State { S_IDLE = 0, S_THINKING, S_WAITING, S_DONE };

struct Session {
  char id[24];
  char title[22];
  char note[26];
  char branch[22];
  char ctx[6];
  State state;
  uint32_t changed;
  bool used;
};

const int MAX_S = 8;
const uint32_t DONE_TTL_MS  = 180000;  // done cards linger 3 minutes, then go away
const uint32_t DONE_FADE_MS = 20000;   // dimming window at the end of the TTL
Session ses[MAX_S];
int cur = 0;
uint32_t lastTouch = 0, lastDraw = 0, lastCycle = 0;
bool autoCycle = true;
bool online = false;

uint16_t colFor(State s) {
  switch (s) {
    case S_THINKING: return tft.color565(110, 200, 245);  // cyan, matches the corona
    case S_WAITING:  return tft.color565(255, 165,  40);
    case S_DONE:     return tft.color565( 70, 220, 130);
    default:         return tft.color565( 90,  90, 100);
  }
}
const char* labelFor(State s) {
  switch (s) {
    case S_THINKING: return "THINKING";
    case S_WAITING:  return "NEEDS YOU";
    case S_DONE:     return "DONE";
    default:         return "IDLE";
  }
}

uint16_t fade565(uint16_t c, float f) {
  uint8_t r = (c >> 11) & 0x1F, g = (c >> 5) & 0x3F, b = c & 0x1F;
  return ((uint16_t)(r * f) << 11) | ((uint16_t)(g * f) << 5) | (uint16_t)(b * f);
}

// ---------- tiny JSON field grab (no library needed) ----------
bool field(const char* src, const char* key, char* out, size_t n) {
  char pat[24];
  snprintf(pat, sizeof(pat), "\"%s\"", key);
  const char* p = strstr(src, pat);
  if (!p) return false;
  p = strchr(p + strlen(pat), ':');
  if (!p) return false;
  p = strchr(p, '"');
  if (!p) return false;
  p++;
  size_t i = 0;
  while (*p && *p != '"' && i < n - 1) out[i++] = *p++;
  out[i] = 0;
  return true;
}

State parseState(const char* v) {
  if (!strcmp(v, "thinking")) return S_THINKING;
  if (!strcmp(v, "waiting"))  return S_WAITING;
  if (!strcmp(v, "done"))     return S_DONE;
  return S_IDLE;
}

int findOrMake(const char* id) {
  for (int i = 0; i < MAX_S; i++) if (ses[i].used && !strcmp(ses[i].id, id)) return i;
  for (int i = 0; i < MAX_S; i++) if (!ses[i].used) {
    memset(&ses[i], 0, sizeof(Session));
    strncpy(ses[i].id, id, sizeof(ses[i].id) - 1);
    strncpy(ses[i].title, id, sizeof(ses[i].title) - 1);
    ses[i].used = true;
    ses[i].changed = millis();
    return i;
  }
  return -1;
}

void applyPayload(const char* body) {
  char id[24], buf[32];
  if (!field(body, "id", id, sizeof(id))) return;

  if (field(body, "state", buf, sizeof(buf)) && !strcmp(buf, "gone")) {
    for (int i = 0; i < MAX_S; i++)
      if (ses[i].used && !strcmp(ses[i].id, id)) ses[i].used = false;
    return;
  }

  int i = findOrMake(id);
  if (i < 0) return;
  if (field(body, "title", buf, sizeof(buf))) strncpy(ses[i].title, buf, sizeof(ses[i].title) - 1);
  if (field(body, "note",  buf, sizeof(buf))) strncpy(ses[i].note,  buf, sizeof(ses[i].note) - 1);
  else ses[i].note[0] = 0;
  if (field(body, "branch", buf, sizeof(buf))) strncpy(ses[i].branch, buf, sizeof(ses[i].branch) - 1);
  else ses[i].branch[0] = 0;
  if (field(body, "ctx", buf, sizeof(buf))) strncpy(ses[i].ctx, buf, sizeof(ses[i].ctx) - 1);
  else ses[i].ctx[0] = 0;
  if (field(body, "state", buf, sizeof(buf))) {
    State s = parseState(buf);
    if (s != ses[i].state) ses[i].changed = millis();
    ses[i].state = s;
    if (s == S_WAITING || s == S_DONE) { cur = i; autoCycle = true; lastCycle = millis(); }
  }
}

// ---------- drawing ----------
int liveCount() { int n = 0; for (int i = 0; i < MAX_S; i++) if (ses[i].used) n++; return n; }

void nextLive() {
  for (int k = 1; k <= MAX_S; k++) {
    int i = (cur + k) % MAX_S;
    if (ses[i].used) { cur = i; return; }
  }
}

void drawDots(int n) {
  if (n <= 1) return;
  int shown = 0;
  for (int i = 0; i < MAX_S; i++) {
    if (!ses[i].used) continue;
    int x = 120 - (n - 1) * 7 + shown * 14;
    fb.fillCircle(x, 205, (i == cur) ? 4 : 2,
                  (i == cur) ? TFT_WHITE : tft.color565(80, 80, 90));
    shown++;
  }
}

void render() {
  fb.fillSprite(TFT_BLACK);
  fb.setTextDatum(MC_DATUM);

  // link indicator: small dot at top, red if WiFi dropped
  fb.fillCircle(120, 26, 3, online ? tft.color565(60, 90, 70) : tft.color565(200, 50, 50));

  int n = liveCount();
  if (!ses[cur].used || n == 0) {
    fb.setTextColor(tft.color565(90, 90, 100));
    fb.drawString("no sessions", 120, 112, 4);
    fb.setTextColor(tft.color565(60, 60, 70));
    fb.drawString(online ? WiFi.localIP().toString().c_str() : "wifi...", 120, 142, 2);
    fb.pushSprite(0, 0);
    return;
  }

  Session& s = ses[cur];
  uint16_t c = colFor(s.state);

  // done cards dim toward black over the last DONE_FADE_MS of their life
  float f = 1.0f;
  if (s.state == S_DONE) {
    uint32_t aged = millis() - s.changed;
    if (aged >= DONE_TTL_MS)                         f = 0.0f;
    else if (DONE_TTL_MS - aged < DONE_FADE_MS)      f = (float)(DONE_TTL_MS - aged) / DONE_FADE_MS;
    c = fade565(c, f);
  }

  if (s.state == S_THINKING) {
    // eclipse-style loading glow: rim fades into the face, bright flare orbits
    float breath = 0.80f + 0.20f * sin(millis() / 900.0);
    for (int i = 12; i >= 1; i--) {
      float g = 1.0f - i / 12.0f;
      fb.drawCircle(120, 120, 118 - i, fade565(tft.color565(56, 196, 242), g * g * breath));
    }
    fb.drawCircle(120, 120, 118, fade565(tft.color565(201, 242, 255), breath));
    fb.drawCircle(120, 120, 117, fade565(tft.color565(201, 242, 255), breath));

    float a = fmod(millis() / 7.0, 360.0);
    for (float d = -26; d <= 26; d += 2) {
      float g = 1.0f - fabs(d) / 26.0f;
      float t = (a + d) * DEG_TO_RAD;
      uint16_t cc = fade565(tft.color565(56 + 199 * g * g, 196 + 59 * g * g, 242 + 13 * g * g), 0.35f + 0.65f * g);
      fb.fillCircle(120 + cos(t) * 113, 120 + sin(t) * 113, g > 0.6f ? 3 : 2, cc);
    }
  } else if (s.state == S_DONE) {
    // breathing green glow instead of a flat ring; f is the fade-out factor
    float breath = 0.72f + 0.28f * sin(millis() / 700.0);
    float glow = f * breath;
    for (int i = 10; i >= 1; i--) {
      float g = 1.0f - i / 10.0f;
      fb.drawCircle(120, 120, 118 - i, fade565(tft.color565(47, 191, 111), g * g * glow));
    }
    int rim = 1 + (int)(2 * breath);
    for (int r = 0; r <= rim; r++)
      fb.drawCircle(120, 120, 118 - r, fade565(tft.color565(125, 255, 181), glow));
  } else {
    for (int r = 0; r < 8; r++) fb.drawCircle(120, 120, 118 - r, c);
  }

  // NEEDS YOU: flash the whole ring so it reads from across the room
  if (s.state == S_WAITING && (millis() / 400) % 2 == 0)
    for (int r = 0; r < 16; r++) fb.drawCircle(120, 120, 118 - r, c);

  fb.setTextColor(c);
  fb.drawString(labelFor(s.state), 120, 72, 4);

  fb.setTextColor(fade565(TFT_WHITE, f));
  fb.drawString(s.title, 120, 112, 4);

  fb.setTextColor(fade565(tft.color565(150, 150, 160), f));
  if (s.note[0]) fb.drawString(s.note, 120, 142, 2);

  uint32_t secs = (millis() - s.changed) / 1000;
  char age[16];
  if (secs < 60) snprintf(age, sizeof(age), "%lus", (unsigned long)secs);
  else           snprintf(age, sizeof(age), "%lum", (unsigned long)secs / 60);
  fb.drawString(age, 120, 166, 2);

  if (s.branch[0]) {
    fb.setTextColor(fade565(tft.color565(107, 127, 140), f));
    fb.drawString(s.branch, 120, 187, 2);
  }

  // context-window gauge: dotted arc filling clockwise from 12 o'clock
  int ctx = atoi(s.ctx);
  if (ctx > 0) {
    uint16_t cc = ctx >= 85 ? tft.color565(255, 77, 77)
               : ctx >= 60 ? tft.color565(255, 165, 40)
                           : tft.color565(63, 208, 201);
    cc = fade565(cc, f);
    uint16_t track = fade565(tft.color565(38, 38, 46), f);
    for (float dgs = 0; dgs < 360; dgs += 6) {
      float t = (dgs - 90) * DEG_TO_RAD;
      fb.fillCircle(120 + cos(t) * 97, 120 + sin(t) * 97, 1, track);
    }
    for (float dgs = 0; dgs <= 3.6f * ctx; dgs += 3) {
      float t = (dgs - 90) * DEG_TO_RAD;
      fb.fillCircle(120 + cos(t) * 97, 120 + sin(t) * 97, 2, cc);
    }
    char lbl[12];
    snprintf(lbl, sizeof(lbl), "CTX %d%%", ctx);
    fb.setTextColor(cc);
    fb.drawString(lbl, 120, 48, 2);
  }

  drawDots(n);
  fb.pushSprite(0, 0);
}

void splash(const char* line1, const char* line2) {
  fb.fillSprite(TFT_BLACK);
  fb.setTextDatum(MC_DATUM);
  fb.setTextColor(TFT_WHITE);
  fb.drawString(line1, 120, 110, 4);
  fb.setTextColor(tft.color565(120, 130, 255));
  fb.drawString(line2, 120, 140, 2);
  fb.pushSprite(0, 0);
}

// ---------- http ----------
void handleStatus() {
  String body = server.arg("plain");
  applyPayload(body.c_str());
  server.send(200, "application/json", "{\"ok\":true}");
}

void connectWiFi() {
  WiFi.mode(WIFI_STA);
  WiFi.setSleep(false);
  // the ring joins the strongest network it knows (up to 3 in secrets.h)
  wifiMulti.addAP(WIFI_SSID, WIFI_PASS);
#ifdef WIFI_SSID2
  wifiMulti.addAP(WIFI_SSID2, WIFI_PASS2);
#endif
#ifdef WIFI_SSID3
  wifiMulti.addAP(WIFI_SSID3, WIFI_PASS3);
#endif
  uint32_t t0 = millis();
  while (wifiMulti.run() != WL_CONNECTED && millis() - t0 < 30000) {
    splash("connecting", "scanning networks");
    delay(300);
  }
  online = WiFi.status() == WL_CONNECTED;
  if (online) {
    MDNS.begin("claude-ring");
    MDNS.addService("http", "tcp", 80);
    Serial.print("claude-ring on ");
    Serial.print(WiFi.SSID());
    Serial.print(", IP: ");
    Serial.println(WiFi.localIP());
    splash("ready", WiFi.localIP().toString().c_str());
    delay(2500);
  } else {
    Serial.println("wifi connect failed - check secrets.h");
    splash("no wifi", "check secrets.h");
    delay(2500);
  }
}

void setup() {
  Serial.begin(115200);
  tft.begin();
  tft.setRotation(0);
  tft.fillScreen(TFT_BLACK);
  fb.setColorDepth(8);
  fb.createSprite(240, 240);

  connectWiFi();

  server.on("/status", HTTP_POST, handleStatus);
  server.on("/health", HTTP_GET, []() { server.send(200, "text/plain", "ok"); });
  server.begin();
}

void loop() {
  server.handleClient();

  // done cards fade out after DONE_TTL_MS; free the slot once they're gone
  static uint32_t lastExpire = 0;
  if (millis() - lastExpire > 1000) {
    lastExpire = millis();
    for (int i = 0; i < MAX_S; i++)
      if (ses[i].used && ses[i].state == S_DONE && millis() - ses[i].changed > DONE_TTL_MS)
        ses[i].used = false;
    if (!ses[cur].used && liveCount() > 0) nextLive();
  }

  // keep the link alive; retry quietly if the AP blips
  static uint32_t lastCheck = 0;
  if (millis() - lastCheck > 5000) {
    lastCheck = millis();
    bool up = WiFi.status() == WL_CONNECTED;
    if (!up) wifiMulti.run();  // rejoin the best known network
    online = up;
  }

  int32_t tx, ty;  // Seeed_GFX's CHSC6X touch driver wants int32_t
  if (tft.getTouch(&tx, &ty) && millis() - lastTouch > 350) {
    lastTouch = millis();
    nextLive();
    autoCycle = false;
    lastCycle = millis();
  }
  if (!autoCycle && millis() - lastTouch > 15000) autoCycle = true;

  if (autoCycle && millis() - lastCycle > 4000) {
    if (ses[cur].state != S_WAITING) nextLive();
    lastCycle = millis();
  }

  if (millis() - lastDraw > 33) { lastDraw = millis(); render(); }
}
