"""
BMS Doomsday Alarm Bot (Hyderabad premium screens)

Watches BookMyShow and RINGS YOUR PHONE (Telegram call + ntfy alarm) when a
show opens or gets seats back on the screens listed in TARGETS below
(Prasads PCX/Barco HDR, AMB Barco HDR, Allu Dolby Cinema, AAA LED, ART EPIQ,
PVR PXL/4DX, Cinepolis MACRO XE, and the big single screens).

Runs free on GitHub Actions. You control it from Telegram:
  /start  /watch <link>  /dates 17 18 19  /list  /shows  /stop 2
  /mute (texts only, no ringing)  /unmute  /testcall  /strict on|off
  /pause (stop checking)  /resume  /status  /help
"""

import json
import os
import re
import time
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

STATE_FILE = Path(__file__).resolve().parent / "state.json"
TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "")
CALLMEBOT_USER = os.environ.get("CALLMEBOT_USER", "").strip()   # your Telegram @username
NTFY_TOPIC = os.environ.get("NTFY_TOPIC", "").strip()
RUN_MINUTES = float(os.environ.get("RUN_MINUTES", "50"))
CHECK_EVERY = int(os.environ.get("CHECK_EVERY_SECONDS", "90"))
CALL_COOLDOWN = 5 * 60          # at most one phone call per 5 minutes
IST = timezone(timedelta(hours=5, minutes=30))

# ---- the theatres + screens you asked for --------------------------------
# theatre: every word must be in the BMS theatre name
# screens: regex patterns searched in the text/labels around each showtime
# screens=None means EVERY show at that theatre counts (single-screen / whole-theatre picks)
TARGETS = [
    # --- your first picks ---
    {"name": "Prasads PCX / Barco HDR / Screen 3",
     "theatre": ["prasad"],
     "screens": [r"\bpcx\b", r"\bhdr\b", r"barco", r"screen\s*0?3\b", r"audi\s*0?3\b"]},
    {"name": "AMB Gachibowli Barco HDR",
     "theatre": ["amb", "gachibowli"],
     "screens": [r"\bhdr\b", r"barco"]},
    {"name": "Allu Cinemas Dolby Cinema",
     "theatre": ["allu", "kokapet"],
     "screens": [r"dolby\s*(cinema|vision)", r"dolby(?!\s*7\.1)"]},
    {"name": "AAA Cinemas LED screen",
     "theatre": ["aaa", "ameerpet"],
     "screens": [r"\bled\b", r"\bepiq\b", r"luxon", r"onyx"]},
    # --- premium multiplex screens ---
    {"name": "ART Cinemas EPIQ",
     "theatre": ["art cinemas"],
     "screens": [r"\bepiq\b"]},
    {"name": "PVR Inorbit PXL / 4DX",
     "theatre": ["inorbit"],
     "screens": [r"p\s*\[?\s*xl\s*\]?", r"\b4dx\b"]},
    {"name": "PVR Lakeshore PXL",
     "theatre": ["lakeshore"],
     "screens": [r"p\s*\[?\s*xl\s*\]?"]},
    {"name": "Cinepolis North City MACRO XE",
     "theatre": ["north city"],
     "screens": [r"macro", r"\bxe\b"]},
    {"name": "PVR Irrum Manzil 4DX",
     "theatre": ["irrum"],
     "screens": [r"\b4dx\b"]},
    {"name": "PVR Nexus Kukatpally 4DX",
     "theatre": ["nexus"],
     "screens": [r"\b4dx\b"]},
    # --- big single screens (every show counts) ---
    {"name": "Mythri Shiva Ganga", "theatre": ["shiva ganga"], "screens": None},
    {"name": "Devi 70MM", "theatre": ["devi 70"], "screens": None},
    {"name": "Asian Laxmikala Cinepride", "theatre": ["laxmikala"], "screens": None},
    {"name": "Cineverse Uppal", "theatre": ["cineverse"], "screens": None},
    {"name": "Mythri Ganesh 70MM", "theatre": ["ganesh"], "screens": None},
    {"name": "Sai Ranga 70MM", "theatre": ["sai ranga"], "screens": None},
]

HELP = (
    "🎬 Doomsday Alarm Bot\n\n"
    "I ring your phone when a show OPENS or gets SEATS BACK at your target screens. /targets to see them.\n\n"
    "/targets - list of theatres + screens I ring for\n"
    "/watch <BMS link> - watch a date/format (one link each)\n"
    "/dates 17 18 19 - add more dates from your first link\n"
    "/list - what I'm watching   /shows - current target shows\n"
    "/stop 2 - stop item 2\n"
    "/mute - texts only, no ringing   /unmute - ring again\n"
    "/testcall - ring me now to test\n"
    "/strict on - only ring when the screen name is confirmed (off = also ring when BMS doesn't show the screen)\n"
    "/pause - stop checking   /resume\n"
    "/status - last check"
)

# Runs inside the BMS page: each showtime + theatre + status + screen labels.
EXTRACT_JS = r"""
() => {
  const TIME_RE = /^\s*\d{1,2}:\d{2}\s*(AM|PM)?\s*$/i;
  const isTimeLine = s => TIME_RE.test(s);
  const attrs = el => {
    let s = '';
    for (const a of el.attributes || []) {
      if (a.name === 'class' || a.name === 'style' || a.name === 'href') continue;
      s += ' ' + a.value;
    }
    return s;
  };
  const shows = [];
  for (const el of document.querySelectorAll('a, button, div, span, li')) {
    const txt = (el.innerText || '').trim();
    const firstLine = txt.split('\n')[0].trim();
    if (!isTimeLine(firstLine)) continue;
    if ([...el.children].some(c => isTimeLine(((c.innerText||'').split('\n')[0]||'').trim()))) continue;
    // grow to the whole showtime "pill": biggest ancestor that holds only this one time
    let pill = el;
    while (pill.parentElement) {
      const lines = (pill.parentElement.innerText || '').split('\n').map(s => s.trim()).filter(Boolean);
      if (lines.filter(isTimeLine).length !== 1 || !isTimeLine(lines[0]) || lines.length > 4) break;
      pill = pill.parentElement;
    }
    const ptxt = (pill.innerText || '').trim();

    // theatre name
    let venue = '', venueNode = null, node = el.parentElement, hops = 0;
    while (node && hops < 15) {
      const lines = (node.innerText || '').split('\n').map(s => s.trim()).filter(Boolean);
      if (lines.length > 1 && !isTimeLine(lines[0]) && lines[0].length > 3) {
        venue = lines[0]; venueNode = node;
        if (!/^(2D|3D|IMAX|4DX|ICE|DOLBY|SCREENX|MX4D|PXL|EPIQ|INSIGNIA|PCX|HDR|LED)\b/i.test(venue) || hops > 8) break;
      }
      node = node.parentElement; hops++;
    }

    // screen labels: text + attributes of the pill and up to 3 parents (not the whole theatre block)
    let tags = ptxt.split('\n').slice(1).join(' ') + attrs(el) + (pill !== el ? attrs(pill) : '');
    let p = pill.parentElement, d = 0;
    while (p && d < 3 && p !== venueNode) {
      const own = [...p.childNodes].filter(n => n.nodeType === 3).map(n => n.textContent).join(' ');
      tags += ' ' + own + attrs(p);
      // sibling labels such as a format header right before this group
      const prev = p.previousElementSibling;
      if (prev && !isTimeLine(((prev.innerText||'').split('\n')[0]||'').trim()))
        tags += ' ' + (prev.innerText || '').slice(0, 60);
      p = p.parentElement; d++;
    }

    let chain = '', a = el, depth = 0;
    while (a && depth < 6) {
      chain += ' ' + (typeof a.className === 'string' ? a.className : '') +
               ' ' + (a.getAttribute('aria-disabled') || '') +
               ' ' + (a.getAttribute('data-availability') || a.getAttribute('data-status') || '');
      a = a.parentElement; depth++;
    }
    chain = chain.toLowerCase();
    let cs = getComputedStyle(el), csp = getComputedStyle(pill);
    if (parseFloat(csp.opacity) < parseFloat(cs.opacity) || csp.pointerEvents === 'none') cs = csp;
    const low = tags.toLowerCase();
    let status = 'available';
    if (/sold|disabled|unavailable|true/.test(chain) || /sold out/.test(low) ||
        cs.pointerEvents === 'none' || parseFloat(cs.opacity) < 0.6) status = 'sold out';
    else if (/fast|almost|filling/.test(chain + ' ' + low)) status = 'filling fast';
    shows.push({ venue, time: firstLine.replace(/\s+/g,' ').toUpperCase(), status,
                 tags: tags.replace(/\s+/g,' ').trim().slice(0, 200) });
  }
  return { url: location.href, title: document.title, shows,
           text: document.body ? document.body.innerText.slice(0, 3000) : '' };
}
"""


# ---------------------------------------------------------------- helpers
def log(m):
    print(f"[{datetime.now(IST):%H:%M:%S}] {m}", flush=True)


def load_state():
    try:
        s = json.loads(STATE_FILE.read_text(encoding="utf-8"))
    except FileNotFoundError:
        s = {}
    for k, v in {"owner": None, "offset": 0, "watches": [], "pages": {},
                 "last_status": "", "blocked_alerted": False, "muted": False,
                 "paused": False, "strict": False, "last_call": 0}.items():
        s.setdefault(k, v)
    return s


def save_state(s):
    STATE_FILE.write_text(json.dumps(s, indent=2, ensure_ascii=False), encoding="utf-8")


def http_get(url, timeout=30):
    with urllib.request.urlopen(url, timeout=timeout) as r:
        return r.read().decode("utf-8", "ignore")


def tg(method, **params):
    url = f"https://api.telegram.org/bot{TOKEN}/{method}"
    req = urllib.request.Request(url, data=json.dumps(params).encode(),
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=40) as r:
        return json.loads(r.read().decode())


def send(state, text):
    if not state.get("owner"):
        log("no owner yet: " + text)
        return
    try:
        tg("sendMessage", chat_id=state["owner"], text=text[:4000], disable_web_page_preview=True)
    except Exception as e:
        log(f"send failed: {e}")


def ring(state, spoken, detail, force=False):
    """Make the phone ring: Telegram voice call + ntfy max-priority alarm."""
    if state["muted"] and not force:
        return
    now = time.time()
    if not force and now - state.get("last_call", 0) < CALL_COOLDOWN:
        log("call skipped (cooldown); text already sent")
        return
    state["last_call"] = now
    if CALLMEBOT_USER:
        try:
            q = urllib.parse.urlencode({"user": CALLMEBOT_USER, "text": spoken,
                                        "lang": "en-IN-Standard-A", "rpt": "3", "cc": "missed"})
            resp = http_get(f"https://api.callmebot.com/start.php?{q}", timeout=60)
            log("callmebot: " + re.sub(r"<[^>]+>", " ", resp)[:150])
        except Exception as e:
            log(f"callmebot failed: {e}")
    if NTFY_TOPIC:
        try:
            req = urllib.request.Request(
                f"https://ntfy.sh/{NTFY_TOPIC}", data=detail.encode("utf-8"),
                headers={"Title": "DOOMSDAY TICKETS - BOOK NOW", "Priority": "5",
                         "Tags": "rotating_light"})
            urllib.request.urlopen(req, timeout=20)
        except Exception as e:
            log(f"ntfy failed: {e}")


def date_in_url(url):
    m = re.search(r"/(20\d{6})(?:[/?#]|$)", url)
    return m.group(1) if m else None


def label_for(url):
    d = date_in_url(url)
    try:
        return datetime.strptime(d, "%Y%m%d").strftime("%a %d %b") if d else url[-40:]
    except ValueError:
        return url[-40:]


SCREEN_INFO = re.compile(r"screen\s*\d|audi\s*\d|\b4k\b|atmos|imax|4dx|\bpcx\b|\bhdr\b|barco|\bled\b|"
                         r"epiq|luxon|onyx|dolby|screenx|\bice\b|p\s*\[?\s*xl\s*\]?|insignia|laser|recliner|"
                         r"macro|\bluxe\b|\bmx4d\b|\b2k\b")


def classify(show):
    """Return (target_name, screen) where screen is True (your screen),
    None (BMS shows no screen info) or False (a different screen -> ignore)."""
    v = show["venue"].lower()
    tags = show.get("tags", "").lower()
    for t in TARGETS:
        if all(w in v for w in t["theatre"]):
            if t["screens"] is None:
                return t["name"], True
            if any(re.search(p, tags) for p in t["screens"]):
                return t["name"], True
            return t["name"], (False if SCREEN_INFO.search(tags) else None)
    return None, False


# ---------------------------------------------------------------- commands
def handle_commands(state):
    try:
        res = tg("getUpdates", offset=state["offset"], timeout=0)
    except Exception as e:
        log(f"getUpdates failed: {e}")
        return
    for upd in res.get("result", []):
        state["offset"] = upd["update_id"] + 1
        msg = upd.get("message") or upd.get("edited_message")
        if not msg or "text" not in msg:
            continue
        chat = msg["chat"]["id"]
        cmd, _, arg = msg["text"].strip().partition(" ")
        cmd, arg = cmd.split("@")[0].lower(), arg.strip()

        if state["owner"] is None and cmd == "/start":
            state["owner"] = chat
            send(state, "✅ You're registered as my owner.\n\n" + HELP)
            continue
        if chat != state["owner"]:
            continue

        if cmd in ("/start", "/help"):
            send(state, HELP)
        elif cmd == "/watch":
            links = re.findall(r"https?://\S+", arg)
            if not links:
                send(state, "Send it like:\n/watch https://in.bookmyshow.com/buytickets/...")
                continue
            for link in links:
                if not any(w["url"] == link for w in state["watches"]):
                    state["watches"].append({"url": link, "label": label_for(link)})
            send(state, f"👀 Watching {len(state['watches'])} link(s). First check within ~2 min.")
        elif cmd == "/dates":
            if not state["watches"]:
                send(state, "First send one link with /watch.")
                continue
            base = state["watches"][0]["url"]
            d0 = date_in_url(base)
            if not d0:
                send(state, "Your first link has no date (like .../20261217). Pick a date on BMS, then copy the link.")
                continue
            added = []
            for tok in re.findall(r"\d{1,2}", arg):
                if 1 <= int(tok) <= 31:
                    url = base.replace(d0, d0[:6] + f"{int(tok):02d}")
                    if not any(w["url"] == url for w in state["watches"]):
                        state["watches"].append({"url": url, "label": label_for(url)})
                        added.append(label_for(url))
            send(state, ("➕ Added: " + ", ".join(added)) if added else "Nothing new added.")
        elif cmd == "/list":
            if not state["watches"]:
                send(state, "Not watching anything yet. Use /watch <link>.")
                continue
            lines = []
            for i, w in enumerate(state["watches"], 1):
                p = state["pages"].get(w["url"], {})
                st = "not checked yet" if not p else ("open" if p.get("open") else "not open yet")
                lines.append(f"{i}. {w['label']} - {st}, {len(p.get('shows') or {})} target shows")
            flags = f"\n\nRinging: {'OFF (muted)' if state['muted'] else 'ON'} · Strict: {'on' if state['strict'] else 'off'} · Checking: {'PAUSED' if state['paused'] else 'on'}"
            send(state, "📋 Watching:\n" + "\n".join(lines) + flags)
        elif cmd == "/shows":
            out = []
            for w in state["watches"]:
                for k, v in sorted(((state["pages"].get(w["url"]) or {}).get("shows") or {}).items()):
                    out.append(f"{w['label']}: {k} - {v['status']}{'' if v['screen'] else ' (screen?)'}")
            send(state, "\n".join(out[:80]) or "No shows at your target theatres yet.")
        elif cmd == "/stop":
            try:
                w = state["watches"].pop(int(arg) - 1)
                state["pages"].pop(w["url"], None)
                send(state, f"🛑 Stopped {w['label']}.")
            except (ValueError, IndexError):
                send(state, "Use /stop 2 (number from /list).")
        elif cmd == "/mute":
            state["muted"] = True
            send(state, "🔕 Muted. No calls/alarms, only text messages. /unmute to ring again.")
        elif cmd == "/unmute":
            state["muted"] = False
            send(state, "🔔 Ringing is ON.")
        elif cmd == "/testcall":
            if not (CALLMEBOT_USER or NTFY_TOPIC):
                send(state, "No alarm set up yet. Add CALLMEBOT_USER and/or NTFY_TOPIC secrets in GitHub (see SETUP).")
            else:
                send(state, "📞 Ringing you now…")
                ring(state, "Test call from your Doomsday ticket bot. Alarm is working.",
                     "Test alarm from your Doomsday bot. Swipe to stop.", force=True)
        elif cmd == "/strict":
            state["strict"] = arg.lower() in ("on", "yes", "1", "true")
            send(state, "Strict ON: I only ring when BMS shows the screen name (PCX/Barco/Dolby/LED)."
                 if state["strict"] else
                 "Strict OFF: I also ring for shows at your theatres when BMS doesn't show the screen name.")
        elif cmd == "/pause":
            state["paused"] = True
            send(state, "⏸ Paused. No checks until /resume.")
        elif cmd == "/resume":
            state["paused"] = False
            send(state, "▶️ Checking again.")
        elif cmd == "/targets":
            send(state, "🎯 I ring for:\n" + "\n".join(f"• {t['name']}" for t in TARGETS))
        elif cmd == "/status":
            send(state, state["last_status"] or "No check has run yet.")
        else:
            send(state, "Didn't get that. /help for commands.")


# ---------------------------------------------------------------- checking
def check_one(page, w, state):
    url = w["url"]
    page.goto(url, wait_until="domcontentloaded", timeout=60000)
    page.wait_for_timeout(5000)
    for _ in range(6):
        page.mouse.wheel(0, 2500)
        page.wait_for_timeout(500)
    data = page.evaluate(EXTRACT_JS)

    low = (data["title"] + " " + data["text"]).lower()
    if any(k in low for k in ("access denied", "verify you are human", "just a moment",
                              "attention required", "captcha", "request blocked")):
        raise PermissionError("blocked")

    prev = state["pages"].get(url, {})
    wanted, landed = date_in_url(url), date_in_url(data["url"])
    is_open = bool(data["shows"]) and (not wanted or not landed or wanted == landed)

    current = {}
    for s in data["shows"]:
        target, screen_ok = classify(s)
        if target and screen_ok is not False:
            current[f"{s['venue']} @ {s['time']}"] = {"status": s["status"], "screen": screen_ok,
                                                      "target": target, "tags": s["tags"][:80]}

    alarms, notes = [], []
    old = prev.get("shows")
    first_time = not prev
    if is_open and old is not None:
        for k, cur in current.items():
            if cur["status"] == "sold out":
                continue
            o = old.get(k)
            if o is None:
                why = "NEW SHOW"
            elif o["status"] == "sold out":
                why = "SEATS BACK"
            else:
                continue
            line = f"{'🚨' if cur['screen'] else '⚠️'} {why}: {k} ({cur['status']})"
            if cur["screen"] or not state["strict"]:
                alarms.append(line + ("" if cur["screen"] else " - screen not shown, check it"))
            else:
                notes.append(line + " - screen not confirmed")
    if is_open and prev.get("open") is False and current:
        opened = ["🟢 BOOKING OPENED for this date at your theatres!"]
        opened += [f"   • {k} ({v['status']})" for k, v in sorted(current.items()) if v["status"] != "sold out"][:10]
        alarms[0:0] = opened

    if first_time:
        avail = sum(1 for v in current.values() if v["status"] != "sold out")
        notes.append(("Started watching. " + (f"{len(current)} shows at your theatres, {avail} bookable. /shows to see."
                      if is_open else "Not open yet - I'll ring you the moment it opens.")))

    state["pages"][url] = {"open": is_open, "shows": current if is_open else prev.get("shows"),
                           "checked": datetime.now(IST).isoformat(timespec="minutes")}

    if alarms or notes:
        send(state, f"🎬 {w['label']}\n" + "\n".join((alarms + notes)[:15]) + f"\n\nBOOK: {url}")
    if alarms:
        first = re.sub(r"[^\w\s:@-]", "", alarms[0])
        ring(state, f"Doomsday tickets alert. {first}. Open Telegram and book now.",
             "\n".join(alarms[:5]) + f"\n{url}")
    return is_open, len(current)


def check_all(page, state):
    if not state["watches"] or state["paused"]:
        return
    summary, blocked = [], 0
    for w in state["watches"]:
        try:
            is_open, n = check_one(page, w, state)
            summary.append(f"{w['label']}: {'open' if is_open else 'not open'}, {n} target shows")
        except PermissionError:
            blocked += 1
            summary.append(f"{w['label']}: BookMyShow blocked the check")
        except Exception as e:
            summary.append(f"{w['label']}: error ({str(e)[:60]})")
        page.wait_for_timeout(2000)
    state["last_status"] = f"Last check {datetime.now(IST):%d %b %I:%M %p}:\n" + "\n".join(summary)
    log(state["last_status"])
    if blocked == len(state["watches"]) and not state["blocked_alerted"]:
        send(state, "⚠️ BookMyShow is blocking my checks from GitHub's servers. I'll keep trying, "
                    "but use the Web Alert app as backup for now.")
        state["blocked_alerted"] = True
    elif blocked == 0 and state["blocked_alerted"]:
        send(state, "✅ Checks are working again.")
        state["blocked_alerted"] = False


def main():
    if not TOKEN:
        raise SystemExit("TELEGRAM_BOT_TOKEN secret is missing.")
    from playwright.sync_api import sync_playwright
    state = load_state()
    end = time.time() + RUN_MINUTES * 60
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True,
                                    args=["--disable-blink-features=AutomationControlled"])
        ctx = browser.new_context(
            locale="en-IN", viewport={"width": 1300, "height": 900},
            user_agent=("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                        "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"))
        page = ctx.new_page()
        while True:
            handle_commands(state)
            check_all(page, state)
            handle_commands(state)
            save_state(state)
            if time.time() + CHECK_EVERY > end:
                break
            t_end = time.time() + CHECK_EVERY
            while time.time() < t_end:
                time.sleep(10)
                handle_commands(state)
            save_state(state)
        browser.close()


if __name__ == "__main__":
    main()
