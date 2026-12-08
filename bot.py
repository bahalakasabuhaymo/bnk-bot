#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Telegram front-end for bnk_toolkit.py  (webhook, runs on Cloud Run / any container).

Commands
  /swap <hero> <source skin> <target skin(s)>     e.g.  /swap 47 1 7 8 9
  /version <x.y>      set the game version (e.g. 1250.1)
  /settings           show options        /toggle <option>   flip one
  /log                last run log        /clearcache        wipe cache
"""
import os

# These must be set BEFORE bnk_toolkit is imported (it reads them at import time).
os.environ["NO_COLOR"] = "1"
os.environ.setdefault("BNK_BASE", "/tmp/bnk_out")      # output  -> /tmp/bnk_out/saved
os.environ.setdefault("BNK_HOME", "/tmp/bnk_home")     # cache, log, config

import collections
import contextlib
import html
import json
import re
import shutil
import sys
import threading
import time
import traceback
import zipfile

import requests
from flask import Flask, request

import bnk_toolkit as bnk

TOKEN = os.environ["BOT_TOKEN"]
SECRET = os.environ.get("WEBHOOK_SECRET", "")
ALLOWED = {int(x) for x in re.split(r"[,\s]+", os.environ.get("ALLOWED_USERS", "")) if x.strip().isdigit()}
DEFAULT_VERSION = os.environ.get("GAME_VERSION", "")
MAX_TARGETS = int(os.environ.get("MAX_TARGETS", "6"))
ZIP_LIMIT = 45 * 1024 * 1024                           # Telegram bots may send files up to 50 MB

API = f"https://api.telegram.org/bot{TOKEN}"
OPTIONS = {"aliases": "fallback names", "semantic": "match by action", "base": "base fallback",
           "cross": "complete banks", "complete": "match target banks", "keep_banks": "keep downloaded banks"}

app = Flask(__name__)
JOB_LOCK = threading.Lock()
JOB_THREAD = None
SEEN = collections.deque(maxlen=300)                    # update_ids already handled (Telegram retries)
ANSI = re.compile(r"\033\[[0-9;]*m")

HELP = (
    "BNK Studio bot\n\n"
    "Send:  hero  source  targets\n"
    "e.g.   47 1 7 8 9\n\n"
    "/menu  main menu\n"
    "/version <x.y>  set game version\n"
    "/settings  ·  /toggle <option>\n"
    "/log  ·  /clearcache"
)

COMMANDS = [("menu", "Main menu"), ("swap", "Swap: hero source targets"), ("settings", "Options"),
            ("version", "Set game version"), ("log", "Last run log"), ("clearcache", "Wipe cache"),
            ("help", "Help")]

BACK = [[{"text": "⬅️ Back", "callback_data": "menu"}]]


def setup_commands():
    tg("setMyCommands", {"commands": json.dumps([{"command": c, "description": d} for c, d in COMMANDS])})


def log(*a):
    print(*a, file=sys.stderr, flush=True)


# ── Telegram helpers ─────────────────────────────────────────────────────────
def tg(method, data=None, files=None, timeout=60):
    try:
        return requests.post(f"{API}/{method}", data=data, files=files, timeout=timeout).json()
    except Exception as exc:
        log("telegram error", method, exc)
        return {}


def _extra(markup, as_html):
    d = {}
    if as_html:
        d["parse_mode"] = "HTML"
    if markup:
        d["reply_markup"] = json.dumps(markup)
    return d


def say(chat, text, markup=None, as_html=False):
    return tg("sendMessage", {"chat_id": chat, "text": text[:4000], **_extra(markup, as_html)})


def edit(chat, mid, text, markup=None, as_html=False):
    if mid:
        tg("editMessageText", {"chat_id": chat, "message_id": mid, "text": text[:4000],
                               **_extra(markup, as_html)})


def send_file(chat, path, caption=""):
    with open(path, "rb") as fh:
        res = tg("sendDocument", {"chat_id": chat, "caption": caption},
                 files={"document": (os.path.basename(path), fh)}, timeout=300)
    if not res.get("ok"):
        say(chat, f"Could not send {os.path.basename(path)}: {res.get('description', 'unknown error')}")


# ── stdout capture (turns the tool's prints into progress text) ──────────────
class Tee:
    def __init__(self):
        self.lines = []
        self.last = ""

    def write(self, s):
        s = ANSI.sub("", s)
        for ln in s.splitlines():
            ln = ln.strip()
            if ln:
                self.lines.append(ln)
                self.last = ln
        return len(s)

    def flush(self):
        pass

    def isatty(self):
        return False


# ── packing results ──────────────────────────────────────────────────────────
def zip_parts(target):
    root = os.path.join(bnk.OUTPUT_DIR, str(target))
    files = sorted(os.path.join(d, f) for d, _s, fs in os.walk(root) for f in fs)
    groups, cur, size = [], [], 0
    for p in files:
        n = os.path.getsize(p)
        if cur and size + n > ZIP_LIMIT:
            groups.append(cur)
            cur, size = [], 0
        cur.append(p)
        size += n
    if cur:
        groups.append(cur)
    out = []
    for i, grp in enumerate(groups, 1):
        name = f"{target}.zip" if len(groups) == 1 else f"{target}_part{i}.zip"
        path = os.path.join(bnk.APP_DIR, name)
        with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as zf:
            for p in grp:
                zf.write(p, os.path.relpath(p, bnk.OUTPUT_DIR))
        out.append(path)
    return out


# ── the job ──────────────────────────────────────────────────────────────────
def run_job(chat, cfg, hero, src_skin, tgt_skins, mid=None):
    try:
        _run_job(chat, cfg, hero, src_skin, tgt_skins, mid)
    except Exception:
        log(traceback.format_exc())
        say(chat, "Unexpected error while running the job. Try /log.")
    finally:
        JOB_LOCK.release()


def _run_job(chat, cfg, hero, src_skin, tgt_skins, mid=None):
    source = bnk.make_code(hero, src_skin)
    targets = [bnk.make_code(hero, s) for s in tgt_skins]
    head = f"⏳ Starting\nsource {source} → {', '.join(targets)}"
    if mid:
        edit(chat, mid, head)
    else:
        mid = (say(chat, head).get("result") or {}).get("message_id")

    tee = Tee()
    stop = threading.Event()

    t0 = time.time()

    def ticker():
        while not stop.wait(5):
            clock = bnk.fmt_time(time.time() - t0)
            note = f"\n{tee.last[:160]}" if tee.last else ""
            edit(chat, mid, f"⏳ Working…  ⏱ {clock}{note}")

    threading.Thread(target=ticker, daemon=True).start()

    # same state reset run_studio() does before a run
    shutil.rmtree(bnk.OUTPUT_DIR, ignore_errors=True)
    bnk.ensure_dirs()
    started = time.time()
    bnk.RUNLOG.open()
    bnk.RUNLOG.patched = bnk.RUNLOG.hits = 0
    bnk._ENGINE_SINK = bnk.engine_sink
    bnk._ALIAS_ENABLED = bool(cfg.get("aliases", True))
    bnk._SEMANTIC_ENABLED = bool(cfg.get("semantic", True))
    bnk._BASE_ENABLED = bool(cfg.get("base", True))
    bnk._CROSS_ENABLED = bool(cfg.get("cross", True))
    bnk._COMPLETE_ENABLED = bool(cfg.get("complete", True))
    bnk._ENGINE_STATS.clear()
    bnk._EXTRACT_STATS.update(exact=0, ambiguous=0)
    bnk._AMBIGUOUS_NAMES.clear()
    bnk._TEMPLATES = None
    bnk._FILL_STATS.clear()
    bnk._RECORD_STATS.clear()
    bnk._SCAN_CACHE.clear()

    summary, error = [], None
    with contextlib.redirect_stdout(tee):
        try:
            summary = bnk._studio_pipeline(cfg, hero, src_skin, tgt_skins, source, targets, started)
        except Exception as exc:
            error = exc
            bnk.RUNLOG.write(traceback.format_exc())
        finally:
            bnk._ENGINE_SINK = None
            bnk._RELAXED_VALIDATION = False
            bnk.RUNLOG.close()
            bnk.clean_work([source] + targets, cfg.get("keep_banks", False))
    stop.set()

    if error is not None:
        edit(chat, mid, f"❌ Failed: {str(error)[:300]}")
        if os.path.isfile(bnk.LOG_PATH):
            send_file(chat, bnk.LOG_PATH, "run log")
        return

    if not summary:
        tail = "\n".join(tee.lines[-8:]) or "nothing was produced"
        edit(chat, mid, f"⚠️ Nothing to send\n{tail}")
        return

    lines = []
    for r in summary:
        mark = "❌" if r["failure"] else ("✅" if r["files"] else "⚠️")
        lines.append(f"{mark} {r['target']}: {r['files']} banks · {bnk.human(r['size'])}")
    edit(chat, mid, f"🎉 Done in {bnk.fmt_time(time.time() - started)}\n" + "\n".join(lines),
         [[{"text": "🏠 Menu", "callback_data": "menu"}]])

    took = bnk.fmt_time(time.time() - started)
    for r in summary:
        if r["files"]:
            for path in zip_parts(r["target"]):
                send_file(chat, path, f"✅ Successful! {took}")
    shutil.rmtree(bnk.OUTPUT_DIR, ignore_errors=True)


# ── menus ────────────────────────────────────────────────────────────────────
def page_main():
    ver = html.escape(current_cfg().get("version") or "not set")
    busy = "  ·  🟠 job running" if JOB_LOCK.locked() else ""
    text = (f"🎧 <b>BNK Studio</b>\nSwap hero sound banks between skins.\n\n"
            f"Game version: <code>{ver}</code>{busy}")
    kb = [[{"text": "🔁 New swap", "callback_data": "swap"}],
          [{"text": "⚙️ Settings", "callback_data": "settings"}, {"text": "📜 Last log", "callback_data": "log"}],
          [{"text": "🧹 Clear cache", "callback_data": "clear"}, {"text": "❓ Help", "callback_data": "help"}]]
    return text, kb


def page_swap():
    text = ("🔁 <b>New swap</b>\n\nSend me one message:\n<code>hero source targets</code>\n\n"
            "Example: <code>47 1 7 8 9</code>\n= hero 47, copy skin 1 onto skins 7, 8 and 9\n\n"
            f"Hero 1–999 · skins 1–99 · up to {MAX_TARGETS} targets")
    return text, BACK


def page_settings():
    cfg = current_cfg()
    text = ("⚙️ <b>Settings</b>\nTap an option to turn it on or off.\n\n"
            f"Game version: <code>{html.escape(cfg.get('version') or 'not set')}</code>")
    kb, row = [], []
    for key, label in OPTIONS.items():
        on = cfg.get(key, bnk.DEFAULTS[key])
        row.append({"text": f"{'✅' if on else '❌'} {label.capitalize()}", "callback_data": f"t:{key}"})
        if len(row) == 2:
            kb.append(row)
            row = []
    if row:
        kb.append(row)
    kb.append([{"text": "🏷 Change version", "callback_data": "version"}])
    kb.append(BACK[0])
    return text, kb


def page_version():
    text = ("🏷 <b>Game version</b>\n\nSend:\n<code>/version 1250.1</code>\n\n"
            "On GitHub the permanent place is Settings → Variables → GAME_VERSION.")
    return text, [[{"text": "⬅️ Back", "callback_data": "settings"}]]


def page_help():
    return html.escape(HELP), BACK


PAGES = {"menu": page_main, "swap": page_swap, "settings": page_settings,
         "version": page_version, "help": page_help}


def handle_callback(cq):
    tg("answerCallbackQuery", {"callback_query_id": cq.get("id")})
    msg = cq.get("message") or {}
    chat = (msg.get("chat") or {}).get("id")
    mid = msg.get("message_id")
    if (cq.get("from") or {}).get("id") not in ALLOWED or chat is None:
        return
    data = cq.get("data", "")
    if data.startswith("t:") and data[2:] in OPTIONS:
        cfg = bnk.load_config()
        key = data[2:]
        cfg[key] = not cfg.get(key, bnk.DEFAULTS[key])
        bnk.save_config(cfg)
        data = "settings"
    if data in PAGES:
        text, kb = PAGES[data]()
        edit(chat, mid, text, kb, as_html=True)
    elif data == "log":
        handle(chat, "/log")
    elif data == "clear":
        handle(chat, "/clearcache")


def show_menu(chat):
    text, kb = page_main()
    say(chat, text, kb, as_html=True)


# ── commands ─────────────────────────────────────────────────────────────────
def current_cfg():
    cfg = bnk.load_config()
    if not cfg.get("version"):
        cfg["version"] = DEFAULT_VERSION
    return cfg


def cmd_swap(chat, args):
    usage = "Usage: /swap <hero> <source skin> <target skins>\ne.g. /swap 47 1 7 8 9"
    if len(args) < 3 or not args[0].isdigit():
        return say(chat, usage)
    try:
        hero = int(args[0])
        src = bnk.parse_skins(args[1], single=True)[0]
        tgts = [s for s in bnk.parse_skins(" ".join(args[2:])) if s != src]
        if not tgts:
            return say(chat, "Targets must differ from the source skin.")
        if len(tgts) > MAX_TARGETS:
            return say(chat, f"Max {MAX_TARGETS} targets per run.")
        bnk.make_code(hero, src)
        for s in tgts:
            bnk.make_code(hero, s)
    except ValueError as exc:
        return say(chat, f"{exc}\n\n{usage}")
    if not bnk.HAS_UNITYPY:
        return say(chat, "UnityPy is not installed on the server.")
    cfg = current_cfg()
    if not cfg.get("version"):
        return say(chat, "No game version set. Use /version 1250.1")
    if not JOB_LOCK.acquire(blocking=False):
        return say(chat, "A job is already running. Wait for it to finish.")
    global JOB_THREAD
    JOB_THREAD = threading.Thread(target=run_job, args=(chat, cfg, hero, src, tgts), daemon=True)
    JOB_THREAD.start()


def cmd_settings(chat):
    cfg = current_cfg()
    rows = [f"version: {cfg.get('version') or '-'}"]
    for key, label in OPTIONS.items():
        rows.append(f"{key}: {'on' if cfg.get(key, bnk.DEFAULTS[key]) else 'off'}  ({label})")
    say(chat, "\n".join(rows) + "\n\nFlip one with /toggle <name>")


def handle(chat, text):
    parts = text.split()
    cmd = parts[0].split("@")[0].lower()
    args = parts[1:]
    if not text.startswith("/"):                      # "47 1 7 8 9" works without a command
        nums = [t for t in re.split(r"[,\s;]+", text) if t]
        if len(nums) >= 3 and all(t.isdigit() for t in nums):
            return cmd_swap(chat, nums)
        return show_menu(chat)
    if cmd in ("/start", "/menu"):
        show_menu(chat)
    elif cmd == "/help":
        say(chat, HELP)
    elif cmd == "/swap":
        cmd_swap(chat, args)
    elif cmd == "/version":
        if not args:
            say(chat, f"Version: {current_cfg().get('version') or '-'}")
        else:
            cfg = bnk.load_config()
            cfg["version"] = args[0]
            bnk.save_config(cfg)
            say(chat, f"Version set to {args[0]}\n(on GitHub Actions / restarts it resets: set GAME_VERSION to keep it)")
    elif cmd == "/settings":
        cmd_settings(chat)
    elif cmd == "/toggle":
        if not args or args[0] not in OPTIONS:
            say(chat, "Options: " + ", ".join(OPTIONS))
        else:
            cfg = bnk.load_config()
            cfg[args[0]] = not cfg.get(args[0], bnk.DEFAULTS[args[0]])
            bnk.save_config(cfg)
            say(chat, f"{args[0]} → {'on' if cfg[args[0]] else 'off'}")
    elif cmd == "/log":
        if os.path.isfile(bnk.LOG_PATH):
            send_file(chat, bnk.LOG_PATH, "last run log")
        else:
            say(chat, "No log yet.")
    elif cmd == "/clearcache":
        if JOB_LOCK.locked():
            say(chat, "A job is running.")
        else:
            for name in os.listdir(bnk.CACHE_DIR) if os.path.isdir(bnk.CACHE_DIR) else []:
                path = os.path.join(bnk.CACHE_DIR, name)
                shutil.rmtree(path, ignore_errors=True) if os.path.isdir(path) else bnk._silent_remove(path)
            say(chat, "Cache cleared.")
    else:
        show_menu(chat)


# ── webhook ──────────────────────────────────────────────────────────────────
@app.get("/")
def health():
    return "ok"


def process_update(upd):
    uid = upd.get("update_id")
    if uid in SEEN:
        return
    SEEN.append(uid)
    if upd.get("callback_query"):
        try:
            handle_callback(upd["callback_query"])
        except Exception:
            log(traceback.format_exc())
        return
    msg = upd.get("message") or {}
    text = (msg.get("text") or "").strip()
    chat = (msg.get("chat") or {}).get("id")
    user = (msg.get("from") or {}).get("id")
    if not text or chat is None:
        return
    if user not in ALLOWED:
        say(chat, f"Not authorised.\nYour Telegram ID is {user} - add it to ALLOWED_USERS.")
        return
    try:
        handle(chat, text)
    except Exception:
        log(traceback.format_exc())
        say(chat, "Something went wrong.")


@app.post("/")
def webhook():
    if SECRET and request.headers.get("X-Telegram-Bot-Api-Secret-Token") != SECRET:
        return "forbidden", 403
    process_update(request.get_json(silent=True) or {})
    return "ok"


def poll():
    """Long-polling mode (Termux / any machine): no public URL needed."""
    tg("deleteWebhook")
    setup_commands()
    log("polling...")
    offset = None
    while True:
        res = tg("getUpdates", {"timeout": 50, **({"offset": offset} if offset else {})}, timeout=70)
        for upd in res.get("result", []):
            offset = upd["update_id"] + 1
            process_update(upd)
        if not res.get("ok"):
            time.sleep(3)


def job():
    """One swap, described by JOB_* environment variables (started by the Worker via GitHub Actions)."""
    chat = int(os.environ["JOB_CHAT"])
    mid = int(os.environ.get("JOB_MSG") or 0) or None
    back = [[{"text": "🏠 Menu", "callback_data": "menu"}]]
    try:
        hero = int(os.environ["JOB_HERO"])
        src = bnk.parse_skins(os.environ["JOB_SOURCE"], single=True)[0]
        tgts = [x for x in bnk.parse_skins(os.environ["JOB_TARGETS"]) if x != src][:MAX_TARGETS]
        bnk.make_code(hero, src)
        for x in tgts:
            bnk.make_code(hero, x)
        cfg = bnk.load_config()
        cfg["version"] = os.environ.get("JOB_VERSION") or DEFAULT_VERSION
        opts = json.loads(os.environ.get("JOB_OPTIONS") or "{}")
        for key in OPTIONS:
            if key in opts:
                cfg[key] = bool(opts[key])
        if not cfg["version"]:
            raise ValueError("no game version set")
        if not bnk.HAS_UNITYPY:
            raise ValueError("UnityPy is not installed")
    except Exception as exc:
        edit(chat, mid, f"❌ Bad job: {exc}", back)
        raise SystemExit(1)
    JOB_LOCK.acquire()
    run_job(chat, cfg, hero, src, tgts, mid)


def once():
    """Handle whatever is waiting, finish any job, then exit (for scheduled runners like GitHub Actions)."""
    tg("deleteWebhook")
    setup_commands()
    res = tg("getUpdates", {"timeout": 0})
    updates = res.get("result", [])
    if updates:                                    # confirm first: a crash never re-runs a job
        tg("getUpdates", {"offset": updates[-1]["update_id"] + 1, "timeout": 0})
    for upd in updates:
        process_update(upd)
    if JOB_THREAD is not None:
        JOB_THREAD.join()
    log(f"handled {len(updates)} update(s)")


if __name__ == "__main__":
    if "job" in sys.argv:
        job()
    elif "once" in sys.argv:
        once()
    elif "poll" in sys.argv:
        poll()
    else:
        app.run(host="0.0.0.0", port=int(os.environ.get("PORT", "7860")))
