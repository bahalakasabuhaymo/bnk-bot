#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
BNK TOOLKIT  -  Termux / Android

  1  BNK Studio      download -> analyze -> patch -> export to /saved
  2  Settings        version, cache, log

Everything except the finished banks stays in a private cache; the only
folder that ever receives files in your Download folder is  saved/ .
"""
import json
import math
import os
import re
import shutil
import struct
import sys
import threading
import time
import traceback
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

import requests

try:
    import UnityPy
    HAS_UNITYPY = True
except Exception:
    HAS_UNITYPY = False


# ══════════════════════════════════════════════════════════════════════════════
#  PATHS & CONFIG
# ══════════════════════════════════════════════════════════════════════════════
BASE_DIR = os.environ.get("BNK_BASE", "/storage/emulated/0/Download")
OUTPUT_DIR = os.path.join(BASE_DIR, "saved")                  # the only visible folder

APP_DIR = os.environ.get("BNK_HOME") or os.path.join(os.path.expanduser("~"), ".bnk_toolkit")
CACHE_DIR = os.path.join(APP_DIR, "cache")                    # private: bundles + banks + txt
LOG_PATH = os.path.join(APP_DIR, "last_run.log")
CONFIG_PATH = os.path.join(APP_DIR, "config.json")

# engine folders (used by the analysis / patch engine below)
INPUT_FOLDER = CACHE_DIR
OUTPUT_FOLDER = OUTPUT_DIR

CDN = "https://akmcdn.ml.youngjoygame.com/res_version5"
HEADERS = {
    "User-Agent": "Mozilla/5.0 (Linux; Android 10; K) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/114.0.0.0 Mobile Safari/537.36",
    "Referer": "https://moba.youngjoygame.com/",
}
FALLBACK_LANGS = ["ar", "es", "id", "ja", "pt", "ru", "th", "tr", "ms", "vi", "ko", "zh", "de", "fr", "en", "tl"]
ALL_CATEGORIES = ["show", "show_vo", "vo", "sfx", "zzp_sfx", "zzp_vo"]
MAX_WORKERS = int(os.environ.get("BNK_WORKERS", "16"))      # parallel downloads

# bundles fetched from the server (never written to your folders)
# GameResAlternative sits in the engine folder (as in the original tool).  The
# other three live in cache/bundles/, where the engine never looks: they are only
# used for the bank-name index and the entrance-sound check.
BUNDLES = {
    "GameResAlternative.unity3d": True,    # required
    "LoadResModule.unity3d": False,        # bank index / entrance evidence
    "Document.unity3d": False,             # bank index / entrance evidence
    "HeroCostume_native.unity3d": False,   # entrance evidence
}
BUNDLE_DIR = os.path.join(CACHE_DIR, "bundles")


def bundle_path(name):
    if name == "GameResAlternative.unity3d":
        return os.path.join(CACHE_DIR, name)
    return os.path.join(BUNDLE_DIR, name)

DEFAULTS = {"version": "", "keep_banks": False, "aliases": True, "semantic": True, "base": True, "cross": True, "complete": True, "last_hero": "", "last_source": "", "last_targets": ""}


def load_config():
    cfg = dict(DEFAULTS)
    legacy = [os.path.join(os.path.dirname(os.path.abspath(__file__)), ".bnk_toolkit.json")]
    for path in [CONFIG_PATH] + legacy:
        try:
            with open(path, "r", encoding="utf-8") as fh:
                data = json.load(fh)
            if isinstance(data, dict):
                cfg.update({k: v for k, v in data.items() if k in DEFAULTS})
                if path == CONFIG_PATH:
                    break
        except Exception:
            continue
    return cfg


def save_config(cfg):
    try:
        os.makedirs(APP_DIR, exist_ok=True)
        with open(CONFIG_PATH, "w", encoding="utf-8") as fh:
            json.dump(cfg, fh, indent=2)
        return True
    except Exception:
        return False


def ensure_dirs():
    try:
        os.makedirs(CACHE_DIR, exist_ok=True)
        os.makedirs(OUTPUT_DIR, exist_ok=True)
        return True
    except OSError:
        return False


# ══════════════════════════════════════════════════════════════════════════════
#  UI KIT
# ══════════════════════════════════════════════════════════════════════════════
_COLOR = not os.environ.get("NO_COLOR")


def _c(n):
    return f"\033[38;5;{n}m" if _COLOR else ""


R = "\033[0m" if _COLOR else ""
BOLD = "\033[1m" if _COLOR else ""
DIM = _c(244)        # secondary text
TXT = _c(252)        # normal text
ACC = _c(141)        # accent (violet)
ACC2 = _c(81)        # accent 2 (cyan)
GOOD = _c(114)
WARN = _c(221)
BAD = _c(203)
GRAD = [_c(n) for n in (99, 105, 111, 117, 123, 87, 81, 75)]

ANSI_RE = re.compile(r"\033\[[0-9;]*m")


def vlen(text):
    return len(ANSI_RE.sub("", text))


def term_w():
    try:
        cols = shutil.get_terminal_size((46, 24)).columns
    except Exception:
        cols = 46
    return max(36, min(cols - 1, 54))


def clear():
    os.system("cls" if os.name == "nt" else "clear")


def short(path, limit):
    path = str(path)
    return path if len(path) <= limit else "…" + path[-(limit - 1):]


def human(n):
    n = float(n)
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024


def fmt_time(sec):
    sec = int(sec)
    return f"{sec // 60}m {sec % 60:02d}s" if sec >= 60 else f"{sec}s"


def gradient(text):
    out, k = [], 0
    for ch in text:
        if ch == " ":
            out.append(ch)
            continue
        out.append(GRAD[k % len(GRAD)] + ch)
        k += 1
    return BOLD + "".join(out) + R


def _box_row(text="", w=None, align="left"):
    w = w or term_w()
    inner = w - 4
    pad = max(0, inner - vlen(text))
    if align == "center":
        left = pad // 2
        body = " " * left + text + " " * (pad - left)
    else:
        body = text + " " * pad
    return f"{ACC}│{R} {body} {ACC}│{R}"


def header(title, subtitle="", chips=()):
    clear()
    w = term_w()
    print(f"{ACC}╭{'─' * (w - 2)}╮{R}")
    print(_box_row("", w))
    print(_box_row(gradient(" ".join(title.upper()).replace("   ", "  ")), w, "center"))
    if subtitle:
        print(_box_row(f"{DIM}{subtitle}{R}", w, "center"))
    print(_box_row("", w))
    if chips:
        print(f"{ACC}├{'─' * (w - 2)}┤{R}")
        for label, value in chips:
            print(_box_row(f"{DIM}{label:<9}{R}{value}", w))
    print(f"{ACC}╰{'─' * (w - 2)}╯{R}")


def section(title):
    w = term_w()
    rest = max(2, w - 6 - len(title))
    print(f"\n {ACC}◆{R} {BOLD}{TXT}{title}{R} {DIM}{'─' * rest}{R}")


def ok(msg, extra=""):
    print(f"  {GOOD}✓{R} {TXT}{msg}{R}" + (f"  {DIM}{extra}{R}" if extra else ""))


def warn(msg, extra=""):
    print(f"  {WARN}!{R} {TXT}{msg}{R}" + (f"  {DIM}{extra}{R}" if extra else ""))


def err(msg, extra=""):
    print(f"  {BAD}✗{R} {TXT}{msg}{R}" + (f"  {DIM}{extra}{R}" if extra else ""))


def info(msg):
    print(f"  {DIM}• {msg}{R}")


def card(lines, color=None):
    """A small rounded card for summaries / errors."""
    color = color or ACC2
    w = term_w()
    print(f"{color}╭{'─' * (w - 2)}╮{R}")
    for line in lines:
        print(f"{color}│{R} " + line + " " * max(0, w - 4 - vlen(line)) + f" {color}│{R}")
    print(f"{color}╰{'─' * (w - 2)}╯{R}")


def bar(done, total, width=18):
    total = max(1, total)
    frac = min(1.0, done / total)
    filled = int(round(frac * width))
    return f"{ACC}{'█' * filled}{DIM}{'░' * (width - filled)}{R} {TXT}{int(frac * 100):>3}%{R}"


class Abort(Exception):
    pass


def ask(label, default=None):
    suffix = f" {DIM}[{default}]{R}" if default else ""
    try:
        val = input(f"\n {ACC2}›{R} {TXT}{label}{R}{suffix}{DIM}:{R} ").strip()
    except EOFError:
        raise Abort()
    return val or (default or "")


def pause():
    try:
        input(f"\n {DIM}Press Enter to continue…{R}")
    except (EOFError, KeyboardInterrupt):
        pass


class Live:
    """One animated status line (spinner + text) that never garbles normal prints."""
    FRAMES = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"

    def __init__(self):
        self._text = ""
        self._active = False
        self._lock = threading.Lock()
        self._thread = None
        self._t0 = 0.0
        self._i = 0

    def _draw(self):
        width = term_w() - 6
        text = self._text
        if vlen(text) > width:
            text = text[: width - 1] + "…"
        frame = self.FRAMES[self._i % len(self.FRAMES)]
        sys.stdout.write(f"\r\033[K  {ACC2}{frame}{R} {TXT}{text}{R}")
        sys.stdout.flush()

    def _loop(self):
        while self._active:
            with self._lock:
                if self._active:
                    self._i += 1
                    self._draw()
            time.sleep(0.09)

    def start(self, text):
        self._text = text
        self._t0 = time.time()
        if not sys.stdout.isatty():
            return
        self._active = True
        self._thread = threading.Thread(target=self._loop, daemon=True)
        self._thread.start()

    def update(self, text):
        self._text = text

    def stop(self):
        was = self._active
        self._active = False
        if self._thread:
            self._thread.join(timeout=0.5)
            self._thread = None
        if was:
            sys.stdout.write("\r\033[K")
            sys.stdout.flush()
        return time.time() - self._t0


LIVE = Live()


def step(text, fn):
    """Run fn() under a spinner. Returns fn's result; re-raises its errors."""
    LIVE.start(text)
    try:
        return fn()
    finally:
        LIVE.stop()


# ══════════════════════════════════════════════════════════════════════════════
#  HERO / SKIN CODES
# ══════════════════════════════════════════════════════════════════════════════
def make_code(hero, skin):
    """Hero (1-999) + skin (1-99) -> the game's bank code."""
    hero, skin = int(hero), int(skin)
    if not 1 <= hero <= 999:
        raise ValueError("Hero must be between 1 and 999.")
    if not 1 <= skin <= 99:
        raise ValueError("Skin must be between 1 and 99.")
    if skin < 10:
        if hero < 100:
            return f"1{hero:02d}{skin}"          # hero 47, skin 1  -> 1471
        if hero <= 199:
            return f"2{hero - 100:02d}{skin}"    # hero 127, skin 1 -> 2271
        return f"1{hero:03d}{skin:02d}"          # hero 200+        -> 6 digits
    if hero < 100:
        return f"10{hero:02d}{skin:02d}"         # hero 44, skin 10 -> 104410
    return f"1{hero:03d}{skin:02d}"              # hero 103, skin 11 -> 110311


def hero_of_code(code):
    """Inverse of make_code: bank code -> hero number (or None)."""
    code = str(code).strip()
    if not code.isdigit():
        return None
    if len(code) == 4:
        return int(code) // 10 - 100
    if len(code) == 6:
        return int(code) // 100 - 1000
    return None


def parse_skins(raw, single=False):
    tokens = [t for t in re.split(r"[,\s;]+", str(raw or "").strip()) if t]
    out = []
    for tok in tokens:
        if not tok.isdigit() or not 1 <= int(tok) <= 99:
            raise ValueError(f"'{tok}' is not a skin between 1 and 99.")
        val = int(tok)
        if val not in out:
            out.append(val)
    if not out:
        raise ValueError("Enter at least one skin number.")
    if single and len(out) != 1:
        raise ValueError("Enter exactly one source skin.")
    return out


def ask_hero():
    while True:
        raw = ask("Hero number  (1-999)")
        if raw.isdigit() and 1 <= int(raw) <= 999:
            return int(raw)
        err("Hero must be a number from 1 to 999.")


def ask_skins(label, single=False):
    while True:
        try:
            return parse_skins(ask(label), single)
        except ValueError as exc:
            err(str(exc))


# ══════════════════════════════════════════════════════════════════════════════
#  SERVER DATA  (bundles + banks are fetched into the private cache)
# ══════════════════════════════════════════════════════════════════════════════
def _session():
    s = requests.Session()
    s.headers.update(HEADERS)
    # the default pool keeps only 10 connections, so with 16+ threads most of them were thrown away and
    # re-opened (a new TLS handshake per file). One pooled connection per worker removes that cost.
    adapter = requests.adapters.HTTPAdapter(pool_connections=4, pool_maxsize=max(MAX_WORKERS, 8) + 4, max_retries=0)
    s.mount("https://", adapter)
    s.mount("http://", adapter)
    return s


def cache_stamp_ok(version):
    try:
        with open(os.path.join(CACHE_DIR, ".version"), "r") as fh:
            return fh.read().strip() == version
    except OSError:
        return False


def prepare_cache(version):
    """Wipe the cache when the game version changed."""
    os.makedirs(CACHE_DIR, exist_ok=True)
    if not cache_stamp_ok(version):
        for name in os.listdir(CACHE_DIR):
            path = os.path.join(CACHE_DIR, name)
            shutil.rmtree(path, ignore_errors=True) if os.path.isdir(path) else _silent_remove(path)
        with open(os.path.join(CACHE_DIR, ".version"), "w") as fh:
            fh.write(version)


def _silent_remove(path):
    try:
        os.remove(path)
    except OSError:
        pass


def fetch_bundles(version):
    """Make sure every bundle is in the private cache. Returns {name: path|None}."""
    out, total = {}, 0
    s = _session()

    def one(name):
        path = bundle_path(name)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        if os.path.isfile(path) and os.path.getsize(path) > 1024:
            return name, path, os.path.getsize(path), "cached"
        urls = [f"{CDN}/{version}/Document/android/{name}"]
        for url in urls:
            for _try in range(2):
                try:
                    r = s.get(url, timeout=40)
                    if r.status_code == 200 and len(r.content) > 1024:
                        with open(path, "wb") as fh:
                            fh.write(r.content)
                        return name, path, len(r.content), "server"
                    break
                except Exception:
                    time.sleep(0.4)
        return name, None, 0, "missing"

    with ThreadPoolExecutor(max_workers=len(BUNDLES)) as ex:
        for name, path, size, origin in ex.map(one, list(BUNDLES)):
            out[name] = path
            total += size
    s.close()
    return out, total


def index_bnk_names(paths):
    """Every .bnk filename the game documents mention."""
    rx = re.compile(rb"[A-Za-z0-9_.-]+\.bnk")
    found = set()

    def feed(buf):
        for m in rx.findall(buf):
            try:
                fn = m.decode("ascii").split("/")[-1]
                if len(fn) >= 6:
                    found.add(fn)
            except Exception:
                pass

    for path in paths:
        if not path:
            continue
        try:
            with open(path, "rb") as fh:
                raw = fh.read()
        except OSError:
            continue
        feed(raw)
        if HAS_UNITYPY:
            try:
                env = UnityPy.load(raw)
                for obj in env.objects:
                    try:
                        feed(obj.get_raw_data())
                    except Exception:
                        continue
            except Exception:
                pass
    return sorted(found)


def filter_bnks_for_code(index, code):
    rx = re.compile(rf"(?:^|_){re.escape(str(code))}(?:_|\.)")
    # only real audio banks (sfx_ / vo_ / show_ / show_vo_, optionally zzp_): animation and
    # other banks that merely carry the code (BattleAni_1537_32163 ...) are never audio sources
    return [fn for fn in index if rx.search(fn) and _bnk_category_from_filename(fn)]


def fallback_names(category, code, langs=True):
    names = [f"{category}_{code}.2021.bnk"]
    if langs:
        names += [f"{category}_{code}_m_{lang}.2021.bnk" for lang in FALLBACK_LANGS]
    return names


def _download_one(session, version, filename, out_dir):
    out_file = os.path.join(out_dir, filename)
    urls = [
        f"{CDN}/{version}/Audio/android/{filename}",
        f"{CDN}/{version}/Audio/android/Audio/Android/{filename}",
    ]
    for url in urls:
        for _try in range(2):                      # retry only on network errors
            try:
                res = session.get(url, timeout=12)
            except Exception:
                time.sleep(0.3)
                continue
            if res.status_code == 200 and len(res.content) > 512:
                with open(out_file, "wb") as fh:
                    fh.write(res.content)
                return filename, len(res.content)
            break                                  # 404 etc: try next URL
    return filename, None


def download_banks(version, filenames, out_dir, label, progress=True):
    files = list(dict.fromkeys(filenames))
    got = []
    if not files:
        return got
    os.makedirs(out_dir, exist_ok=True)
    session = _session()
    done = 0
    with ThreadPoolExecutor(max_workers=MAX_WORKERS) as ex:
        futs = [ex.submit(_download_one, session, version, fn, out_dir) for fn in files]
        for fut in as_completed(futs):
            fn, size = fut.result()
            done += 1
            if size is not None:
                got.append((fn, size))
            if progress:
                LIVE.update(f"{label}   {bar(done, len(files), 14)}   {DIM}{len(got)} found{R}")
    session.close()
    return got


def code_has_banks(code):
    folder = os.path.join(CACHE_DIR, str(code))
    for _d, _s, files in os.walk(folder):
        if any(f.lower().endswith(".bnk") for f in files):
            return True
    return False


def fetch_code_banks(version, hero, skin, index):
    """Download every bank of hero/skin. Returns (code, file_count, bytes, fell_back)."""
    code = make_code(hero, skin)
    if code_has_banks(code):
        total = sum(os.path.getsize(os.path.join(d, f)) for d, _s, fs in os.walk(os.path.join(CACHE_DIR, code)) for f in fs)
        count = sum(len(fs) for _d, _s, fs in os.walk(os.path.join(CACHE_DIR, code)))
        return code, count, total, False
    code_dir = os.path.join(CACHE_DIR, code, "Audio", "android")
    os.makedirs(code_dir, exist_ok=True)

    wanted = filter_bnks_for_code(index, code)
    for cat in ALL_CATEGORIES:
        core = f"{cat}_{code}.2021.bnk"
        if core not in wanted:
            wanted.append(core)
    if len(wanted) <= len(ALL_CATEGORIES):         # index had nothing: guess language banks
        for cat in ("show_vo", "vo", "zzp_vo"):
            for cand in fallback_names(cat, code):
                if cand not in wanted:
                    wanted.append(cand)

    got = download_banks(version, wanted, code_dir, f"Banks · {code}")
    names = {fn for fn, _ in got}

    fell_back = False
    if skin > 1:                                   # borrow missing categories from skin 1
        base = make_code(hero, 1)
        missing = [c for c in ALL_CATEGORIES if not any(n.startswith(f"{c}_{code}") for n in names)]
        if missing:
            cand = filter_bnks_for_code(index, base)
            if not cand:
                for cat in ALL_CATEGORIES:
                    cand += fallback_names(cat, base, langs=(cat in {"show_vo", "vo", "zzp_vo"}))
            cand = [fn for fn in cand if any(fn.startswith(f"{c}_{base}") for c in missing)]
            extra = download_banks(version, cand, code_dir, f"Banks · {code} (base)")
            if extra:
                got.extend(extra)
                fell_back = True
    return code, len(got), sum(s for _f, s in got), fell_back


def clean_work(codes, keep_banks):
    """Remove generated txt files and (optionally) downloaded banks."""
    for code in codes:
        _silent_remove(os.path.join(CACHE_DIR, f"{code}.txt"))
        if not keep_banks:
            shutil.rmtree(os.path.join(CACHE_DIR, str(code)), ignore_errors=True)


def dir_size(path):
    total = 0
    for d, _s, fs in os.walk(path):
        for f in fs:
            try:
                total += os.path.getsize(os.path.join(d, f))
            except OSError:
                pass
    return total


# ══════════════════════════════════════════════════════════════════════════════
#  ENGINE  (EventID analysis + bank patching)
# ══════════════════════════════════════════════════════════════════════════════
class Fore:
    """Engine messages carry no colour; they go to the run log only."""
    RESET = CYAN = GREEN = YELLOW = RED = MAGENTA = WHITE = ''
    LIGHTCYAN_EX = LIGHTGREEN_EX = LIGHTYELLOW_EX = LIGHTRED_EX = ''
    LIGHTMAGENTA_EX = LIGHTWHITE_EX = LIGHTBLACK_EX = LIGHTBLUE_EX = ''


_ALIAS_ENABLED = True
_SEMANTIC_ENABLED = True
_BASE_ENABLED = True
_CROSS_ENABLED = True
_LOW_ENABLED = True            # _low copies are always generated
_RELAXED_VALIDATION = False
_ENGINE_SINK = None


def _elog(*args, **kwargs):
    if _ENGINE_SINK is not None:
        try:
            _ENGINE_SINK(" ".join(str(a) for a in args))
        except Exception:
            pass


_BNK_KNOWN_HASH_CACHE = {}
_GENERATOR_LOADRES_BNK_OWNERSHIP = {}

import struct  # noqa: E402,F811  (engine uses it at module level)



# ══════════════════════════════════════════════════════════════════════════════
#  ENGINE FUNCTIONS
# ══════════════════════════════════════════════════════════════════════════════
def get_hash(name):
    """Return the 32-bit FNV-1a hash used by the BNK EventID patcher."""
    value = 2166136261
    for char in str(name).lower():
        value = value * 16777619 & 4294967295
        value ^= ord(char)
    return value


def _akm_parse_loadresmodule(file_path):
    """Parse LoadResModule using the same binary layout."""
    import io as _io
    from struct import unpack as _unpack
    with open(file_path, 'rb') as fh:
        stream = _io.BytesIO(fh.read())
    first4 = stream.read(4)
    if len(first4) != 4:
        raise ValueError('LoadResModule is too small or invalid.')
    mulongtable_size, = _unpack('<I', first4)
    marker_pos = stream.getvalue().find(b'$mulonggame_table_1')
    if marker_pos == -1 or not mulongtable_size:
        raise ValueError("Could not find '$mulonggame_table_1' marker")
    block_per_mulong = (marker_pos - 4) // mulongtable_size
    if block_per_mulong < 8:
        raise ValueError('LoadResModule layout is invalid.')
    data = []
    for i in range(mulongtable_size):
        row = {'index': i}
        row['Head'], = _unpack('<I', stream.read(4))
        row['Type'], = _unpack('<I', stream.read(4))
        count = block_per_mulong // 4 - 2
        row['what'] = list(_unpack(f'<{count}I', stream.read(block_per_mulong - 8)))
        data.append(row)
    for row in data:
        stream.read(21)
        row['size'], = _unpack('<I', stream.read(4))
        stream.read(8)
        items = []
        for i in range(row['size']):
            name_len_raw = stream.read(1)
            if len(name_len_raw) != 1:
                raise ValueError('LoadResModule is truncated (name length).')
            name_len = name_len_raw[0]
            items.append({'index': i, 'name': stream.read(name_len).decode(errors='ignore')})
        stream.read(4)
        size_raw = stream.read(4)
        if len(size_raw) != 4:
            raise ValueError('LoadResModule is truncated (data table).')
        size, = _unpack('<I', size_raw)
        stream.read(size * 8)
        row['data'] = items
    return {'mulong_table_size': mulongtable_size, 'mulong_data': data}


def _akm_bnk_identity(resource_name):
    """Return ``(family, code, has_version)`` for an AKMCDN BNK filename.

    The parser accepts both the real LoadResModule form
    ``family_<code>.<version>.bnk`` and a bare intermediate form
    ``family_<code>.bnk``.
    """
    name = str(resource_name or '').strip()
    if not name.casefold().endswith('.bnk'):
        return None
    match = re.match(r'^(?P<family>.+)_(?P<code>\d{6}|\d{4})(?:\.(?P<version>[^./]+))?\.bnk$', name, flags=re.IGNORECASE)
    if not match:
        return None
    family = match.group('family').strip('_').casefold()
    code = match.group('code')
    return family or None, code, bool(match.group('version'))


def _akm_bnk_is_zzp_family(family):
    family = str(family or '').casefold()
    return family == 'zzp' or family.startswith('zzp_') or family.startswith('zzp1_') or family.startswith('zzp2_')


def _akm_bnk_is_vo_egg_family(family):
    """Return True for every VO-EGG BNK family variant.

    LoadResModule can encode egg banks with additional relationship tokens in
    the family portion, e.g. ``vo_egg_1797_1791.<version>.bnk``. Therefore an
    exact equality check against ``vo_egg`` is insufficient; every family
    beginning with ``vo_egg_`` is still an egg bank and must never be inherited
    from base/default.
    """
    family = str(family or '').casefold().strip()
    return family == 'vo_egg' or family.startswith('vo_egg_')


def _generator_make_hero_skin_code(hero_id, skin_id):
    """Build the canonical Hero+Skin compound code used by the game."""
    try:
        hero = int(str(hero_id).strip())
        skin = int(str(skin_id).strip())
    except (TypeError, ValueError):
        raise ValueError('Hero/skin must be numeric.')
    if hero < 1 or hero > 999:
        raise ValueError('Hero must be 1-999.')
    if skin < 1 or skin > 99:
        raise ValueError('Skin must be 1-99.')
    if skin < 10:
        if hero < 100:
            return f'1{hero:02d}{skin}'
        if hero <= 199:
            return f'2{hero - 100:02d}{skin}'
        # Hero 200+ uses the six-digit family even when the skin is single-digit.
        return f'1{hero:03d}{skin:02d}'
    if hero < 100:
        return f'10{hero:02d}{skin:02d}'
    return f'1{hero:03d}{skin:02d}'


def _generator_decode_hero_skin_code(code):
    """Decode a canonical Hero+Skin compound code into (hero, skin)."""
    digits = str(code or '').strip()
    if not digits.isdigit():
        return None
    if len(digits) == 4 and digits.startswith('2'):
        return (100 + int(digits[1:3]), int(digits[3:]))
    if len(digits) >= 6 and digits.startswith('1') and not digits.startswith('10'):
        return (int(digits[1:4]), int(digits[4:]))
    if len(digits) >= 6 and digits.startswith('10'):
        return (int(digits[2:4]), int(digits[4:]))
    if len(digits) >= 4 and digits.startswith('1'):
        return (int(digits[1:3]), int(digits[3:]))
    return None


def _generator_base_code_for_selected_code(code):
    decoded = _generator_decode_hero_skin_code(code)
    if not decoded:
        return None
    hero, _skin = decoded
    try:
        return _generator_make_hero_skin_code(hero, 1)
    except ValueError:
        return None


def _generator_clean_eventid_noise_legacy(events, relevant_codes=None):
    """Clean only a PROVEN uniform one-codepoint suffix on BASE/DEFAULT IDs.

    Rule for the automatic Script Generator cleanup:
      * determine the canonical BASE/DEFAULT code(s) for the selected code(s);
      * inspect EVERY matching BASE/DEFAULT EventID occurrence in that event map;
      * a trailing character is noise ONLY when every BASE/DEFAULT occurrence has
        exactly one trailing codepoint and that codepoint is identical across the
        entire BASE/DEFAULT set;
      * the repeated character may be a lowercase/uppercase letter, a digit, an
        underscore, punctuation, or another Unicode codepoint; case is preserved;
      * any real skin-specific EventID is never stripped.

    This intentionally does NOT guess from a character that merely appears in
    some EventIDs.  Partial repetition is not enough.
    """
    raw = [str(e or '').strip() for e in (events or []) if str(e or '').strip()]
    if not raw:
        return []

    selected = {
        str(c).lstrip('0') or '0'
        for c in (relevant_codes or [])
        if str(c).strip().isdigit()
    }
    base_codes = set()
    for code in selected:
        base = _generator_base_code_for_selected_code(code)
        if base:
            base_codes.add(base)
    if not base_codes:
        return raw

    # Capture the complete EventID while keeping every post-code character.
    pat = re.compile(r'(?i)^(Play|Stop)_(?:(show_vo|show|vo|sfx)_)?(\d{3,})(.*)$')
    extra_pat = re.compile(r'(?i)^(Play|Stop)_(show_vo|show|vo|sfx)__(\d{3,})(.*)$')
    cleaned = list(raw)

    # Existing two-underscore separator cleanup remains, but only when it is
    # present on ALL BASE/DEFAULT occurrences.  This is independent from the
    # one-character trailing-noise detector.
    base_records = []
    for idx, value in enumerate(raw):
        m = pat.fullmatch(value)
        extra = extra_pat.fullmatch(value) if not m else None
        if m:
            code = str(m.group(3)).lstrip('0') or '0'
            if code in base_codes:
                base_records.append((idx, 'normal', m))
        elif extra:
            code = str(extra.group(3)).lstrip('0') or '0'
            if code in base_codes:
                base_records.append((idx, 'extra', extra))

    total_base = len(base_records)
    if total_base:
        extra_count = sum(1 for _idx, kind, _m in base_records if kind == 'extra')
        if extra_count == total_base:
            for idx, _kind, m in base_records:
                cleaned[idx] = f'{m.group(1)}_{m.group(2)}_{m.group(3)}{m.group(4) or ""}'

    # Re-scan AFTER the double-separator normalization. The trailing detector is
    # deliberately global over the entire BASE/DEFAULT set.
    base_rows = []
    for idx, value in enumerate(cleaned):
        m = pat.fullmatch(value)
        if not m:
            continue
        code = str(m.group(3)).lstrip('0') or '0'
        if code in base_codes:
            base_rows.append((idx, m, m.group(4) or ''))

    if total_base >= 2 and len(base_rows) == total_base:
        tails = [tail for _idx, _m, tail in base_rows]
        # The noise is ONE FINAL CODEPOINT, not the whole action tail.
        # Example: ``Play_1881_atk_`` -> semantic tail ``_atk`` + marker ``_``.
        # Every BASE/DEFAULT occurrence must end in the exact same codepoint.
        if tails and all(tail for tail in tails):
            markers = [tail[-1] for tail in tails]
            noise = markers[0]
            # Do not casefold: 'a' and 'A' are different markers.  A character
            # repeated in only some BASE events is NOT a prefix/noise marker.
            if noise and all(marker == noise for marker in markers):
                for idx, _m, _tail in base_rows:
                    # Remove exactly the final codepoint from the ORIGINAL spelling;
                    # this preserves omitted category prefixes such as Play_1881_atk.
                    cleaned[idx] = cleaned[idx][:-1]
                _elog(
                    Fore.LIGHTCYAN_EX
                    + f'[BNK AUTO PREFIX] BASE {sorted(base_codes, key=str)[0]}: '
                      f'uniform trailing marker {noise!r} removed from {len(base_rows)} EventID(s).'
                )

    # IMPORTANT: nonnumeric/alphanumeric DEFAULT anchors are valid EventID
    # identities and must participate in the same automatic cleanup rule.
    # Example:
    #   Play_sl_atkP       -> Play_101712_atk
    #   Play_sl_atkedP     -> Play_101712_atked
    #   Play_xfdj_atkP     -> Play_101712_skill01_01cast
    # The letters (sl/xfdj/jgjs/gh) are the DEFAULT identifier; only the
    # proven uniform trailing marker (P here) is removed.  A nonnumeric anchor
    # is recognized by the same adjacency rule as the original duplicate-aware
    # pair builder: it must be immediately before a selected-code EventID and
    # remain in the same category (or otherwise be a valid coded anchor).
    for selected_code in selected:
        anchor_indices = []
        for idx in range(1, len(cleaned)):
            selected_event = cleaned[idx]
            event_code = _bnk_event_code(selected_event)
            if event_code != selected_code:
                continue

            event_category = _bnk_event_category(selected_event)
            if event_category in {'show', 'show_vo'}:
                continue

            anchor = cleaned[idx - 1]
            anchor_code = _bnk_event_code(anchor)
            if anchor_code == selected_code:
                # A selected-code self occurrence is never a DEFAULT anchor.
                continue

            # This branch is specifically for nonnumeric/alphanumeric anchors.
            # Keep numeric BASE cleanup governed by the numeric BASE-family
            # rule above; do not change that established behavior.
            if anchor_code is None:
                anchor_category = _bnk_event_category(anchor)
                if anchor_category == event_category:
                    anchor_indices.append(idx - 1)

        if len(anchor_indices) < 2:
            continue

        tails = [cleaned[idx][-1] for idx in anchor_indices if cleaned[idx]]
        if len(tails) != len(anchor_indices) or not tails:
            continue

        marker = tails[0]
        # Exact, case-sensitive comparison.  Only one final codepoint is
        # removed; the nonnumeric identifier itself is preserved unchanged.
        if not marker or any(ch != marker for ch in tails):
            continue

        for idx in anchor_indices:
            cleaned[idx] = cleaned[idx][:-1]
        _elog(
            Fore.LIGHTCYAN_EX
            + f'[BNK AUTO PREFIX] NONNUMERIC DEFAULT: uniform trailing marker {marker!r} '
              f'removed from {len(anchor_indices)} EventID(s).'
        )

    return cleaned


def _generator_clean_code_event_map(code_events, selected_codes):
    """Copy the GameRes event map and clean only selected-code BASE anchors."""
    selected = [str(c).strip() for c in selected_codes or [] if str(c).strip()]
    cleaned = {str(code): list(events or []) for code, events in (code_events or {}).items()}
    # Include selected codes plus their canonical BASE codes in the scan context.
    for code in list(selected):
        base = _generator_base_code_for_selected_code(code)
        if base and base not in selected:
            selected.append(base)
    for code in list(cleaned):
        cleaned[code] = _generator_clean_eventid_noise(cleaned[code], relevant_codes=selected)
    return cleaned


def _generator_pick_gameres_auto(preferred_parent=None):
    """Find GameResAlternative without any Script Generator selection prompt."""
    roots = []
    if preferred_parent:
        roots.append(os.path.abspath(preferred_parent))
    roots.append(os.path.abspath(INPUT_FOLDER))
    matches = []
    seen = set()
    for root in roots:
        if root in seen or not os.path.isdir(root):
            continue
        seen.add(root)
        for dirpath, _dirs, files in os.walk(root):
            for name in files:
                if name.casefold() == 'gameresalternative.unity3d':
                    rel = os.path.relpath(os.path.join(dirpath, name), INPUT_FOLDER).replace(os.sep, '/')
                    matches.append(rel)
    matches = sorted(set(matches), key=lambda x: (x.count('/'), x.casefold()))
    if not matches:
        return None
    roots_only = [x for x in matches if '/' not in x]
    return roots_only[0] if roots_only else matches[0]


def _generator_herocostume_show_events_for_code(records, owner_code, fallback_events=None):
    """Resolve integrated Script Generator Show/Show_VO without changing standalone BNK.

    Priority is evaluated independently for ``show`` and ``show_vo``:
      1) exact EventID inside the selected HeroCostume OWNER block;
      2) any other Show/Show_VO inside that selected OWNER block (block-local
         fallback, preserving legitimate shared/default EventIDs);
      3) exact numeric EventID code anywhere in HeroCostume;
      4) exact numeric EventID code in the selected GameRes fallback;
      5) canonical BASE/DEFAULT EventID in HeroCostume;
      6) canonical BASE/DEFAULT EventID in GameRes.

    Crucially, BASE fallback is NOT allowed to run before exact HeroCostume code
    matching.  This fixes SOURCE 104410 -> TARGET 1441, where HeroCostume has
    ``Hero4410_add -> Play_show_104410`` but the canonical base is 1441.
    """
    wanted = str(owner_code or '').strip().lstrip('0') or '0'
    if not wanted:
        return []
    records = list(records or [])
    fallback_events = list(fallback_events or [])

    def sig(event):
        info = _bnk_herocostume_event_signature(event)
        return info if info and info[0] in {'show', 'show_vo'} else None

    def norm_code(value):
        return str(value or '').strip().lstrip('0') or '0'

    def base_code_for(code):
        decoded = _generator_decode_hero_skin_code(code)
        if not decoded:
            return None
        hero, _skin = decoded
        try:
            return _generator_make_hero_skin_code(hero, 1)
        except ValueError:
            return None

    def category(events, wanted_category, code=None):
        wanted_code = norm_code(code) if code is not None else None
        out = []
        for item in events:
            event = item.get('event') if isinstance(item, dict) else item
            info = sig(event)
            if not info or info[0] != wanted_category:
                continue
            if wanted_code is not None and norm_code(info[1]) != wanted_code:
                continue
            out.append(event)
        return out

    def owner_category(wanted_category):
        return [
            item.get('event')
            for item in records
            if isinstance(item, dict)
            and norm_code(item.get('owner_code')) == wanted
            and (sig(item.get('event')) or (None, None, None))[0] == wanted_category
            and item.get('event')
        ]

    base_code = base_code_for(wanted)
    selected = []
    for wanted_category in ('show', 'show_vo'):
        # 1) Exact selected code inside the selected HeroCostume owner block.
        own_exact = [
            event for event in owner_category(wanted_category)
            if norm_code((sig(event) or (None, None, None))[1]) == wanted
        ]
        if own_exact:
            selected.extend(own_exact)
            continue

        # 2) Block-local fallback.  This intentionally wins over unrelated
        # global records for cases where Show_VO uses the hero/default code.
        own_any = owner_category(wanted_category)
        if own_any:
            selected.extend(own_any)
            continue

        # 3) Exact requested EventID code anywhere in HeroCostume.  Do this
        # BEFORE canonical-base fallback: 104410 must never collapse to 1441.
        exact_hc = category(records, wanted_category, wanted)
        if exact_hc:
            selected.extend(exact_hc)
            continue

        # 4) Exact requested EventID in selected GameRes fallback.
        exact_gr = category(fallback_events, wanted_category, wanted)
        if exact_gr:
            selected.extend(exact_gr)
            continue

        if base_code:
            # 5) Canonical BASE/DEFAULT in HeroCostume.
            base_hc = category(records, wanted_category, base_code)
            if base_hc:
                selected.extend(base_hc)
                continue
            # 6) Canonical BASE/DEFAULT in selected GameRes fallback.
            base_gr = category(fallback_events, wanted_category, base_code)
            if base_gr:
                selected.extend(base_gr)
                continue

    return selected


def _generator_auto_generate_eventid_txts(shared_context, mode_name):
    """Build Script Generator EventID TXT files automatically; no BNK prompts."""
    if not isinstance(shared_context, dict):
        return []
    source_code = str(shared_context.get('source') or '').strip()
    target_codes = [str(x).strip() for x in shared_context.get('targets') or [] if str(x).strip()]
    if not source_code or not target_codes:
        return []

    language_mode = 'FREE' if str(mode_name or '').casefold() == 'free' else 'VIP'
    gr_rel = _generator_pick_gameres_auto()
    if not gr_rel:
        _elog(Fore.LIGHTYELLOW_EX + '[BNK AUTO TXT] GameResAlternative.unity3d not found -> skipped.')
        return []
    full_path = os.path.join(INPUT_FOLDER, gr_rel)
    try:
        assets = _bnk_gameres_byte_assets(full_path)
    except Exception as exc:
        _elog(Fore.LIGHTRED_EX + f'[BNK AUTO TXT] Cannot read GameResAlternative: {exc}')
        return []
    if not assets:
        _elog(Fore.LIGHTYELLOW_EX + '[BNK AUTO TXT] No gameresalternativeNNN.bytes assets -> skipped.')
        return []

    code_events = {
        str(code): _bnk_extract_play_events_from_assets(assets[code])
        for code in assets
    }
    _raw_code_events = {k: list(v) for k, v in code_events.items()}
    code_events = _generator_clean_code_event_map(code_events, [source_code] + target_codes)
    loadres_path_auto = _bnk_find_loadresmodule_file(preferred_parent=os.path.dirname(full_path))
    loadres_ownership = (_bnk_build_loadres_bnk_ownership_map(loadres_path_auto) if loadres_path_auto else {})
    if not loadres_ownership:
        loadres_ownership = globals().get('_GENERATOR_LOADRES_BNK_OWNERSHIP', {}) or {}

    # Integrated BNK TXT is regenerated every run. Remove any old target TXT
    # copies from source/ first so stale EventID files can never survive a new run.
    for _old_txt_code in dict.fromkeys(target_codes):
        _old_txt = Path(INPUT_FOLDER) / f'{_old_txt_code}.txt'
        if _old_txt.is_file():
            try:
                _old_txt.unlink()
                _elog(Fore.LIGHTYELLOW_EX + f'[BNK AUTO TXT] Removed old TXT: {_old_txt.as_posix()}')
            except OSError as _exc:
                _elog(Fore.LIGHTYELLOW_EX + f'[BNK AUTO TXT] Could not remove old TXT {_old_txt.name}: {_exc}')

    hc_path = _bnk_find_herocostume_file(preferred_parent=os.path.dirname(full_path))
    hc_records = _bnk_extract_herocostume_show_records(hc_path, wanted_codes=None) if hc_path else []

    source_events_all = list(code_events.get(source_code, []))
    source_events = _bnk_scope_events_to_code(source_events_all, source_code)
    pending_source_hc = []
    source_folder = _bnk_find_code_folder(source_code, preferred_parent=os.path.dirname(full_path))
    alias_index = _bnk_build_physical_event_alias_index(code_events)
    source_known = _bnk_physical_scan_known_events(source_events, alias_index)
    source_scan = _bnk_scan_eventids_in_folder(source_folder, known_events=source_known, scan_code=source_code, loadres_ownership=loadres_ownership, verbose=True) if source_folder else []
    source_owned_scans = _bnk_physical_owned_normal_scans(source_scan, source_code, loadres_ownership=loadres_ownership)
    source_actual = _bnk_collect_scanned_eventids(source_owned_scans)
    source_physical_enforced = bool(source_owned_scans) and not _RELAXED_VALIDATION
    if source_physical_enforced:
        source_accepted, source_rejected, source_categories, _owned, _verify = _bnk_validate_gameres_events_against_physical(
            source_code, source_events, source_folder, scans=source_scan, loadres_ownership=loadres_ownership
        )
        source_events = _bnk_restore_scoped_anchor_context(source_events, source_code, source_accepted)
        if source_rejected:
            _elog(Fore.LIGHTYELLOW_EX + f'[BNK AUTO VERIFY] SOURCE {source_code}: rejected {len(source_rejected)} GameRes EventID(s) without physical BNK confirmation.')
    else:
        source_categories = set()
    if not source_events:
        source_hc = _generator_herocostume_show_events_for_code(hc_records, source_code, fallback_events=[])
        if source_hc:
            pending_source_hc = list(source_hc)
        elif source_code in assets:
            fallback = _bnk_extract_show_only_fallback_from_assets(assets[source_code], source_code)
            if fallback:
                source_events_all = list(fallback)
                source_events = list(fallback)
    if not source_events and not pending_source_hc:
        _elog(Fore.LIGHTYELLOW_EX + f'[BNK AUTO TXT] SOURCE {source_code}: no EventIDs found.')
        return []

    generated = []
    for target_code in target_codes:
        target_events_raw = list(code_events.get(target_code, [])) if target_code in code_events else None
        target_events = _bnk_scope_events_to_code(target_events_raw, target_code) if target_events_raw is not None else None
        # Reverse TARGET->BASE/DEFAULT must use the cleaned GameRes structure,
        # even when physical-BNK verification later rejects individual TARGET IDs.
        target_reverse_gameres_events = list(target_events) if target_events is not None else []
        target_folder = _bnk_find_code_folder(target_code, preferred_parent=os.path.dirname(full_path))
        target_scan_seed = list(target_events or [])
        for _src_event in source_events or []:
            _derived = _bnk_derive_target_event_from_source(_src_event, source_code, target_code)
            if _derived:
                target_scan_seed.append(_derived)
        target_known = _bnk_physical_scan_known_events(target_scan_seed, alias_index) if target_events is not None else []
        target_scan = _bnk_scan_eventids_in_folder(target_folder, known_events=target_known, scan_code=target_code, loadres_ownership=loadres_ownership, verbose=True) if target_folder else []
        target_owned_scans = _bnk_physical_owned_normal_scans(target_scan, target_code, loadres_ownership=loadres_ownership)
        target_actual = _bnk_collect_scanned_eventids(target_owned_scans)
        target_physical_enforced = bool(target_owned_scans) and not _RELAXED_VALIDATION
        if target_events is not None and target_physical_enforced:
            target_accepted, target_rejected, target_categories, _owned, _verify = _bnk_validate_gameres_events_against_physical(
                target_code, target_events, target_folder, scans=target_scan
            )
            target_events = _bnk_restore_scoped_anchor_context(target_events, target_code, target_accepted)
            if target_rejected:
                _elog(Fore.LIGHTYELLOW_EX + f'[BNK AUTO VERIFY] TARGET {target_code}: rejected {len(target_rejected)} GameRes EventID(s) without physical BNK confirmation.')
        else:
            target_categories = set()
        if target_events_raw is not None and not target_events:
            target_hc = _generator_herocostume_show_events_for_code(hc_records, target_code, fallback_events=[])
            if target_hc:
                target_events_raw = list(target_hc)
                target_events = list(target_hc)
            elif target_code in assets:
                fallback = _bnk_extract_show_only_fallback_from_assets(assets[target_code], target_code)
                if fallback:
                    target_events_raw = list(fallback)
                    target_events = list(fallback)
        elif target_events_raw is None:
            target_hc = _generator_herocostume_show_events_for_code(hc_records, target_code, fallback_events=[])
            if target_hc:
                target_events_raw = list(target_hc)
                target_events = list(target_hc)

        if target_events is None:
            _elog(Fore.LIGHTYELLOW_EX + f'[BNK AUTO TXT] TARGET {target_code}: no EventIDs found -> skipped.')
            continue

        src_for_target, dst_for_target = _bnk_add_shared_nonnumeric_sfxvo_events(
            source_events, target_events, source_events_all, target_events_raw or []
        )
        target_hc_for_pairs = _generator_herocostume_show_events_for_code(
            hc_records, target_code, fallback_events=target_events_raw or []
        ) if hc_records else []
        target_hc_for_pairs = _bnk_filter_herocostume_to_physical_categories(
            target_hc_for_pairs, target_categories, target_physical_enforced
        )
        # Keep TARGET HeroCostume BASE/DEFAULT anchors available for reverse
        # Show/Show_VO pairs. This is additive context only; it does not change
        # the normal GameRes event list or cleanup behavior.
        target_hc_context_pairs = []
        if target_hc_for_pairs:
            base_code = _generator_base_code_for_selected_code(target_code)
            base_hc_for_pairs = []
            if base_code and str(base_code) != str(target_code):
                base_hc_for_pairs = _generator_herocostume_show_events_for_code(
                    hc_records, base_code, fallback_events=[]
                ) if hc_records else []
                base_hc_for_pairs = _bnk_filter_herocostume_to_physical_categories(
                    base_hc_for_pairs, target_categories, target_physical_enforced
                )
            for category in ('show', 'show_vo'):
                base_events = [e for e in base_hc_for_pairs if _bnk_event_category(e) == category]
                target_events_hc = [e for e in target_hc_for_pairs if _bnk_event_category(e) == category]
                if not base_events or not target_events_hc:
                    continue
                for target_event in target_events_hc:
                    target_hc_context_pairs.append((base_events[0], target_event))
        dst_for_target = list(dst_for_target or [])
        existing_hc_categories = {_bnk_event_category(e) for e in dst_for_target if _bnk_event_category(e) in {'show','show_vo'}}
        for e in target_hc_for_pairs:
            cat = _bnk_event_category(e)
            if cat not in existing_hc_categories:
                dst_for_target.append(e)
                existing_hc_categories.add(cat)
        src_pairs = _bnk_event_self_pairs(src_for_target or pending_source_hc, source_code)
        dst_pairs = _bnk_event_self_pairs(dst_for_target, target_code)
        if target_hc_context_pairs:
            dst_pairs = list(dst_pairs) + list(target_hc_context_pairs)
        reverse_gameres_pairs = _bnk_event_self_pairs(target_reverse_gameres_events, target_code)
        if source_physical_enforced:
            src_pairs = _bnk_filter_pair_list_by_physical_source_events(src_pairs, source_events or pending_source_hc)
            src_pairs, missing_reverse_pairs = _bnk_merge_missing_source_categories_gameres_reverse(
                src_pairs, dst_pairs, reverse_gameres_pairs, source_physical_categories=source_categories
            )
        else:
            src_pairs, missing_reverse_pairs = _bnk_merge_missing_source_categories_gameres_reverse(
                src_pairs, dst_pairs, reverse_gameres_pairs, source_physical_categories=None
            )

        output_lines = _bnk_target_source_pairs(
            src_for_target, source_code, dst_for_target, target_code,
            source_pairs_override=src_pairs,
            target_pairs_override=list(dst_pairs),
            target_available_events=None,
            source_bnk_eventids=source_actual,
            target_bnk_eventids=target_actual,
            target_bnk_evidence=bool(target_actual),
            target_pair_bnk_available=None,
            source_bnk_categories=source_categories,
            target_bnk_categories=target_categories,
        )

        if hc_records:
            costume_source = _generator_herocostume_show_events_for_code(
                hc_records, source_code, fallback_events=source_events_all
            )
            costume_target = _generator_herocostume_show_events_for_code(
                hc_records, target_code, fallback_events=target_events_raw or []
            )
            costume_source = _bnk_filter_herocostume_to_physical_categories(
                costume_source, source_categories, source_physical_enforced
            )
            costume_target = _bnk_filter_herocostume_to_physical_categories(
                costume_target, target_categories, target_physical_enforced
            )
            costume_pairs = _bnk_build_herocostume_show_pairs(
                costume_source, costume_target, source_code, target_code
            )
            if costume_pairs:
                output_lines = _bnk_merge_herocostume_show_pairs(output_lines, costume_pairs)

        output_lines = _recover_uncovered_pairs(
            output_lines, source_code, target_code, _raw_code_events, source_folder
        )
        # Every output is a pair.  Apply integrated Free/VIP policy automatically.
        pairs = []
        for i in range(0, len(output_lines) - 1, 2):
            pairs.append((output_lines[i], output_lines[i + 1]))
        pairs = _bnk_apply_language_mode_to_pairs(pairs, language_mode)
        final_lines = [line for pair in pairs for line in pair]
        if not final_lines:
            _elog(Fore.LIGHTYELLOW_EX + f'[BNK AUTO TXT] TARGET {target_code}: no valid pairs.')
            continue

        out_path = os.path.join(INPUT_FOLDER, f'{target_code}.txt')
        with open(out_path, 'w', encoding='utf-8', newline='\n') as fh:
            fh.write('\n'.join(final_lines) + '\n')
        generated.append(f'{target_code}.txt')
        _elog(Fore.LIGHTGREEN_EX + f'[BNK AUTO TXT] {target_code}.txt -> {len(pairs)} pair(s) | profile={language_mode}')

    return generated


def _bnk_normalize_event_name(value):
    """Normalize an EventID string without changing its meaningful spelling."""
    value = str(value or '').strip()
    value = re.sub('^[\\s_]+', '', value)
    value = re.sub('[\\s_]+$', '', value)
    value = re.sub('\\s+', '', value)
    if not value:
        return ''
    if not re.match('^(?:Play|Stop)_', value, flags=re.IGNORECASE):
        return ''
    return value


def _bnk_build_pairs_from_lines(lines):
    """Interpret a TXT EventID list as alternating TARGET / SOURCE lines."""
    clean = []
    for raw in lines:
        item = _bnk_normalize_event_name(raw)
        if item:
            clean.append(item)
    pairs = []
    for i in range(0, len(clean) - 1, 2):
        target_name, source_name = (clean[i], clean[i + 1])
        pairs.append((target_name, source_name))
    return pairs


def _bnk_strip_low_suffix(event_name):
    """Return an EventID with all trailing _low suffixes removed."""
    value = _bnk_normalize_event_name(event_name)
    if not value:
        return ''
    return re.sub('(?:_low)+$', '', value, flags=re.IGNORECASE)


def _bnk_event_has_low(event_name):
    """Return True when the EventID explicitly carries a trailing _low suffix."""
    value = _bnk_normalize_event_name(event_name)
    return bool(value and re.search('_low$', value, flags=re.IGNORECASE))


def _bnk_low_profile_variant(event_name, use_low):
    """Build one canonical FREE/VIP variant without ever duplicating _low."""
    base = _bnk_strip_low_suffix(event_name)
    if not base:
        return ''
    return base + ('_low' if use_low else '')


def _bnk_apply_language_mode_to_pairs(pairs, language_mode):
    """Apply the exact FREE/VIP EventID policy requested by the user.

    FREE:
      - Process only ordinary EventIDs.
      - Any mapping pair containing a trailing _low EventID is ignored.

    VIP:
      - Keep ordinary pairs when present.
      - Keep _low pairs when present.
      - If either counterpart is missing, synthesize it from the same mapping.
      - Never create ``_low_low``.

    This intentionally does NOT replace the original pair set with only one
    profile.  VIP therefore processes both ordinary and low EventIDs.
    """
    mode = str(language_mode or '').upper()
    valid = []
    for target_name, source_name in pairs:
        target = _bnk_normalize_event_name(target_name)
        source = _bnk_normalize_event_name(source_name)
        if not target or not source:
            continue
        if (mode == 'FREE' or (mode == 'VIP' and not _LOW_ENABLED)) and (_bnk_event_has_low(target) or _bnk_event_has_low(source)):
            continue
        valid.append((target, source))
    if mode != 'VIP' or not _LOW_ENABLED:
        return valid
    out = []
    seen = set()

    def add_pair(target, source):
        key = (target.casefold(), source.casefold())
        if key in seen:
            return
        seen.add(key)
        out.append((target, source))
    for target, source in valid:
        add_pair(target, source)
    for target, source in list(valid):
        normal_target = _bnk_low_profile_variant(target, False)
        normal_source = _bnk_low_profile_variant(source, False)
        low_target = _bnk_low_profile_variant(target, True)
        low_source = _bnk_low_profile_variant(source, True)
        add_pair(normal_target, normal_source)
        add_pair(low_target, low_source)
    return out


def _bnk_event_code(event_name):
    """Return the numeric hero/code token at the EventID identifier head."""
    value = str(event_name or '').strip()
    m = re.match('(?i)^(?:play|stop)_(?:(?:show_vo|show|vo|sfx)_)?(\\d{3,})(?:[^0-9].*|$)', value)
    if m:
        return m.group(1).lstrip('0') or '0'
    return None


def _bnk_event_identifier_info(event_name):
    """Parse a Play/Stop EventID while retaining every printable post-code char."""
    value = str(event_name or '').strip()
    m = re.fullmatch('(?i)(?:play|stop)_(show_vo|show|vo|sfx)_(.+)', value)
    if m:
        category = m.group(1).casefold()
        payload = m.group(2).strip()
    else:
        m = re.fullmatch('(?i)(?:play|stop)_(.+)', value)
        if not m:
            return None
        category = 'sfx'
        payload = m.group(1).strip()
        if payload.casefold() in {'vo', 'show', 'show_vo', 'sfx'}:
            return None
        # Every syntactically valid nonnumeric Play_/Stop_ payload is a real
        # GameRes EventID.  Do not blacklist UI/music/system/etc.; their names
        # must remain available to the existing DEFAULT -> selected-code
        # adjacency matcher.  This is detector broadening only, not a new
        # pairing/output pipeline.
    if not payload:
        return None
    numeric = re.match('^(\\d{3,})(.*)$', payload)
    if numeric:
        code = str(numeric.group(1)).lstrip('0') or '0'
        tail = numeric.group(2) or ''
        if tail and not _bnk_is_eventid_text(tail):
            return None
        variant = re.sub('[^a-z0-9]+', '', tail.casefold())
        return {'category': category, 'code': code, 'variant': variant, 'identifier': payload.casefold(), 'numeric': True, 'tail': tail}
    if not re.fullmatch('[A-Za-z0-9]+(?:_[A-Za-z0-9]+)*', payload):
        return None
    return {'category': category, 'code': None, 'variant': payload.casefold(), 'identifier': payload.casefold(), 'numeric': False, 'tail': ''}


def _bnk_event_category(event_name):
    """Classify Play/Stop EventID into the BNK output family."""
    low = str(event_name or '').casefold()
    if re.match('^(?:play|stop)_show_vo_', low):
        return 'show_vo'
    if re.match('^(?:play|stop)_show_', low):
        return 'show'
    if re.match('^(?:play|stop)_vo_', low):
        return 'vo'
    return 'sfx'


def _bnk_dominant_output_code(event_names, source_folder_code=None):
    """Choose the output code from the selected TXT's contents.

    The selected source folder code is treated as the baseline/common code.
    When the TXT contains other Hero/Skin codes, the highest numeric code among
    those alternatives is used. This reproduces the intended cases where a
    source folder 2137 can yield sfx_2131 and vo_2133 from one TXT. If no
    alternative exists, the highest code found is used as fallback.
    """
    codes = []
    for event_name in event_names:
        code = _bnk_event_code(event_name)
        if code and code not in codes:
            codes.append(code)
    if not codes:
        return source_folder_code or ''
    alternatives = [c for c in codes if c != str(source_folder_code or '')]
    candidates = alternatives or codes
    return max(candidates, key=lambda x: int(x))


def _bnk_scan_files(root_rel, extension):
    """Scan BNK files and sort them by semantic BNK order.

    Order:
      1. category/family: sfx, vo, show, show_vo, then unknown
      2. numeric EventID/hero code ascending
      3. language: default first, then m_id, m_ja, then other languages alphabetically
      4. full path as deterministic tie-breaker
    """
    root = os.path.join(INPUT_FOLDER, root_rel)
    out = []
    for dirpath, _dirs, files in os.walk(root):
        for name in files:
            if name.lower().endswith(extension.lower()):
                rel = os.path.relpath(os.path.join(dirpath, name), INPUT_FOLDER).replace(os.sep, '/')
                out.append(rel)
    category_rank = {'sfx': 0, 'vo': 1, 'show': 2, 'show_vo': 3}

    def sort_key(rel):
        base = os.path.basename(rel).lower()
        cat = _bnk_category_from_filename(rel)
        cat_rank = category_rank.get(cat, 99)
        code = _bnk_code_from_filename(rel)
        code_rank = int(code) if code is not None and str(code).isdigit() else 10 ** 18
        lang = _bnk_language_suffix(rel)
        if lang is None:
            lang_rank = (0, '')
        elif lang == '_m_id':
            lang_rank = (1, '')
        elif lang == '_m_ja':
            lang_rank = (2, '')
        else:
            lang_rank = (3, str(lang))
        return (cat_rank, code_rank, lang_rank, base, rel.casefold())
    return sorted(out, key=sort_key)


def _bnk_code_from_filename(path):
    base = os.path.basename(path)
    codes = re.findall('(?<!\\d)(\\d{3,})(?!\\d)', base)
    return codes[0] if codes else None


def _bnk_is_zzp(path):
    """Return True when a BNK filename uses the zzp_ variant prefix."""
    return os.path.basename(str(path)).lower().startswith('zzp_')


def _bnk_category_from_filename(path):
    low = os.path.basename(path).lower()
    if low.startswith('zzp_'):
        low = low[4:]
    if low.startswith('show_vo_'):
        return 'show_vo'
    if low.startswith('show_'):
        return 'show'
    if low.startswith('vo_'):
        return 'vo'
    if low.startswith('sfx_'):
        return 'sfx'
    return None


def _bnk_language_suffix(path):
    """Return normalized voice language suffix such as m_id/m_ja, or None."""
    name = os.path.basename(str(path)).lower()
    m = re.search('(_m_[a-z0-9]+)(?=\\.2021\\.bnk$|\\.bnk$)', name)
    return m.group(1) if m else None


def _bnk_strip_language(name):
    return re.sub('_m_[a-z0-9]+(?=\\.2021\\.bnk$|\\.bnk$)', '', os.path.basename(str(name)), flags=re.IGNORECASE)


def _bnk_language_variants(paths):
    """Map language suffix -> path; None is the default/no-language bank."""
    out = {}
    for path in paths:
        out.setdefault(_bnk_language_suffix(path), path)     # best candidate first
    return out


def _bnk_variant_language_variants(paths):
    """Return {False: normal language map, True: zzp language map}."""
    out = {False: {}, True: {}}
    for path in paths:
        out[_bnk_is_zzp(path)].setdefault(_bnk_language_suffix(path), path)
    return out


def _bnk_target_variant_language_map(target_rel, category, output_code):
    """Detect target normal/ZZP BNK layouts, including shared ZZP owners.

    A target folder can legally contain a ZZP BNK whose filename code belongs
    to another Hero/Skin (or to a shared/default bank).  That physical file is
    still evidence that the target has a ZZP bank.  For normal BNKs the code
    remains strict; only the ZZP side gets this shared-owner fallback.
    """
    banks = _bnk_scan_files(target_rel, '.bnk')
    found = {False: {}, True: {}}
    wanted_code = str(output_code or '')
    shared_zzp = []
    for rel in banks:
        low_name = os.path.basename(str(rel)).lower()
        if category == 'vo' and '_egg' in low_name:
            continue
        if _bnk_category_from_filename(rel) != category:
            continue
        is_zzp = _bnk_is_zzp(rel)
        code = _bnk_code_from_filename(rel)
        if code == wanted_code:
            found[is_zzp][_bnk_language_suffix(rel)] = rel
        elif is_zzp:
            shared_zzp.append(rel)
    for rel in shared_zzp:
        lang = _bnk_language_suffix(rel)
        if lang not in found[True]:
            found[True][lang] = rel
    return found


def _bnk_source_candidates(source_bnks, category, source_codes):
    """Choose BNKs for one EventID family while allowing shared ZZP banks.

    Normal BNKs remain strict: their numeric bank code must match the source
    EventID code.  ZZP is different because some Hero/Skin folders do not own
    a physical ``zzp_*`` bank and instead reuse the ZZP bank owned by another
    code (including a shared/default code).  In that case the foreign-code ZZP
    bank is still a valid source candidate and must not be treated as
    "missing ZZP" merely because its filename carries another code.

    Priority:
      1. same category + exact source code;
      2. same category + ZZP bank with another/shared code;
      3. same category + code-less ZZP bank.

    Non-ZZP foreign-code banks are intentionally still rejected.
    """
    wanted = {str(x) for x in source_codes if x}
    scored = []
    for rel in source_bnks:
        base_name = os.path.basename(str(rel)).lower()
        if category == 'vo' and '_egg' in base_name:
            continue
        code = _bnk_code_from_filename(rel)
        cat = _bnk_category_from_filename(rel)
        is_zzp = _bnk_is_zzp(rel)
        score = 0
        if cat == category:
            score += 1000
        else:
            continue                      # BattleAni_* and other non-audio banks are never a source
        if code in wanted:
            score += 5000
        elif is_zzp and code is not None:
            score += 3000
        elif is_zzp and code is None:
            score += 2500
        elif code is not None:
            continue
        scored.append((score, rel))
    scored.sort(key=lambda x: (-x[0], x[1].casefold()))
    result = [rel for _score, rel in scored]
    if category == 'sfx' and (not any((_bnk_is_zzp(rel) is False and _bnk_code_from_filename(rel) in wanted for rel in result))):
        normal_candidates = []
        for rel in source_bnks:
            if _bnk_category_from_filename(rel) != 'sfx' or _bnk_is_zzp(rel):
                continue
            normal_candidates.append(rel)
        if len(normal_candidates) == 1 and normal_candidates[0] not in result:
            result.append(normal_candidates[0])
    return result


def _bnk_build_replacements_for_category(pairs):
    replacements = []
    for target_name, source_name in pairs:
        if _bnk_event_category(target_name) == 'vo' and '_egg' in str(target_name).lower():
            continue
        replacements.append({'old_name': source_name, 'new_name': target_name, 'old_id': get_hash(source_name), 'new_id': get_hash(target_name)})
    return replacements


def _hirc_bounds(data):
    """(start, end) of the HIRC payload of a bank, or None when it cannot be located."""
    try:
        pos = 0
        while pos + 8 <= len(data):
            size = struct.unpack_from('<I', data, pos + 4)[0]
            if data[pos:pos + 4] == b'HIRC':
                end = pos + 8 + size
                return (pos + 8, end) if end <= len(data) else None
            pos += 8 + size
    except struct.error:
        pass
    return None


def _hirc_event_actions(data):
    """{event_id: number_of_actions} for the Event objects (type 4) of a bank."""
    out = {}
    span = _hirc_bounds(data)
    if not span:
        return out
    try:
        pos, end = span
        count = struct.unpack_from('<I', data, pos)[0]
        cur = pos + 4
        for _ in range(count):
            if cur + 9 > end:
                break
            kind = data[cur]
            ln = struct.unpack_from('<I', data, cur + 1)[0]
            oid = struct.unpack_from('<I', data, cur + 5)[0]
            if kind == 4:
                n = data[cur + 9]
                if n & 0x80:
                    n = ((n & 0x7F) << 8) | data[cur + 10]
                out[oid] = n
            cur += 5 + ln
    except (struct.error, IndexError):
        pass
    return out


def _sub_in_hirc(rx, func, data):
    """Apply a regex substitution inside HIRC only (never inside the audio DATA)."""
    span = _hirc_bounds(data)
    if not span:
        return rx.sub(func, data)
    a, b = span
    return data[:a] + rx.sub(func, data[a:b]) + data[b:]


def _bnk_process_bytes(bnk_path, replacements):
    """Patch Wwise EventID hashes (32-bit little-endian) in one pass.

    All replacements are applied simultaneously, so a hash that was just
    written can never be rewritten by a later pair (no A->B->C chains).
    Returns (patched_bytes, number_of_replacement_hits).
    """
    with open(bnk_path, 'rb') as fh:
        data = fh.read()
    table = {}
    for item in replacements:
        old = struct.pack('<I', int(item['old_id']) & 4294967295)
        new = struct.pack('<I', int(item['new_id']) & 4294967295)
        if old != new and old not in table:
            table[old] = new
    if not table:
        return (data, 0)
    rx = re.compile(b'|'.join(re.escape(k) for k in table))
    hits = [0]

    def _swap(m):
        hits[0] += 1
        return table[m.group(0)]
    return (_sub_in_hirc(rx, _swap, data), hits[0])


def _bnk_process_txt_batch(source_rel, target_rels, txt_rel, language_mode='VIP'):
    """Process one EventID TXT using the selected BNK language profile.

    FREE: VO/show_vo outputs are limited to default + m_id + m_ja.
    VIP: all languages discovered from source/target layouts are generated.
    Non-voice categories are unaffected.
    """
    txt_path = os.path.join(INPUT_FOLDER, txt_rel)
    try:
        with open(txt_path, 'r', encoding='utf-8', errors='ignore') as fh:
            lines = fh.readlines()
    except OSError as exc:
        _elog(Fore.RED + f'[-] Cannot read TXT: {exc}')
        return
    raw_pairs = _bnk_build_pairs_from_lines(lines)
    if not raw_pairs:
        _elog(Fore.RED + '[-] TXT contains no usable alternating TARGET/SOURCE EventID pairs.')
        return
    pairs = _bnk_apply_language_mode_to_pairs(raw_pairs, language_mode)
    if not pairs:
        _elog(Fore.RED + '[-] TXT EventID pairs became empty after FREE/VIP normalization.')
        return
    _elog(Fore.LIGHTMAGENTA_EX + '\n[ EventID TXT ]')
    _elog(Fore.CYAN + f'  File: {txt_rel}')
    _elog(Fore.CYAN + f'  Parsed pairs: {len(pairs)}')
    suffix_policy = 'WITHOUT _low' if str(language_mode).upper() == 'FREE' else 'WITH _low'
    _elog(Fore.CYAN + f'  EventID profile: {language_mode} ({suffix_policy})')
    groups = {}
    for target_name, source_name in pairs:
        cat = _bnk_event_category(target_name)
        groups.setdefault(cat, []).append((target_name, source_name))
    source_bnks = _bnk_scan_files(source_rel, '.bnk')
    if not source_bnks:
        _elog(Fore.RED + f'[-] No .bnk files found inside source/{source_rel}/')
        return
    _elog(Fore.LIGHTCYAN_EX + '\n[ EventID Categories ]')
    for cat in ('sfx', 'vo', 'show', 'show_vo'):
        cat_pairs = groups.get(cat, [])
        if not cat_pairs:
            continue
        names = [n for pair in cat_pairs for n in pair]
        out_code = _bnk_dominant_output_code(names, str(source_rel))
        _elog(Fore.YELLOW + f'  {cat}: {len(cat_pairs)} pair(s) | output code={out_code}')
        for target_name, source_name in cat_pairs:
            _elog(Fore.WHITE + f'    TARGET {target_name}  <-  SOURCE {source_name}')
    total_outputs = 0
    total_hits = 0
    for category in ('sfx', 'vo', 'show', 'show_vo'):
        cat_pairs = groups.get(category, [])
        if not cat_pairs:
            continue
        first_source_name = cat_pairs[0][1]
        first_source_code = _bnk_event_code(first_source_name)
        source_codes = {first_source_code} if first_source_code else set()
        _elog(Fore.CYAN + f"[BNK SELECT] {category}: first source EventID = {first_source_name} | source bank code = {first_source_code or 'N/A'}")
        candidates = _bnk_source_candidates(source_bnks, category, source_codes)
        if not any((not _bnk_is_zzp(c)) for c in candidates):
            folder_code = str(source_rel).strip().lstrip('0')
            if folder_code and folder_code not in source_codes:
                _elog(f'[BNK SELECT] {category}: no bank for source code {sorted(source_codes)} -> trying folder code {folder_code}')
                candidates = _bnk_source_candidates(source_bnks, category, set(source_codes) | {folder_code})
        if not candidates:
            _elog(Fore.LIGHTYELLOW_EX + f'[!] No source BNK candidate for category {category}; skipped.')
            continue
        source_map = _bnk_language_variants(candidates)
        replacements = _bnk_build_replacements_for_category(cat_pairs)

        def _highest_eventid_code_in_txt_pairs(pairs):
            codes = []
            for target_name, _source_name in pairs:
                code = _bnk_event_code(target_name)
                if code is not None:
                    try:
                        codes.append(int(str(code)))
                    except (TypeError, ValueError):
                        pass
            if codes:
                return str(max(codes))
            return None

        def _target_folder_event_code(target_rel):
            """Resolve the target BNK filename code from the TARGET bank layout.

            Priority is deliberately TARGET-BNK driven:
              1. Existing numeric code found in target BNK filenames.
              2. Numeric code present in the TARGET EventIDs for this category.
              3. Only when neither exists, the selected folder code is the final
                 fallback. This matters for layouts where folder ownership differs
                 from the actual BNK/EventID code used by that target.
            """
            banks = _bnk_scan_files(target_rel, '.bnk')
            counts = {}
            for rel in banks:
                code = _bnk_code_from_filename(rel)
                if not code:
                    continue
                cat = _bnk_category_from_filename(rel)
                if cat == 'vo' and '_egg' in os.path.basename(str(rel)).lower():
                    continue
                counts[str(code)] = counts.get(str(code), 0) + 1
            if counts:
                return sorted(counts, key=lambda c: (-counts[c], int(c) if c.isdigit() else 10 ** 18, c))[0]
            target_codes = []
            for target_name, _source_name in cat_pairs:
                code = _bnk_event_code(target_name)
                if code:
                    target_codes.append(str(code))
            if target_codes:
                tcounts = {}
                for code in target_codes:
                    tcounts[code] = tcounts.get(code, 0) + 1
                return sorted(tcounts, key=lambda c: (-tcounts[c], int(c) if c.isdigit() else 10 ** 18, c))[0]
            folder_name = os.path.basename(str(target_rel).replace('\\', '/')).strip('/')
            if re.fullmatch('\\d{3,}', folder_name):
                return folder_name
            return _bnk_dominant_output_code([n for p in cat_pairs for n in p], str(source_rel))

        def _target_variant_event_code(target_rel, want_zzp):
            """Resolve the target BNK code for this category/variant.

            Existing TARGET BNK filenames are authoritative. The folder number
            is never used while a real target BNK code is available. If the exact
            normal/ZZP variant is absent, the opposite target variant is checked
            before falling back to TARGET EventIDs and finally the folder code.
            """
            banks = _bnk_scan_files(target_rel, '.bnk')

            def _collect_code_counts(require_zzp):
                counts = {}
                for rel in banks:
                    name = os.path.basename(str(rel)).lower()
                    if category == 'vo' and '_egg' in name:
                        continue
                    if _bnk_category_from_filename(rel) != category:
                        continue
                    if require_zzp is not None and _bnk_is_zzp(rel) != bool(require_zzp):
                        continue
                    code = _bnk_code_from_filename(rel)
                    if code:
                        counts[str(code)] = counts.get(str(code), 0) + 1
                return counts
            counts = _collect_code_counts(bool(want_zzp))
            if counts:
                return sorted(counts, key=lambda c: (-counts[c], int(c) if c.isdigit() else 10 ** 18, c))[0]
            counts = _collect_code_counts(not bool(want_zzp))
            if counts:
                return sorted(counts, key=lambda c: (-counts[c], int(c) if c.isdigit() else 10 ** 18, c))[0]
            target_codes = []
            for target_name, _source_name in cat_pairs:
                code = _bnk_event_code(target_name)
                if code:
                    target_codes.append(str(code))
            if target_codes:
                tcounts = {}
                for code in target_codes:
                    tcounts[code] = tcounts.get(code, 0) + 1
                return sorted(tcounts, key=lambda c: (-tcounts[c], int(c) if c.isdigit() else 10 ** 18, c))[0]
            return _target_folder_event_code(target_rel)
        txt_output_code = _highest_eventid_code_in_txt_pairs(cat_pairs)

        def _lowest_eventid_code_in_txt_pairs(pairs):
            """Return the smallest numeric code appearing anywhere in this EventID TXT pair list.

            ZZP output naming is driven by the EventID TXT itself, not by
            physical BNK filenames or the selected target/source folder code.
            Both TARGET and SOURCE lines are part of the TXT and therefore both
            participate in the smallest-code calculation.
            """
            codes = []
            for target_name, source_name in pairs:
                for event_name in (target_name, source_name):
                    code = _bnk_event_code(event_name)
                    if code is not None:
                        try:
                            codes.append(int(str(code)))
                        except (TypeError, ValueError):
                            pass
            if codes:
                return str(min(codes))
            return None

        zzp_txt_smallest_code = _lowest_eventid_code_in_txt_pairs(cat_pairs)
        for target_rel in target_rels:
            normal_target_code = _target_variant_event_code(target_rel, False)
            zzp_target_code = _target_variant_event_code(target_rel, True)
            target_owner_code = normal_target_code or zzp_target_code or _target_folder_event_code(target_rel)
            for_layout_code = target_owner_code or txt_output_code or _bnk_dominant_output_code([n for p in cat_pairs for n in p], str(source_rel))
            target_variants = _bnk_target_variant_language_map(target_rel, category, for_layout_code)
            source_variants = _bnk_variant_language_variants(candidates)
            variant_set = {False}
            if source_variants[True] or target_variants[True]:
                variant_set.add(True)
            for is_zzp in sorted(variant_set):
                output_code = _target_variant_event_code(target_rel, is_zzp) or target_owner_code or txt_output_code or _bnk_dominant_output_code([n for p in cat_pairs for n in p], str(source_rel))
                if is_zzp:
                    # ZZP filename authority is conditional:
                    #   1) TARGET already owns a ZZP BNK -> keep TARGET ZZP code.
                    #   2) TARGET has no ZZP BNK -> newly generated ZZP uses
                    #      the smallest numeric code found in the EventID TXT.
                    # This changes only ZZP output naming.
                    target_has_zzp = bool(target_variants.get(True))
                    if target_has_zzp and zzp_target_code:
                        output_code = zzp_target_code
                    elif (not target_has_zzp) and zzp_txt_smallest_code:
                        output_code = zzp_txt_smallest_code
                output_is_zzp = is_zzp
                if is_zzp and category in ('vo', 'sfx') and source_variants[True]:
                    output_is_zzp = True
                target_variants_for_output = _bnk_target_variant_language_map(target_rel, category, output_code)
                source_map = source_variants[is_zzp]
                if not source_map:
                    source_map = source_variants[False]
                    if is_zzp:
                        _elog(Fore.LIGHTYELLOW_EX + f'[BNK ZZP FALLBACK] {category}/{target_rel}: source has no zzp -> using source normal BNK for zzp output')
                if category in ('vo', 'show_vo'):
                    source_langs = set(source_map.keys())
                    target_langs_from_target = set((_bnk_language_suffix(rel) for rel in _bnk_scan_files(target_rel, '.bnk') if _bnk_category_from_filename(rel) == category and (category != 'vo' or '_egg' not in os.path.basename(rel).lower()) and (_bnk_is_zzp(rel) == is_zzp)))
                    language_set = source_langs | target_langs_from_target
                else:
                    language_set = {None}
                if is_zzp and (not source_variants[True]):
                    normal_target_langs = set((_bnk_language_suffix(rel) for rel in _bnk_scan_files(target_rel, '.bnk') if _bnk_category_from_filename(rel) == category and (category != 'vo' or '_egg' not in os.path.basename(rel).lower()) and (not _bnk_is_zzp(rel))))
                    language_set |= normal_target_langs
                if category in ('vo', 'show_vo') and str(language_mode).upper() == 'FREE':
                    language_set &= {None, '_m_id', '_m_ja'}
                for lang in sorted(language_set, key=lambda x: '' if x is None else str(x)):
                    source_bnk = source_map.get(lang)
                    if source_bnk is None and None in source_map:
                        source_bnk = source_map[None]
                        if lang is not None:
                            _elog(Fore.LIGHTYELLOW_EX + f'[BNK LANGUAGE FALLBACK] {category}/{target_rel}: {lang} missing in source -> source default')
                    if source_bnk is None:
                        _elog(Fore.LIGHTYELLOW_EX + f"[!] {category}/{target_rel}: no source/default bank available for {lang or 'default'} ({('zzp' if is_zzp else 'normal')}); skipped.")
                        continue
                    new_data, hits = _bnk_process_bytes(os.path.join(INPUT_FOLDER, source_bnk), replacements)
                    if hits <= 0:
                        _elog(Fore.LIGHTYELLOW_EX + f'[!] {category}/{target_rel}: no hash replacements in {os.path.basename(source_bnk)}; skipped.')
                        continue
                    prefix = 'zzp_' if output_is_zzp else ''
                    if category in ('vo', 'show_vo') and lang is not None:
                        base_name = f'{prefix}{category}_{output_code}{lang}.2021.bnk'
                    else:
                        base_name = f'{prefix}{category}_{output_code}.2021.bnk'
                    source_dir = os.path.dirname(source_bnk)
                    relative_dir = source_dir[len(source_rel):].lstrip('/') if source_dir.startswith(source_rel + '/') else ''
                    if not relative_dir:
                        target_existing = target_variants_for_output[output_is_zzp].get(lang) or target_variants_for_output[output_is_zzp].get(None)
                        if not target_existing and output_is_zzp:
                            target_existing = target_variants_for_output[False].get(lang) or target_variants_for_output[False].get(None)
                        if not target_existing:
                            for _candidate_rel in _bnk_scan_files(target_rel, '.bnk'):
                                _candidate_name = os.path.basename(str(_candidate_rel)).lower()
                                if category == 'vo' and '_egg' in _candidate_name:
                                    continue
                                if _bnk_category_from_filename(_candidate_rel) != category:
                                    continue
                                if _bnk_language_suffix(_candidate_rel) == lang:
                                    target_existing = _candidate_rel
                                    break
                        if not target_existing:
                            for _candidate_rel in _bnk_scan_files(target_rel, '.bnk'):
                                _candidate_name = os.path.basename(str(_candidate_rel)).lower()
                                if category == 'vo' and '_egg' in _candidate_name:
                                    continue
                                if _bnk_category_from_filename(_candidate_rel) == category:
                                    target_existing = _candidate_rel
                                    break
                        relative_dir = os.path.dirname(target_existing) if target_existing else ''
                        if not target_existing and category == 'sfx':
                            _elog(Fore.LIGHTYELLOW_EX + f'[BNK SFX TARGET FALLBACK] {target_rel}: no physical normal/zzp SFX bank found; generating from source anyway at target root.')
                    out_dir = os.path.join(OUTPUT_FOLDER, target_rel, relative_dir) if relative_dir else os.path.join(OUTPUT_FOLDER, target_rel)
                    os.makedirs(out_dir, exist_ok=True)
                    out_path = os.path.join(out_dir, base_name)
                    with open(out_path, 'wb') as fh:
                        fh.write(new_data)
                    total_outputs += 1
                    total_hits += hits
                    variant_label = 'zzp' if output_is_zzp else 'normal'
                    _elog(Fore.GREEN + f"[OK] {category}/{variant_label}: {os.path.basename(source_bnk)}[{lang or 'default'}] -> {target_rel}/{base_name} | hash replacements={hits}")
    _elog(Fore.LIGHTGREEN_EX + f'\n[+] BNK batch complete: {total_outputs} output file(s) / {total_hits} hash replacement hit(s).')


def _bnk_glist_valid_char(byte_value):
    """Match the character vocabulary used by the supplied glist.py helper."""
    return 48 <= byte_value <= 57 or 65 <= byte_value <= 90 or 97 <= byte_value <= 122 or (byte_value == 95)


def _bnk_glist_extract_strings(raw_bytes):
    """Extract contiguous [A-Za-z0-9_] strings using glist.py's exact rule."""
    if not raw_bytes:
        return []
    if isinstance(raw_bytes, str):
        raw_bytes = raw_bytes.encode('utf-8', errors='ignore')
    data = memoryview(raw_bytes)
    strings = []
    start = None
    size = len(data)
    for pos in range(size):
        if _bnk_glist_valid_char(data[pos]):
            if start is None:
                start = pos
        elif start is not None:
            if pos > start:
                strings.append(bytes(data[start:pos]).decode('utf-8', errors='ignore'))
            start = None
    if start is not None and size > start:
        strings.append(bytes(data[start:size]).decode('utf-8', errors='ignore'))
    return strings


def _textasset_script_from_raw(raw):
    """Script bytes of a serialized TextAsset: [u32 len][name][pad to 4][u32 len][script]."""
    try:
        if len(raw) < 8:
            return None
        name_len = struct.unpack_from('<I', raw, 0)[0]
        if name_len > 1024:
            return None
        pos = (4 + name_len + 3) & ~3
        size = struct.unpack_from('<I', raw, pos)[0]
        if pos + 4 + size > len(raw):
            return None
        return bytes(raw[pos + 4:pos + 4 + size])
    except Exception:
        return None


def _bnk_asset_read_raw_bytes(obj):
    """Return a TextAsset payload as raw bytes, byte for byte.

    The GameResAlternative tables are binary (the separator between the two names
    is the skin code as a 32-bit number).  UnityPy may hand the script over as a
    decoded str; encoding that with errors='ignore' silently DELETES every byte
    that is not valid UTF-8, which destroyed the separators and made every table
    unreadable.  The serialized object bytes are therefore read first, and a str
    is only ever converted back with surrogateescape / latin-1 (lossless).
    """
    try:
        raw = obj.get_raw_data()
    except Exception:
        raw = None
    if raw:
        script = _textasset_script_from_raw(bytes(raw))
        if script is not None:
            return script
    try:
        data = obj.read()
    except Exception:
        return b''
    for attr in ('script', 'm_Script', 'text'):
        raw = getattr(data, attr, None)
        if raw is None:
            continue
        if isinstance(raw, bytes):
            return raw
        if isinstance(raw, str):
            try:
                return raw.encode('utf-8', errors='surrogateescape')
            except Exception:
                try:
                    return raw.encode('latin-1')
                except Exception:
                    return raw.encode('utf-8', errors='ignore')
        try:
            return bytes(raw)
        except Exception:
            return str(raw).encode('utf-8', errors='ignore')
    return b''


def _bnk_gameres_byte_assets(path):
    """Find all gameresalternativeNNN.bytes TextAssets inside GameResAlternative."""
    import UnityPy
    env = UnityPy.load(path)
    found = {}

    def add_asset(code, obj, display_name):
        if not code or obj is None:
            return
        found.setdefault(code, []).append((display_name, obj))
    if hasattr(env, 'container'):
        for asset_path, obj in env.container.items():
            if getattr(obj.type, 'name', '') != 'TextAsset':
                continue
            text = str(asset_path).replace('\\', '/')
            m = re.search('(?i)(?:^|/)gameresalternative(\\d{3,})\\.bytes(?:$|/)', text)
            if m:
                add_asset(m.group(1), obj, text)
    for obj in getattr(env, 'objects', []):
        if getattr(obj.type, 'name', '') != 'TextAsset':
            continue
        try:
            data = obj.read()
        except Exception:
            continue
        names = [getattr(data, 'm_Name', ''), getattr(data, 'name', '')]
        for name in names:
            text = str(name or '').replace('\\', '/')
            m = re.search('(?i)(?:^|/)gameresalternative(\\d{3,})\\.bytes(?:$|/)', text)
            if m:
                add_asset(m.group(1), obj, text)
                break
    normalized = {}
    for code, items in found.items():
        seen_ids = set()
        cleaned = []
        for display_name, obj in items:
            key = id(obj)
            if key in seen_ids:
                continue
            seen_ids.add(key)
            cleaned.append((display_name, obj))
        normalized[code] = cleaned
    return normalized


def _bnk_is_eventid_text(value):
    """Return True for non-empty EventID text without control/whitespace chars.

    EventIDs in GameRes are normally ASCII, but some builds use a single
    non-ASCII Unicode codepoint as the trailing DEFAULT/base noise marker.
    Do not artificially restrict that marker to [A-Za-z0-9_*.-].
    """
    value = str(value or '')
    if not value:
        return False
    return all((not ch.isspace()) and ord(ch) >= 0x21 and ord(ch) != 0x7f for ch in value)


_AMBIGUOUS_NAMES = {}
_EXTRACT_STATS = {'exact': 0, 'ambiguous': 0}
_NAME_BYTES = frozenset(b'ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789_+.-*')


def _length_fits(data, start, length, run_len):
    """True when the length byte before a name really describes it."""
    if start + length > len(data) or run_len < length:
        return False
    if run_len in (length, length + 1):
        return True
    # The run swallowed the next entry: accept when the byte right after the
    # name is itself a plausible length for the entry that follows it.
    nxt = data[start + length]
    pos = start + length + 1
    end = pos
    while end < len(data) and data[end] in _NAME_BYTES:
        end += 1
    return 4 <= nxt <= (end - pos)


def _bnk_extract_play_events_from_assets(asset_items):
    """Extract complete Play_/Stop_ EventIDs from GameRes TextAssets.

    Every name in these assets is stored with a one-byte length in front of it.
    The old reader ran on until the next control byte, so when the NEXT name's
    length byte happened to be printable it was glued onto the previous name
    (the "unknown characters").  Here the length byte decides where a name ends:

      * exact     - the length byte matches the name run (or the run is exactly
                    one stray character longer): the name is cut at that length;
      * ambiguous - no usable length byte: the plain run is kept and the real
                    spelling is chosen later from the banks (see
                    _generator_clean_eventid_noise).
    """
    events = []
    prefix_pat = re.compile(rb'(?i)(?:Play|Stop)_')
    for _display_name, obj in asset_items:
        raw = _bnk_asset_read_raw_bytes(obj)
        if not raw:
            continue
        data = bytes(raw)
        size = len(data)
        last_end = -1
        for match in prefix_pat.finditer(data):
            start = match.start()
            if start < last_end:
                continue
            run_end = start
            while run_end < size and data[run_end] in _NAME_BYTES:
                run_end += 1
            run = data[start:run_end]
            length = data[start - 1] if start > 0 else 0
            if length >= 6 and _length_fits(data, start, length, len(run)):
                value = run[:length].decode('ascii', errors='ignore')
                _EXTRACT_STATS['exact'] += 1
                last_end = start + length
            else:
                value = run.decode('ascii', errors='ignore')
                if not value:
                    continue
                _EXTRACT_STATS['ambiguous'] += 1
                _AMBIGUOUS_NAMES[value] = [value] + [value[:-k] for k in (1, 2) if len(value) - k > 6]
                last_end = run_end
            if value:
                events.append(value)
    return events


def _bnk_event_edge_noise(event):
    """Split post-code text into semantic core and extra edge punctuation.

    The first underscore immediately after the numeric code is the normal
    EventID separator, not noise. Any additional non-alphanumeric characters
    touching the semantic text at either edge are ignored for anchor matching.
    Interior punctuation remains meaningful.
    """
    info = _bnk_event_identifier_info(event)
    if not info or info.get('code') is None:
        return None
    original_tail = str(info.get('tail') or '')
    tail = original_tail[1:] if original_tail.startswith('_') else original_tail
    if not tail:
        return {'core': '', 'left_noise': '', 'right_noise': '', 'tail': original_tail}
    m = re.match('^([^A-Za-z0-9]*)(.*?)([^A-Za-z0-9]*)$', tail, flags=re.DOTALL)
    if not m:
        return {'core': tail.casefold(), 'left_noise': '', 'right_noise': '', 'tail': original_tail}
    left, middle, right = (m.group(1), m.group(2), m.group(3))
    if not re.search('[A-Za-z0-9]', middle):
        return {'core': '', 'left_noise': left + middle + right, 'right_noise': '', 'tail': original_tail}
    return {'core': middle.casefold(), 'left_noise': left, 'right_noise': right, 'tail': original_tail}


def _bnk_anchor_signature(event):
    """Build a semantic DEFAULT-anchor signature while ignoring edge noise only."""
    info = _bnk_event_identifier_info(event)
    if not info:
        return None
    category = info['category']
    if info['code'] is None:
        return (category, None, (info['identifier'],))
    edge = _bnk_event_edge_noise(event)
    if edge is None:
        return None
    core = edge['core']
    if not core:
        return (category, info['code'], ())
    tokens = tuple((tok for tok in re.split('_+', core) if tok))
    return (category, info['code'], tokens)


def _bnk_default_anchor_score_from_signatures(src, dst):
    """Score DEFAULT anchors by exact semantic action after edge-noise cleanup.

    IMPORTANT: EventID action names are atomic semantic identifiers.  Do NOT
    treat one token as a prefix/suffix/sub-string of another token.  For example
    ``ReleaseSkill02`` and ``skill02`` are different actions and must never be
    considered a DEFAULT match merely because ``skill02`` is textually present
    at the end of ``ReleaseSkill02``.

    Edge punctuation/noise is already removed by _bnk_anchor_signature(); after
    that normalization the complete token sequence must match exactly.
    """
    if src is None or dst is None:
        return -1
    src_cat, src_code, src_tokens = src
    dst_cat, dst_code, dst_tokens = dst
    if src_cat != dst_cat:
        return -1
    if src_code is None or dst_code is None:
        if src_code is None and dst_code is None and src_tokens == dst_tokens:
            return 120000
        return -1
    if src_code != dst_code:
        return -1
    if src_tokens != dst_tokens:
        return -1
    return 100000 + len(src_tokens) * 2000


def _bnk_event_self_pairs(events, hero_code):
    """Build DEFAULT -> HERO pairs while keeping valid non-code SFX/VO anchors.

    GameRes lists can contain EventIDs whose payload is an alphanumeric/random
    identifier instead of a numeric hero code.  Those are still real EventIDs.
    They are allowed to act as the DEFAULT/source anchor when they are adjacent
    to the selected hero EventID in the SAME category.

    Existing numeric-code behavior is preserved otherwise, including the
    dedicated Hero-103 Skin-11 mapping.
    """
    hero_code = str(hero_code)
    events = list(events or [])
    pairs = []

    def valid_same_category(prev_event, next_event):
        prev = _bnk_event_identifier_info(prev_event)
        nxt = _bnk_event_identifier_info(next_event)
        return bool(prev and nxt and (prev['category'] == nxt['category']))
    if hero_code == '110311':
        special_targets = {'show', 'show_vo'}
        for idx, next_event in enumerate(events):
            next_code = str(_bnk_event_code(next_event) or '')
            if next_code != hero_code:
                continue
            category = _bnk_event_category(next_event)
            if category not in special_targets:
                continue
            chosen_idx = None
            if idx > 0 and valid_same_category(events[idx - 1], next_event):
                prev_info = _bnk_event_identifier_info(events[idx - 1])
                if prev_info and (prev_info['code'] is None or prev_info['code'] == '2031'):
                    chosen_idx = idx - 1
            if chosen_idx is None:
                for prev_idx in range(idx - 1, -1, -1):
                    prev_info = _bnk_event_identifier_info(events[prev_idx])
                    if not prev_info or prev_info['category'] != category:
                        continue
                    if prev_info['code'] == '2031':
                        chosen_idx = prev_idx
                        break
            if chosen_idx is not None:
                pairs.append((events[chosen_idx], next_event))
        for idx, default_event in enumerate(events[:-1]):
            next_event = events[idx + 1]
            default_code = _bnk_event_code(default_event)
            next_code = _bnk_event_code(next_event)
            if next_code != hero_code:
                continue
            category = _bnk_event_category(next_event)
            if category in special_targets:
                continue
            if valid_same_category(default_event, next_event):
                pairs.append((default_event, next_event))
            elif default_code and default_code != hero_code:
                pairs.append((default_event, next_event))
        return pairs
    for idx, default_event in enumerate(events[:-1]):
        next_event = events[idx + 1]
        next_code = _bnk_event_code(next_event)
        if str(next_code or '') != hero_code:
            continue
        category = _bnk_event_category(next_event)

        # CRITICAL: the immediate/adjacent event is an anchor only when it is
        # genuinely BASE/DEFAULT (or a valid nonnumeric shared anchor).  A
        # consecutive pair of selected-code events such as
        #   Play_2166_skill03_enhanced_hit
        #   Play_2166_skill03_enhanced_atked
        # must NEVER become 2166 -> 2166.  The selected-code EventID must keep
        # the established BASE/DEFAULT fallback instead.
        default_info = _bnk_event_identifier_info(default_event)
        default_code = default_info.get('code') if default_info else _bnk_event_code(default_event)
        if default_info and default_code == hero_code:
            continue

        if valid_same_category(default_event, next_event):
            pairs.append((default_event, next_event))
            continue

        # Show/Show_VO are strict category families. Never manufacture
        # show_vo <- show or show <- show_vo anchors.
        if category in {'show', 'show_vo'}:
            # Prefer the nearest previous same-category BASE/default occurrence.
            for prev_idx in range(idx - 1, -1, -1):
                prev = events[prev_idx]
                prev_info = _bnk_event_identifier_info(prev)
                if not prev_info or prev_info.get('category') != category:
                    continue
                if prev_info.get('code') != hero_code:
                    pairs.append((prev, next_event))
                    break
            continue
        if default_info and default_info['code'] is not None:
            pairs.append((default_event, next_event))
    return pairs


def _bnk_scope_events_to_code(events, hero_code):
    """Scope GameRes EventIDs without dropping legitimate nonnumeric IDs.

    Numeric EventIDs remain strictly scoped to the selected GameRes code.
    Every syntactically valid Play_/Stop_ EventID without a numeric code is
    retained verbatim as well, including categories that are not explicitly
    known to the legacy identifier classifier (for example ``Play_ui_huicheng``).

    Existing DEFAULT-anchor behavior is preserved for numeric selected-code
    events. Unknown/nonnumeric IDs never cause another numeric code to be
    admitted and are never converted into a guessed category/code.
    """
    events = list(events or [])
    wanted = str(hero_code or '').strip()
    if not wanted:
        return []
    generic_playstop = re.compile(r'(?i)^(?:Play|Stop)_[A-Za-z0-9_+.-]+$')
    keep = set()
    for idx, event in enumerate(events):
        info = _bnk_event_identifier_info(event)
        if info is None:
            # The legacy classifier does not know every GameRes EventID family.
            # A syntactically valid Play_/Stop_ token is still a real EventID.
            if generic_playstop.fullmatch(str(event).strip()):
                keep.add(idx)
            continue
        # Nonnumeric EventIDs are valid real EventIDs and are retained verbatim.
        if info.get('code') is None:
            keep.add(idx)
            continue
        # Numeric EventIDs remain strictly code-scoped.
        if str(info.get('code') or '') != wanted:
            continue
        keep.add(idx)
        if idx <= 0:
            continue
        prev_event = events[idx - 1]
        prev_info = _bnk_event_identifier_info(prev_event)
        curr_info = info
        if not prev_info or not curr_info:
            continue
        if prev_info['category'] != curr_info['category']:
            continue
        keep.add(idx - 1)
    return [event for idx, event in enumerate(events) if idx in keep]


def _bnk_add_shared_nonnumeric_sfxvo_events(source_scoped, target_scoped, source_all, target_all):
    """Add exact shared nonnumeric SFX/VO EventIDs from the complete code assets.

    Some SFX/VO EventIDs use an alphanumeric/random identifier instead of a
    numeric hero code. Those IDs cannot be discovered by code matching, but they
    are still real EventIDs. When the exact same EventID exists on both SOURCE
    and TARGET, preserve the shared occurrences so the normal replacement
    pipeline can keep handling them.

    Only SFX/VO are handled here. Show/Show_VO keep their dedicated HeroCostume
    variant rules. Matching is case-insensitive and occurrence counts are
    preserved up to the number present on both sides.
    """
    source_out = list(source_scoped or [])
    target_out = list(target_scoped or [])

    def key(event):
        info = _bnk_event_identifier_info(event)
        if not info or info['numeric'] or info['category'] not in {'sfx', 'vo'}:
            return None
        prefix = 'play' if str(event).casefold().startswith('play_') else 'stop'
        return (prefix, info['category'], info['identifier'])
    # The complete raw lists are only used for occurrence counting. They may
    # contain unvalidated GameRes noise, so an event is eligible here only when
    # its exact identity already survived the physical validation gate in the
    # corresponding scoped list.
    src_valid_keys = {str(e).casefold() for e in source_scoped or []}
    dst_valid_keys = {str(e).casefold() for e in target_scoped or []}
    src_all_groups = {}
    dst_all_groups = {}
    for event in source_all or []:
        if str(event).casefold() not in src_valid_keys:
            continue
        k = key(event)
        if k is not None:
            src_all_groups.setdefault(k, []).append(event)
    for event in target_all or []:
        if str(event).casefold() not in dst_valid_keys:
            continue
        k = key(event)
        if k is not None:
            dst_all_groups.setdefault(k, []).append(event)

    def count_group(events):
        counts = {}
        for event in events:
            k = key(event)
            if k is not None:
                counts[k] = counts.get(k, 0) + 1
        return counts
    src_used = count_group(source_out)
    dst_used = count_group(target_out)
    for k in sorted(set(src_all_groups) & set(dst_all_groups), key=str):
        wanted = min(len(src_all_groups[k]), len(dst_all_groups[k]))
        missing_src = max(0, wanted - src_used.get(k, 0))
        missing_dst = max(0, wanted - dst_used.get(k, 0))
        if missing_src:
            source_out.extend(src_all_groups[k][src_used.get(k, 0):src_used.get(k, 0) + missing_src])
        if missing_dst:
            target_out.extend(dst_all_groups[k][dst_used.get(k, 0):dst_used.get(k, 0) + missing_dst])
    return (source_out, target_out)


def _bnk_find_code_folder(code, preferred_parent=None):
    """Find a numeric code folder; otherwise return a BNK-containing scan root."""
    code = str(code or '').strip()
    if not re.fullmatch('\\d{3,}', code):
        return None
    candidates = []
    roots = []
    if preferred_parent:
        roots.append(preferred_parent)
    roots.append(INPUT_FOLDER)
    seen_roots = set()
    for root in roots:
        root = os.path.abspath(root)
        if root in seen_roots or not os.path.isdir(root):
            continue
        seen_roots.add(root)
        direct = os.path.join(root, code)
        if os.path.isdir(direct):
            return direct
        for dirpath, dirnames, _files in os.walk(root):
            for name in dirnames:
                if name == code:
                    candidates.append(os.path.join(dirpath, name))
    if candidates:
        candidates.sort(key=lambda x: (x.count(os.sep), x.casefold()))
        return candidates[0]
    # No dedicated numeric folder: return the nearest root only when it contains
    # physical BNK files. The ownership gate below will select only this code's
    # BNKs, so borrowed/foreign banks cannot become authority accidentally.
    for root in roots:
        root = os.path.abspath(root)
        if not os.path.isdir(root):
            continue
        for dirpath, _dirs, files in os.walk(root):
            if any(str(name).casefold().endswith('.bnk') for name in files):
                return root
    return None


def _bnk_extract_plain_eventids_from_bnk(raw_bytes):
    """Extract literal Play_/Stop_ EventID strings physically embedded in a BNK."""
    if not raw_bytes:
        return []
    values = []
    seen = set()
    pattern = re.compile(b'(?i)(?:play|stop)_[A-Za-z0-9_]{1,255}')
    for match in pattern.finditer(raw_bytes):
        try:
            value = match.group(0).decode('ascii', errors='ignore')
        except Exception:
            continue
        key = value.casefold()
        if key in seen:
            continue
        seen.add(key)
        values.append(value)
    return values


def _bnk_parse_hirc_event_ids(raw_bytes):
    """Fast Wwise BNK scan: return HIRC Event object IDs (type 2)."""
    if not raw_bytes:
        return set()
    data = raw_bytes
    found = set()
    search = 0
    while True:
        pos = data.find(b'HIRC', search)
        if pos < 0:
            break
        if pos + 12 > len(data):
            break
        try:
            chunk_size = struct.unpack_from('<I', data, pos + 4)[0]
            end = min(len(data), pos + 8 + chunk_size)
            cursor = pos + 8
            if cursor + 4 > end:
                search = pos + 4
                continue
            object_count = struct.unpack_from('<I', data, cursor)[0]
            cursor += 4
            ok = True
            for _ in range(object_count):
                if cursor + 9 > end:
                    ok = False
                    break
                object_type = data[cursor]
                object_length = struct.unpack_from('<I', data, cursor + 1)[0]
                object_id = struct.unpack_from('<I', data, cursor + 5)[0]
                cursor += 5 + object_length
                if cursor > end:
                    ok = False
                    break
                if object_type == 2:
                    found.add(object_id)
            if ok:
                search = end
                continue
        except Exception:
            pass
        search = pos + 4
    return found


def _bnk_physical_categories_in_folder(folder_path):
    """Return BNK categories physically present in one code folder.

    Physical presence is intentionally determined from the actual .bnk
    filenames, not from EventID extraction. This distinction matters when a
    GameRes TextAsset contains an EventID family that has no corresponding
    physical BNK in the selected target folder (for example VO on code 1228).

    A category becomes BNK-authoritative only when at least one physical BNK
    of that category exists. If the category is absent physically, its
    GameRes EventIDs are left completely intact as the fallback/default source.
    `vo_*_egg` is excluded because it is not the normal VO bank family handled
    by this generator.
    """
    found = set()
    if not folder_path or not os.path.isdir(folder_path):
        return found
    for dirpath, _dirs, files in os.walk(folder_path):
        for name in files:
            if not str(name).lower().endswith('.bnk'):
                continue
            rel = os.path.join(dirpath, name)
            cat = _bnk_category_from_filename(rel)
            if not cat:
                continue
            if cat == 'vo' and '_egg' in str(name).lower():
                continue
            found.add(cat)
    return found


def _bnk_fnv1a_hash(name):
    """Canonical 32-bit FNV-1a hash used by many Wwise/GameRes builds."""
    value = 2166136261
    for char in str(name).lower():
        value ^= ord(char)
        value = (value * 16777619) & 0xFFFFFFFF
    return value


def _bnk_fnv1a_hash_exact_case(name):
    """Case-preserving FNV-1a variant used by some generated EventID tables."""
    value = 2166136261
    for char in str(name):
        value ^= ord(char)
        value = (value * 16777619) & 0xFFFFFFFF
    return value


def _bnk_hash_lookup_keys(name):
    """Return all historical/canonical hash forms used for physical BNK lookup."""
    keys = [get_hash(name), _bnk_fnv1a_hash(name), _bnk_fnv1a_hash_exact_case(name)]
    return list(dict.fromkeys(int(x) & 0xFFFFFFFF for x in keys))


def _bnk_hash_lookup_variants(name):
    """Generate safe hash aliases for GameRes edge-noise forms.

    The original EventID spelling remains the value returned to the generator.
    These aliases only widen physical-BNK presence detection so a harmless edge
    marker such as ``Play_1881_atk_`` can still recognize a BNK containing the
    clean physical form ``Play_1881_atk``. Interior punctuation is preserved.
    """
    value = str(name or '').strip()
    variants = [value]
    if value:
        # Remove only non-alphanumeric characters touching the payload edges.
        m = re.match(r'(?i)^(play|stop)_(.*)$', value)
        if m:
            head, payload = m.group(1), m.group(2)
            clean_payload = re.sub(r'^[^A-Za-z0-9]+', '', payload)
            clean_payload = re.sub(r'[^A-Za-z0-9]+$', '', clean_payload)
            if clean_payload:
                variants.append(f'{head}_{clean_payload}')
    out = []
    seen = set()
    for item in variants:
        key = item.casefold()
        if key in seen:
            continue
        seen.add(key)
        out.append(item)
    return out


def _bnk_get_known_hash_map(known_events):
    """Build the v6 hash map once and reuse it across SOURCE/TARGET scans.

    This is a cache-only optimization: the generated mapping is byte-for-byte
    equivalent to the v6 local ``known_hashes`` dictionary.
    """
    events = tuple(str(e) for e in (known_events or []))
    cached = _BNK_KNOWN_HASH_CACHE.get(events)
    if cached is not None:
        return cached
    known_hashes = {}
    for event in events:
        try:
            for variant in _bnk_hash_lookup_variants(event):
                for key in _bnk_hash_lookup_keys(variant):
                    known_hashes.setdefault(key, []).append(event)
        except Exception:
            pass
    for key in list(known_hashes):
        known_hashes[key] = list(dict.fromkeys(known_hashes[key]))
    _BNK_KNOWN_HASH_CACHE[events] = known_hashes
    return known_hashes


def _bnk_find_known_hashes_fast(raw_bytes, known_hashes):
    """Find v6's 4-byte little-endian hash hits without changing hit order.

    v6 checks every byte offset and inserts the first occurrence of each hit into
    a set.  We scan the same four alignment lanes quickly, remember each hit's
    earliest byte position, then replay those first-hit insertions in the exact
    order v6 would encounter them.
    """
    if not raw_bytes or not known_hashes or len(raw_bytes) < 4:
        return []
    wanted = known_hashes
    first_pos = {}
    n = len(raw_bytes)
    try:
        # This tool runs on little-endian Windows/Linux hosts.  ``cast('I')``
        # therefore has exactly the same byte interpretation as v6's
        # int.from_bytes(..., 'little').
        native_little = struct.pack('=I', 1) == b'\x01\x00\x00\x00'
        if native_little:
            base = memoryview(raw_bytes)
            for offset in range(4):
                count = (n - offset) // 4
                if count <= 0:
                    continue
                end = offset + count * 4
                words = base[offset:end].cast('I')
                pos = offset
                for value in words:
                    value = int(value) & 0xFFFFFFFF
                    if value in wanted and value not in first_pos:
                        first_pos[value] = pos
                    pos += 4
            return sorted(first_pos, key=first_pos.get)
    except (TypeError, ValueError, BufferError):
        pass

    # Exact v6-equivalent fallback for unusual buffer/platform cases.
    data = raw_bytes
    window = int.from_bytes(data[:4], 'little', signed=False)
    if window in wanted:
        first_pos[window] = 0
    for i in range(4, n):
        window = (window >> 8) | (data[i] << 24)
        if window in wanted and window not in first_pos:
            first_pos[window] = i - 3
    return sorted(first_pos, key=first_pos.get)


def _bnk_scan_eventids_in_folder(folder_path, known_events=None, scan_code=None, loadres_ownership=None, verbose=False):
    """Scan ONLY relevant physical BNKs for literal and hashed EventID evidence.

    The scanner still performs the full physical read used by the original
    EventID authority path: literal strings + HIRC Event IDs + known 4-byte
    Wwise hash matches. The important difference is timing: when ``scan_code``
    is supplied, ownership is decided from LoadResModule/file identity BEFORE
    the BNK bytes are opened. This prevents borrowed/default BNKs from causing
    huge unnecessary scans.
    """
    result = []
    if not folder_path or not os.path.isdir(folder_path):
        return result

    known_hashes = _bnk_get_known_hash_map(known_events)
    wanted = str(scan_code or '').strip().lstrip('0') or '0' if scan_code is not None else None
    ownership = loadres_ownership if isinstance(loadres_ownership, dict) else None
    allowed_identity = set(ownership.get(wanted, set())) if ownership is not None and wanted is not None else None

    def is_owned_filename(name):
        if scan_code is None:
            return True
        base = os.path.basename(name)
        if not base.casefold().endswith('.bnk'):
            return False
        if _bnk_is_zzp(base):
            return False
        if allowed_identity is not None:
            ident = _akm_bnk_identity(_bnk_strip_language(base))
            if not ident:
                return False
            family, parsed_code, _has_version = ident
            family = str(family).casefold().strip()
            if _akm_bnk_is_zzp_family(family) or _akm_bnk_is_vo_egg_family(family):
                return False
            key = (family, str(parsed_code).lstrip('0') or '0')
            return key in allowed_identity
        file_code = _bnk_code_from_filename(base)
        if file_code is None:
            return False
        return (str(file_code).strip().lstrip('0') or '0') == wanted

    for dirpath, _dirs, files in os.walk(folder_path):
        for name in sorted(files, key=str.casefold):
            if not name.lower().endswith('.bnk') or not is_owned_filename(name):
                continue
            path = os.path.join(dirpath, name)
            try:
                if verbose:
                    _elog(Fore.LIGHTBLACK_EX + f'  [BNK OPEN] {os.path.relpath(path, INPUT_FOLDER).replace(os.sep, "/")}')
                with open(path, 'rb') as fh:
                    raw = fh.read()
            except OSError as exc:
                result.append({'path': os.path.relpath(path, INPUT_FOLDER).replace(os.sep, '/'), 'literal': [], 'known_hash': [], 'eventids': [], 'size': None, 'error': str(exc)})
                continue

            literal = _bnk_extract_plain_eventids_from_bnk(raw)
            hirc_ids = _bnk_parse_hirc_event_ids(raw)
            hit_hashes = set()
            hit_hashes.update(int(x) & 0xFFFFFFFF for x in hirc_ids)
            hit_hashes.update(_bnk_find_known_hashes_fast(raw, known_hashes))

            hash_hits = []
            for event_hash in hit_hashes:
                hash_hits.extend(known_hashes.get(event_hash, []))
            hash_hits = list(dict.fromkeys(hash_hits))
            eventids = list(dict.fromkeys(literal + hash_hits))
            rel = os.path.relpath(path, INPUT_FOLDER).replace(os.sep, '/')
            result.append({'path': rel, 'literal': literal, 'known_hash': hash_hits, 'eventids': eventids, 'size': len(raw), 'error': None})
            if verbose:
                _elog(Fore.LIGHTCYAN_EX + f'  [BNK READ] {os.path.basename(path)} | literal={len(literal)} HIRC={len(hirc_ids)} hash={len(hash_hits)} EventID={len(eventids)}')
    return result


def _bnk_collect_scanned_eventids(scans):
    """Flatten EventIDs detected across all scanned BNKs, preserving order."""
    out, seen = ([], set())
    for item in scans or []:
        for event in item.get('eventids', []) or []:
            key = event.casefold()
            if key in seen:
                continue
            seen.add(key)
            out.append(event)
    return out


def _bnk_physical_semantic_key(event):
    """Build a BNK-vs-GameRes identity key while IGNORING the numeric hero code.

    The physical BNK is authoritative when its category actually exists.  The
    numeric token embedded in the GameRes EventID is not an authority for that
    comparison because real BNKs can use a different/default/shared code.
    Edge punctuation around the semantic tail is ignored; interior structure is
    preserved so unrelated actions do not collapse into one another.
    """
    value = str(event or '').strip()
    if not value:
        return None
    info = _bnk_event_identifier_info(value)
    if not info:
        return None
    op = value.split('_', 1)[0].casefold() if '_' in value else ''
    category = info.get('category')
    if info.get('code') is None:
        return (op, category, ('NONNUM', info.get('identifier', '').casefold()))
    edge = _bnk_event_edge_noise(value)
    if edge is None:
        return None
    core = str(edge.get('core') or '').casefold()
    tokens = tuple(tok for tok in re.split('_+', core) if tok)
    return (op, category, tokens)


def _bnk_build_physical_variant_index(actual_eventids):
    """Index physical EventIDs once so repeated pair lookups stay cheap.

    The index preserves original occurrence order for exact matches and stores
    the original spelling plus semantic identity for the same selection rules as
    _bnk_choose_physical_variant().
    """
    exact = {}
    semantic = {}
    for idx, raw_actual in enumerate(actual_eventids or []):
        actual = str(raw_actual or '').strip()
        if not actual:
            continue
        info = _bnk_event_identifier_info(actual)
        if info is None:
            continue
        actual_code = info.get('code')
        if actual_code is not None:
            actual_code = str(actual_code).lstrip('0') or '0'
        exact.setdefault(actual_code, {}).setdefault(actual.casefold(), []).append((idx, actual))
        actual_key = _bnk_physical_semantic_key(actual)
        if actual_key is not None:
            semantic.setdefault(actual_code, {}).setdefault(actual_key, []).append((idx, actual))
    return {'exact': exact, 'semantic': semantic}


def _bnk_choose_physical_variant(game_event, code, actual_eventids, allowed_codes=None, _prepared_index=None):
    """Choose the same physical-BNK EventID as v6, using an optional prebuilt index."""
    if not game_event or not actual_eventids:
        return None
    game_value = str(game_event).strip()
    game_info = _bnk_event_identifier_info(game_value)
    if game_info is None:
        return None
    game_key = _bnk_physical_semantic_key(game_value)
    if game_key is None:
        return None

    if allowed_codes is None:
        allowed = set()
        selected = str(code or '').lstrip('0') or '0'
        if selected and selected != '0':
            allowed.add(selected)
    else:
        allowed = {str(x).lstrip('0') or '0' for x in allowed_codes if str(x).strip()}
        allowed.discard('0')

    index = _prepared_index if _prepared_index is not None else _bnk_build_physical_variant_index(actual_eventids)
    exact_map = index.get('exact', {})
    semantic_map = index.get('semantic', {})

    # Numeric and nonnumeric identities remain mutually exclusive exactly as v6.
    want_code = game_info.get('code')
    if want_code is not None:
        want_code = str(want_code).lstrip('0') or '0'
        candidate_codes = set(allowed) if allowed else set(exact_map) | set(semantic_map)
        candidate_codes = {c for c in candidate_codes if c is not None}
    else:
        candidate_codes = {None}
        if allowed:
            # v6's normalized allowed-code set never contains None, so a
            # nonnumeric request cannot match a physical numeric code when a
            # numeric scope is explicitly supplied.
            candidate_codes = set()

    # Exact match: return the FIRST occurrence in physical-BNK order.
    exact_best = None
    exact_key = game_value.casefold()
    for actual_code in candidate_codes:
        rows = exact_map.get(actual_code, {}).get(exact_key, ())
        for idx, actual in rows:
            if exact_best is None or idx < exact_best[0]:
                exact_best = (idx, actual)
    if exact_best is not None:
        return exact_best[1]

    # Semantic match: v6 chooses min((len(actual), actual.casefold())) with
    # stable original-order behavior for exact ties.
    semantic_candidates = []
    for actual_code in candidate_codes:
        rows = semantic_map.get(actual_code, {}).get(game_key, ())
        if rows:
            semantic_candidates.extend(rows)
    if not semantic_candidates:
        return None
    return min(semantic_candidates, key=lambda row: (len(row[1]), row[1].casefold(), row[0]))[1]


def _bnk_overlay_pairs_from_physical_bnks(pairs, code, actual_eventids):
    """Overlay physical BNK spellings when a corresponding physical EventID exists.

    Missing matches are intentionally left untouched here.  The final TARGET
    generator performs the stronger rule: when a physical BNK category exists
    but the GameRes event is absent from the physical BNK, the TARGET line falls
    back to the BASE/DEFAULT anchor instead of inventing the GameRes event.
    """
    out = []
    actual_eventids = list(actual_eventids or [])
    physical_index = _bnk_build_physical_variant_index(actual_eventids) if actual_eventids else None
    for anchor, event in list(pairs or []):
        allowed_codes = {str(code or '')}
        anchor_code = _bnk_event_code(anchor)
        if anchor_code:
            allowed_codes.add(str(anchor_code))
        physical = _bnk_choose_physical_variant(
            event, code, actual_eventids, allowed_codes=allowed_codes, _prepared_index=physical_index
        )
        out.append((anchor, physical if physical is not None else event))
    return out


def _bnk_build_reversed_missing_category_pairs(source_events, source_code, target_events, target_code):
    """Build extra TXT pairs for categories missing from SOURCE but present in TARGET."""
    if not source_events or not target_events:
        return []
    source_categories = {_bnk_event_category(e) for e in source_events if e}
    target_categories = {_bnk_event_category(e) for e in target_events if e}
    missing_categories = [cat for cat in ('sfx', 'vo') if cat not in source_categories and cat in target_categories]
    if not missing_categories:
        return []
    target_pairs = _bnk_event_self_pairs(target_events, target_code)
    extra = []
    for category in missing_categories:
        for default_event, target_event in target_pairs:
            if _bnk_event_category(target_event) == category:
                extra.append((target_event, default_event))
    return extra


def _bnk_derive_target_event_from_source(source_event, source_code, target_code):
    """Derive a TARGET EventID candidate from the SOURCE EventID by code substitution only.

    This is a skin-to-skin bridge for cases where GameRes TARGET does not advertise
    its own numeric EventID even though the TARGET physical BNK really contains the
    corresponding action. Semantic tail/punctuation is preserved verbatim.
    """
    value = str(source_event or '').strip()
    src = str(source_code or '').strip()
    dst = str(target_code or '').strip()
    if not value or not src or not dst or src == dst:
        return None
    patterns = (
        rf'(?i)^((?:play|stop)_(?:show_vo|show|vo|sfx)_)({re.escape(src)})(.*)$',
        rf'(?i)^((?:play|stop)_)(?:{re.escape(src)})(.*)$',
    )
    m = re.fullmatch(patterns[0], value)
    if m:
        return f'{m.group(1)}{dst}{m.group(3)}'
    m = re.fullmatch(patterns[1], value)
    if m:
        return f'{m.group(1)}{dst}{m.group(2)}'
    return None


def _bnk_choose_source_derived_target_physical(source_event, source_code, target_code, target_bnk_eventids):
    """Find a physical TARGET EventID corresponding to one SOURCE EventID.

    GameRes TARGET is not required to advertise the EventID. The SOURCE semantic
    identity is converted to TARGET code, then physical BNK evidence decides whether
    that TARGET EventID actually exists. This preserves physical-BNK authority while
    making skin-to-skin EventID pairing possible when TARGET GameRes is sparse/base-only.
    """
    candidate = _bnk_derive_target_event_from_source(source_event, source_code, target_code)
    if not candidate or not target_bnk_eventids:
        return None
    allowed_codes = {str(target_code or '').strip()}
    base_code = _generator_base_code_for_selected_code(str(target_code or '').strip())
    if base_code:
        allowed_codes.add(str(base_code).strip())
    return _bnk_choose_physical_variant(
        candidate, target_code, target_bnk_eventids,
        allowed_codes=allowed_codes,
    )


def _bnk_filter_herocostume_to_physical_categories(events, physical_categories, enforce):
    """Keep HeroCostume Show/Show_VO metadata available for fallback/reverse."""
    return list(events or [])


def _bnk_physical_owned_normal_scans(scans, code, loadres_ownership=None):
    """Return owned normal physical BNK scan rows; ZZP is never ownership evidence."""
    return list(_bnk_owned_physical_scans_for_code(scans or [], code, loadres_ownership=loadres_ownership))


def _bnk_target_source_pairs(source_events, source_code, target_events, target_code,
                             source_pairs_override=None, target_pairs_override=None,
                             target_available_events=None, source_bnk_eventids=None,
                             target_bnk_eventids=None, target_bnk_evidence=False,
                             target_pair_bnk_available=None,
                             source_bnk_categories=None, target_bnk_categories=None):
    """Build final TARGET/SOURCE EventID lines using physical-BNK authority.

    FINAL AUTHORITY RULES:
      1. A physical BNK category exists -> that category is BNK-authoritative.
      2. For each GameRes target event in that category:
         * matching physical EventID (semantic match; numeric code may differ)
           -> use the physical BNK EventID;
         * no matching physical EventID -> fallback to the GameRes BASE/DEFAULT
           anchor, NOT the GameRes target EventID.
      3. No physical BNK category exists -> use GameRes target EventID exactly.

    Therefore a GameRes-only VO family such as code 1228 with no physical VO BNK
    remains GameRes-driven, while a target that physically owns a VO BNK cannot
    invent a GameRes-only VO EventID that is absent from that BNK.

    SOURCE remains GameRes-backed unless a corresponding physical SOURCE BNK
    EventID exists; physical SOURCE spellings can therefore still override the
    GameRes source event without changing the old source fallback semantics.
    """
    source_pairs = (
        list(source_pairs_override)
        if source_pairs_override is not None
        else _bnk_event_self_pairs(source_events, source_code)
    )

    # SOURCE physical BNK: use the real physical spelling when a corresponding
    # EventID exists, otherwise retain GameRes source event as its fallback.
    if source_bnk_eventids:
        source_pairs = _bnk_overlay_pairs_from_physical_bnks(
            source_pairs, source_code, source_bnk_eventids
        )

    if target_events is None and target_pairs_override is None:
        return [item for pair in source_pairs for item in pair]

    target_pairs = (
        list(target_pairs_override)
        if target_pairs_override is not None
        else _bnk_event_self_pairs(target_events, target_code)
    )

    # A category is BNK-authoritative ONLY when a physical .bnk of that category
    # exists in the target folder.  The existence of EventID evidence alone is
    # not enough because a hash hit can come from another shared/default family.
    if target_bnk_categories is None:
        target_bnk_categories = set()
        for eid in target_bnk_eventids or []:
            cat = _bnk_event_category(eid)
            if cat:
                target_bnk_categories.add(cat)
    else:
        target_bnk_categories = set(target_bnk_categories)

    adjusted_target_pairs = []
    physical_fallback_indices = set()
    physical_hits = {}
    physical_fallbacks = {}
    target_physical_ids = list(target_bnk_eventids or [])
    target_physical_index = (_bnk_build_physical_variant_index(target_physical_ids) if target_physical_ids else None)
    for pair_index, (anchor, event) in enumerate(target_pairs):
        category = _bnk_event_category(event)
        if category not in target_bnk_categories:
            # NO physical BNK for this category -> GameRes is authoritative.
            adjusted_target_pairs.append((anchor, event))
            continue

        allowed_codes = {str(target_code or '')}
        anchor_code = _bnk_event_code(anchor)
        if anchor_code:
            allowed_codes.add(str(anchor_code))
        physical = _bnk_choose_physical_variant(
            event, target_code, target_physical_ids, allowed_codes=allowed_codes, _prepared_index=target_physical_index
        )
        if physical is not None:
            adjusted_target_pairs.append((anchor, physical))
            physical_hits[category] = physical_hits.get(category, 0) + 1
        else:
            # Physical BNK category exists, but this particular GameRes EVENT is
            # not represented in the physical BNK. Keep the GameRes event here
            # so matching still uses its DEFAULT anchor, then force this selected
            # pair to DEFAULT at the final output stage only.
            adjusted_target_pairs.append((anchor, event))
            physical_fallback_indices.add(pair_index)
            physical_fallbacks[category] = physical_fallbacks.get(category, 0) + 1

    if physical_hits or physical_fallbacks:
        hit_note = ', '.join(f'{k}={v}' for k, v in sorted(physical_hits.items())) or 'none'
        fb_note = ', '.join(f'{k}={v}' for k, v in sorted(physical_fallbacks.items())) or 'none'
        _elog(Fore.LIGHTCYAN_EX + f'[BNK AUTHORITY] physical matches: {hit_note} | fallback DEFAULT: {fb_note}')

    target_anchors = [anchor for anchor, _event in adjusted_target_pairs]
    target_events_only = [event for _anchor, event in adjusted_target_pairs]
    chosen_for_source = {}
    used_target = set()

    # Reverse TARGET->BASE/DEFAULT pairs are intentionally GameRes-authoritative.
    # They must not consume a physical TARGET match or inherit a physical-BNK
    # fallback/overlay.  Normal (non-reverse) source pairs keep the existing
    # physical-BNK authority rules below.
    reverse_source_indices = set()
    base_code_for_reverse = _generator_base_code_for_selected_code(str(target_code or '').strip())
    for src_idx, (default_event, source_event) in enumerate(source_pairs):
        if _bnk_event_code(default_event) == str(target_code or '').strip() and \
           base_code_for_reverse and _bnk_event_code(source_event) == str(base_code_for_reverse) and \
           _bnk_event_category(default_event) == _bnk_event_category(source_event) and \
           _bnk_event_category(source_event) in {'sfx', 'vo'}:
            reverse_source_indices.add(src_idx)

    # PASS 1: exact RAW anchor matches.
    exact_buckets = {}
    for idx, anchor in enumerate(target_anchors):
        exact_buckets.setdefault(str(anchor).casefold(), []).append(idx)
    for src_idx, (default_event, _source_event) in enumerate(source_pairs):
        if src_idx in reverse_source_indices:
            continue
        bucket = exact_buckets.get(str(default_event).casefold(), [])
        while bucket and bucket[0] in used_target:
            bucket.pop(0)
        if bucket:
            chosen_idx = bucket.pop(0)
            used_target.add(chosen_idx)
            chosen_for_source[src_idx] = chosen_idx

    # PASS 2: global fuzzy DEFAULT-anchor matching.
    # Performance-only optimization: v6 rejects candidates whenever category,
    # numeric code, or token count is incompatible. Bucket by those exact
    # prerequisites first, then run the original scorer inside each bucket.
    # Candidate tuple construction and final sort are intentionally unchanged.
    _anchor_sig_cache = {}
    def _cached_anchor_sig(value):
        key = str(value)
        if key not in _anchor_sig_cache:
            _anchor_sig_cache[key] = _bnk_anchor_signature(value)
        return _anchor_sig_cache[key]

    target_fuzzy_buckets = {}
    for dst_idx, target_anchor in enumerate(target_anchors):
        sig = _cached_anchor_sig(target_anchor)
        if sig is None:
            continue
        cat, code, tokens = sig
        if code is None:
            bucket_key = ('n', cat, tokens)
        else:
            bucket_key = ('n', cat, code, len(tokens))
        target_fuzzy_buckets.setdefault(bucket_key, []).append(dst_idx)

    candidates = []
    for src_idx, (default_event, _source_event) in enumerate(source_pairs):
        if src_idx in reverse_source_indices or src_idx in chosen_for_source:
            continue
        sig = _cached_anchor_sig(default_event)
        if sig is None:
            continue
        cat, code, tokens = sig
        if code is None:
            bucket_key = ('n', cat, tokens)
        else:
            bucket_key = ('n', cat, code, len(tokens))
        for dst_idx in target_fuzzy_buckets.get(bucket_key, ()): 
            if dst_idx in used_target:
                continue
            score = _bnk_default_anchor_score_from_signatures(sig, _cached_anchor_sig(target_anchors[dst_idx]))
            if score < 0:
                continue
            order_distance = abs(src_idx - dst_idx)
            candidates.append((score, -order_distance, -src_idx, -dst_idx, src_idx, dst_idx))
    candidates.sort(reverse=True)
    used_sources = set(chosen_for_source)
    for _score, _near, _src_order, _dst_order, src_idx, dst_idx in candidates:
        if src_idx in used_sources or dst_idx in used_target:
            continue
        chosen_for_source[src_idx] = dst_idx
        used_sources.add(src_idx)
        used_target.add(dst_idx)

    output = []
    derived_hits = 0
    for src_idx, (default_event, source_event) in enumerate(source_pairs):
        if src_idx in reverse_source_indices:
            output.extend((default_event, source_event))
            continue
        dst_idx = chosen_for_source.get(src_idx)
        if dst_idx is None:
            direct_target = _bnk_choose_source_derived_target_physical(
                source_event, source_code, target_code, target_physical_ids
            )
            if direct_target is not None:
                derived_hits += 1
                output.extend((direct_target, source_event))
                continue
            output.extend((default_event, source_event))
            continue
        candidate_target_event = target_events_only[dst_idx]
        # FINAL TARGET-SIDE SAFETY: a matched TARGET EventID may only carry the
        # selected TARGET code or its canonical BASE/DEFAULT code. A foreign
        # numeric code (for example SOURCE 2166 leaking into TARGET 2163) is
        # never a valid replacement candidate. In that case use the already
        # matched SOURCE DEFAULT/BASE anchor instead. This is the generic
        # fallback rule and must never copy SOURCE EventID onto TARGET.
        candidate_code = _bnk_event_code(candidate_target_event)
        target_allowed_codes = {str(target_code or '').lstrip('0') or '0'}
        target_base_code = _generator_base_code_for_selected_code(str(target_code or '').strip())
        if target_base_code:
            target_allowed_codes.add(str(target_base_code).lstrip('0') or '0')
        foreign_target_code = candidate_code is not None and (
            str(candidate_code).lstrip('0') or '0'
        ) not in target_allowed_codes
        # Per-pair physical-BNK fallback: only this pair collapses to DEFAULT
        # when its physical BNK category exists but the event is absent.
        if dst_idx in physical_fallback_indices or foreign_target_code:
            output.extend((default_event, source_event))
        else:
            output.extend((candidate_target_event, source_event))
    if derived_hits:
        _elog(Fore.LIGHTBLUE_EX + f'[BNK SKIN-TO-SKIN PHYSICAL BRIDGE] {source_code} -> {target_code}: {derived_hits} TARGET EventID(s) derived from SOURCE semantics and confirmed by physical BNK.')

    # When source_pairs_override is supplied, the caller has already merged
    # target-only categories into that cleaned source-pair list.  Re-adding the
    # raw reversed pairs here would duplicate them and can reintroduce a dirty
    # pre-cleanup prefix alongside the confirmed cleaned spelling.
    if source_pairs_override is None:
        reversed_missing = _bnk_build_reversed_missing_category_pairs(
            source_events, source_code, target_events, target_code
        )
        if reversed_missing:
            output.extend(item for pair in reversed_missing for item in pair)
    return output


def _bnk_find_herocostume_file(preferred_parent=None):
    """Find HeroCostume_native.unity3d, preferring the GameRes sibling folder."""
    roots = []
    if preferred_parent:
        roots.append(os.path.abspath(preferred_parent))
    roots.append(os.path.abspath(INPUT_FOLDER))
    seen_roots = set()
    matches = []
    for root in roots:
        if root in seen_roots or not os.path.isdir(root):
            continue
        seen_roots.add(root)
        direct = os.path.join(root, 'HeroCostume_native.unity3d')
        if os.path.isfile(direct):
            return direct
        for dirpath, _dirs, files in os.walk(root):
            for name in files:
                if name.casefold() == 'herocostume_native.unity3d':
                    matches.append(os.path.join(dirpath, name))
    if not matches:
        return None
    matches.sort(key=lambda x: (x.count(os.sep), x.casefold()))
    return matches[0]


def _bnk_costume_owner_code(hero_number):
    """Map a HeroCostume Hero####_add identifier to its logical BNK owner code.

    HeroCostume does not guarantee that the numeric suffix of Play_show/Play_show_vo
    is the same as the code of the asset block that consumes it.  Ownership therefore
    comes from the HeroCostume block's Hero marker, not from the EventID suffix itself.

    Mapping rules:
      * 3-digit-or-shorter Hero numbers stay on the historical 1000+hero rule.
      * ANY 4-digit Hero number beginning with ``1`` maps to the corresponding 2xxx
        logical BNK code (e.g. Hero1042 -> 2042, Hero1174 -> 2174,
        Hero1263 -> 2263, Hero1301 -> 2301).
      * Other 4-6 digit markers remain unchanged.
      * Very long markers retain the existing last-6-digit behavior.

    This fixes Show/Show_VO extraction for codes above 2199 without changing the
    EventID parser or any non-BNK feature.
    """
    digits = re.sub('\\D', '', str(hero_number or ''))
    if not digits:
        return ''
    digits = digits.lstrip('0') or '0'
    if len(digits) <= 3:
        return str(1000 + int(digits))
    if len(digits) == 4 and digits.startswith('1'):
        return '2' + digits[1:]
    if len(digits) > 6:
        return digits[-6:]
    return digits


def _bnk_extract_herocostume_show_records(path, wanted_codes=None):
    """Extract Show/Show_VO records with HeroCostume block ownership.

    Show/Show_VO EventIDs may have an optional variant tail after the numeric
    code, for example:
      Play_show_vo_1897
      Play_show_vo_1897_01
      Play_show_2169_idle01
      Play_show_2167_idle_01

    The original text is preserved exactly.  Variant normalization is handled
    later by the pair resolver; ownership still comes from the nearest
    HeroCostume block, never from the EventID suffix alone.
    """
    if not path or not os.path.isfile(path):
        return []
    wanted = None
    if wanted_codes is not None:
        wanted = {str(c).lstrip('0') or '0' for c in wanted_codes}
    try:
        raw = Path(path).read_bytes()
    except OSError:
        return []
    try:
        runs = _bnk_glist_extract_strings(raw)
    except Exception:
        runs = []
    records = []
    current_owner = ''
    current_hero = ''
    hero_pat = re.compile('^Hero(\\d+)_add$', re.IGNORECASE)
    for raw_value in runs:
        value = str(raw_value).strip()
        hm = hero_pat.fullmatch(value)
        if hm:
            current_hero = hm.group(1)
            current_owner = _bnk_costume_owner_code(current_hero)
            continue
        sig = _bnk_herocostume_event_signature(value)
        if not sig:
            continue
        if not current_owner:
            continue
        if wanted is not None and current_owner not in wanted:
            continue
        if not value.casefold().startswith(('play_', 'stop_')):
            canonical_event = 'Play_' + value
        else:
            canonical_event = value
        records.append({'event': canonical_event, 'raw_event': value, 'owner_code': current_owner, 'hero_number': current_hero, 'category': sig[0], 'variant': sig[2]})
    return records


def _bnk_herocostume_event_signature(event):
    """Return (category, code, normalized_variant) for HeroCostume Show/Show_VO.

    HeroCostume may store symbolic tail/noise after the numeric EventID code.
    Keep the numeric code authoritative, while allowing printable separators and
    punctuation in the post-code portion.  This is important for older heroes
    whose Show/Show_VO aliases are not formatted as a plain ``_01`` tail.
    """
    value = str(event or '').strip().casefold()
    if not value:
        return None
    m = re.fullmatch('(?:(?:play|stop)_)?(show_vo|show)_(\\d{3,})(.*)', value, flags=re.IGNORECASE)
    if not m:
        return None
    category = m.group(1).casefold()
    code = str(m.group(2)).lstrip('0') or '0'
    tail = m.group(3) or ''
    if tail:
        if not _bnk_is_eventid_text(tail):
            return None
    variant = re.sub('[^a-z0-9]+', '', tail.casefold())
    return (category, code, variant)


def _bnk_build_herocostume_show_pairs(source_events, target_events, source_code, target_code):
    """Build HeroCostume Show/Show_VO pairs while preserving EVERY occurrence.

    HeroCostume can contain a BASE EventID together with one or more additional
    variants such as ``_01``, ``_02`` and so on.  The source and target do not
    necessarily contain the same number of occurrences.  The required rule is:

      * BASE / lowest variant is processed first.
      * Matching variants are paired together when both sides contain them.
      * When one side has an additional variant that the other side does not
        have, the missing side's primary (lowest) EventID is repeated.
      * Therefore the shorter side is intentionally duplicated so that ALL
        Show/Show_VO occurrences from the longer side remain in the output.
      * Duplicate occurrences are preserved; they are NOT deduplicated.
      * ``idle01`` and ``idle_01`` share the same normalized variant key.

    Examples:
      SOURCE: ``Play_show_vo_1898``
      TARGET: ``Play_show_vo_1897``, ``Play_show_vo_1897_01``
      -> ``1897 <- 1898``, ``1897_01 <- 1898``

      SOURCE: ``Play_show_vo_1897``, ``Play_show_vo_1897_01``
      TARGET: ``Play_show_vo_1898``
      -> ``1898 <- 1897``, ``1898 <- 1897_01``

    Contextual HeroCostume ownership is still authoritative.  Numeric EventID
    codes are not used to decide ownership here; they only remain part of the
    parsed signature.
    """
    source_code = str(source_code or '').lstrip('0') or '0'
    target_code = str(target_code or '').lstrip('0') or '0'
    src_all = [e for e in source_events or [] if _bnk_herocostume_event_signature(e)]
    dst_all = [e for e in target_events or [] if _bnk_herocostume_event_signature(e)]
    if not src_all or not dst_all:
        return []

    def category_events(events, category):
        return [e for e in events if (_bnk_herocostume_event_signature(e) or (None, None, None))[0] == category]

    def variant_key(event):
        sig = _bnk_herocostume_event_signature(event)
        return sig[2] if sig else None

    def variant_sort_key(variant, first_seen):
        """BASE first, then numeric/numbered variants, then other variants."""
        v = str(variant or '')
        if not v:
            return (0, 0, '', first_seen)
        nums = re.findall('\\d+', v)
        first_num = int(nums[0]) if nums else 10 ** 9
        text_rank = 1 if nums else 2
        return (text_rank, first_num, v, first_seen)

    def primary_event(events):
        """Return the least-variant occurrence, preferring BASE."""
        if not events:
            return None
        best = None
        best_key = None
        for idx, event in enumerate(events):
            key = variant_sort_key(variant_key(event), idx)
            if best is None or key < best_key:
                best = event
                best_key = key
        return best

    def build_category_pairs(src_list, dst_list):
        if not src_list or not dst_list:
            return []
        src_groups = {}
        dst_groups = {}
        order_seen = {}
        for idx, event in enumerate(src_list):
            key = variant_key(event)
            src_groups.setdefault(key, []).append(event)
            order_seen.setdefault(key, idx)
        for idx, event in enumerate(dst_list):
            key = variant_key(event)
            dst_groups.setdefault(key, []).append(event)
            order_seen.setdefault(key, len(order_seen) + idx)
        all_variants = sorted(set(src_groups) | set(dst_groups), key=lambda v: variant_sort_key(v, order_seen.get(v, 10 ** 9)))
        src_primary = primary_event(src_list)
        dst_primary = primary_event(dst_list)
        if src_primary is None or dst_primary is None:
            return []

        def is_idle_variant(variant):
            return 'idle' in str(variant or '').casefold()
        src_idle_primary = primary_event([e for e in src_list if is_idle_variant(variant_key(e))])
        dst_idle_primary = primary_event([e for e in dst_list if is_idle_variant(variant_key(e))])
        src_nonidle_primary = primary_event([e for e in src_list if not is_idle_variant(variant_key(e))])
        dst_nonidle_primary = primary_event([e for e in dst_list if not is_idle_variant(variant_key(e))])
        out = []
        for variant in all_variants:
            src_bucket = src_groups.get(variant, [])
            dst_bucket = dst_groups.get(variant, [])
            idle_variant = is_idle_variant(variant)
            if idle_variant:
                if not src_idle_primary or not dst_idle_primary:
                    continue
                count = max(len(src_bucket), len(dst_bucket))
                for i in range(count):
                    source_event = src_bucket[i] if i < len(src_bucket) else src_idle_primary
                    target_event = dst_bucket[i] if i < len(dst_bucket) else dst_idle_primary
                    out.append((target_event, source_event))
                continue
            if not src_nonidle_primary or not dst_nonidle_primary:
                continue
            count = max(len(src_bucket), len(dst_bucket))
            for i in range(count):
                source_event = src_bucket[i] if i < len(src_bucket) else src_nonidle_primary
                target_event = dst_bucket[i] if i < len(dst_bucket) else dst_nonidle_primary
                out.append((target_event, source_event))
        return out
    out = []
    for category in ('show', 'show_vo'):
        src_list = category_events(src_all, category)
        dst_list = category_events(dst_all, category)
        if not src_list or not dst_list:
            continue
        out.extend(build_category_pairs(src_list, dst_list))
    return out


def _bnk_merge_herocostume_show_pairs(output_lines, costume_pairs):
    """Replace GameRes Show/Show_VO pairs with HeroCostume-resolved pairs.

    HeroCostume is the authoritative source for Show/Show_VO here because it
    stores both the full Play_/Stop_ EventID and, in some blocks, a bare alias.
    Bare aliases have already been canonicalized to Play_ by the extractor.
    Once a category has a resolved HeroCostume pair, any GameRes Show/Show_VO
    pair of that same category is removed so an unrelated `_01` variant cannot
    leak back into the generated TXT. SFX/VO/other categories are untouched.
    """
    lines = list(output_lines or [])
    costume_pairs = list(costume_pairs or [])
    if not costume_pairs:
        return lines
    authoritative_categories = set()
    for _target_event, source_event in costume_pairs:
        sig = _bnk_herocostume_event_signature(source_event)
        if sig and sig[0] in {'show', 'show_vo'}:
            authoritative_categories.add(sig[0])
    if not authoritative_categories:
        return lines
    out = []
    i = 0
    while i + 1 < len(lines):
        target_event = lines[i]
        source_event = lines[i + 1]
        sig = _bnk_herocostume_event_signature(source_event)
        if sig and sig[0] in authoritative_categories:
            i += 2
            continue
        out.extend((target_event, source_event))
        i += 2
    if i < len(lines):
        out.append(lines[i])
    out.extend((item for pair in costume_pairs for item in pair))
    return out


def _bnk_extract_show_only_fallback_from_assets(asset_items, hero_code):
    """Fallback for a GameRes code that has no usable Play_/Stop_ EventID.

    Only Show/Show_VO records from the SAME selected GameResAlternative<CODE>
    asset are accepted. Bare ``show_...`` / ``show_vo_...`` forms are normalized
    to Play_ solely for the downstream EventID parser. The numeric payload must
    match the selected code exactly; no other GameRes code is borrowed.
    """
    wanted = str(hero_code or '').strip().lstrip('0') or '0'
    if not wanted:
        return []
    raw_values = []
    for _display_name, obj in asset_items or []:
        raw = _bnk_asset_read_raw_bytes(obj)
        if not raw:
            continue
        raw_values.extend(_bnk_glist_extract_strings(raw))
        try:
            raw_text = raw.decode('ascii', errors='ignore')
        except Exception:
            raw_text = str(raw)
        raw_values.extend(re.findall(r'(?i)(?:Play|Stop)_(?:show_vo|show)_[A-Za-z0-9_+.-]+', raw_text))
        raw_values.extend(re.findall(r'(?i)(?:show_vo|show)_[0-9]{3,}[A-Za-z0-9_+.-]*', raw_text))

    found = []
    seen = set()
    patterns = (
        re.compile(r'(?i)^(Play|Stop)_(show_vo|show)_(.+)$'),
        re.compile(r'(?i)^(show_vo|show)_(.+)$'),
    )
    for value in raw_values:
        value = str(value).strip()
        action = None
        category = None
        payload = None
        m = patterns[0].fullmatch(value)
        if m:
            action = m.group(1).casefold()
            category = m.group(2).casefold()
            payload = m.group(3)
        else:
            m = patterns[1].fullmatch(value)
            if m:
                action = 'play'
                category = m.group(1).casefold()
                payload = m.group(2)
        if not category or not payload:
            continue
        if not _bnk_is_eventid_text(payload):
            continue
        code_match = re.match(r'^(\d{3,})(.*)$', payload)
        if not code_match:
            continue
        code = str(code_match.group(1)).lstrip('0') or '0'
        if code != wanted:
            continue
        tail = code_match.group(2) or ''
        normalized = f'{action}_{category}_{code}{tail}'
        key = normalized.casefold()
        if key in seen:
            continue
        seen.add(key)
        found.append(normalized)
    return found


def _bnk_build_physical_event_alias_index(code_events):
    """Index GameRes EventIDs by physical semantic identity for BNK probing."""
    index = {}
    seen = set()
    for events in (code_events or {}).values():
        for event in events or []:
            value = str(event or '').strip()
            key = _bnk_physical_semantic_key(value)
            if key is None:
                continue
            folded = value.casefold()
            marker = (key, folded)
            if marker in seen:
                continue
            seen.add(marker)
            index.setdefault(key, []).append(value)
    return index


def _bnk_physical_scan_known_events(selected_events, alias_index):
    """Return only BNK hash candidates semantically relevant to selected events."""
    out = []
    seen = set()
    for event in selected_events or []:
        value = str(event or '').strip()
        if not value:
            continue
        candidates = [value]
        key = _bnk_physical_semantic_key(value)
        if key is not None:
            candidates.extend(alias_index.get(key, []))
        for candidate in candidates:
            folded = str(candidate).casefold()
            if folded in seen:
                continue
            seen.add(folded)
            out.append(candidate)
    return out


def _bnk_find_loadresmodule_file(preferred_parent=None):
    """Find local LoadResModule used as the BNK ownership manifest."""
    roots = []
    if preferred_parent:
        roots.append(os.path.abspath(preferred_parent))
    roots.append(os.path.abspath(INPUT_FOLDER))
    seen = set()
    for root in roots:
        if root in seen or not os.path.isdir(root):
            continue
        seen.add(root)
        direct = os.path.join(root, 'LoadResModule.unity3d')
        if os.path.isfile(direct):
            return direct
        for dirpath, _dirs, files in os.walk(root):
            for name in files:
                if name.casefold() == 'loadresmodule.unity3d':
                    return os.path.join(dirpath, name)
    return None


def _bnk_build_loadres_bnk_ownership_map(loadres_path):
    """Build code -> normal BNK family/code identities directly from LoadResModule."""
    if not loadres_path or not os.path.isfile(loadres_path):
        return {}
    try:
        parsed = _akm_parse_loadresmodule(loadres_path)
    except Exception:
        return {}
    return _bnk_build_loadres_bnk_ownership_from_parsed(parsed)


def _bnk_build_loadres_bnk_ownership_from_parsed(parsed):
    """Build code -> normal BNK family/code identities from parsed LoadRes data."""
    ownership = {}
    for row in (parsed or {}).get('mulong_data', []) or []:
        try:
            head = str(int(row.get('Head')))
        except Exception:
            continue
        if head.startswith(('100000', '200000')):
            owner = head[6:]
        elif head.startswith(('1000', '2000')):
            owner = head[4:]
        else:
            continue
        owner = owner.lstrip('0') or '0'
        if not owner.isdigit():
            continue
        for item in row.get('data', []) or []:
            raw_name = str(item.get('name') or '').strip()
            if not raw_name.casefold().endswith('.bnk'):
                continue
            ident = _akm_bnk_identity(_bnk_strip_language(raw_name))
            if not ident:
                continue
            family, parsed_code, _has_version = ident
            family = str(family).casefold().strip()
            if _akm_bnk_is_zzp_family(family) or _akm_bnk_is_vo_egg_family(family):
                continue
            ownership.setdefault(owner, set()).add((family, str(parsed_code).lstrip('0') or '0'))
    return ownership


def _bnk_owned_physical_scans_for_code(scans, code, loadres_ownership=None):
    """Filter physical BNKs to banks actually owned by the selected code."""
    wanted = str(code or '').strip().lstrip('0') or '0'
    allowed = None
    if isinstance(loadres_ownership, dict):
        allowed = set(loadres_ownership.get(wanted, set()))
    owned = []
    for item in scans or []:
        path = str(item.get('path') or '')
        if not path.lower().endswith('.bnk') or _bnk_is_zzp(path):
            continue
        if allowed is not None:
            ident = _akm_bnk_identity(_bnk_strip_language(os.path.basename(path)))
            if not ident:
                continue
            family, parsed_code, _has_version = ident
            key = (str(family).casefold(), str(parsed_code).lstrip('0') or '0')
            if key not in allowed:
                continue
        else:
            file_code = _bnk_code_from_filename(path)
            if file_code is not None and (str(file_code).strip().lstrip('0') or '0') != wanted:
                continue
        owned.append(item)
    return owned


def _bnk_validate_gameres_events_against_physical(code, events, folder_path, scans=None, loadres_ownership=None):
    """Validate GameRes EventIDs against the selected code's physical BNKs.

    This is intentionally a narrow EventID-acquisition gate. It does not change
    BNK file processing, ZZP selection, language handling, reverse processing, or
    the existing GameRes/physical pairing algorithm.

    Rules:
      * A numeric GameRes EventID is accepted only when the selected code actually
        owns a normal physical BNK of that category AND that EventID has a
        corresponding physical EventID/alias in that owned BNK set.
      * If GameRes advertises a category but the selected code owns no physical BNK
        for that category, that GameRes category is rejected as a false mapping.
      * Nonnumeric/alphanumeric EventIDs are treated as BASE/DEFAULT anchors. They
        are retained only when the same category has at least one accepted numeric
        physical EventID, so letter-based anchors can still participate in the
        normal DEFAULT -> selected-code pairing.
      * The physical match may use the selected code's canonical skin-1/base code
        as an allowed alias; arbitrary foreign numeric codes are not admitted.
    """
    events = list(events or [])
    if not events:
        return ([], [], set(), scans or [], {})
    if _RELAXED_VALIDATION:
        return (list(events), [], set(), list(scans or []), {'code': str(code or ''), 'accepted': list(events), 'rejected': []})
    code_text = str(code or '').strip()
    code_norm = code_text.lstrip('0') or '0'
    owned_scans = _bnk_owned_physical_scans_for_code(scans or [], code_text, loadres_ownership=loadres_ownership)
    actual_eventids = _bnk_collect_scanned_eventids(owned_scans)

    # No owned physical BNK means there is no physical evidence capable of
    # contradicting GameRes.  In that case GameRes remains authoritative/fallback
    # exactly as the original pairing contract requires.  Physical authority is
    # activated only once an owned normal BNK family is actually present.
    if not owned_scans:
        report = {
            'code': code_text,
            'owned_categories': set(),
            'actual_eventids': [],
            'accepted': list(events),
            'rejected': [],
            'physical_available': False,
        }
        return (list(events), [], set(), list(scans or []), report)

    categories = _bnk_physical_categories_in_folder(folder_path) if folder_path else set()
    # The helper above scans the whole folder. Recompute category presence from
    # owned normal BNK files so a foreign-code BNK cannot grant ownership.
    owned_categories = set()
    for item in owned_scans:
        cat = _bnk_category_from_filename(str(item.get('path') or ''))
        if cat and not (cat == 'vo' and '_egg' in str(item.get('path') or '').casefold()):
            owned_categories.add(cat)

    base_code = _generator_base_code_for_selected_code(code_text) if code_text.isdigit() else None
    allowed_codes = {code_norm}
    if base_code:
        allowed_codes.add(str(base_code).lstrip('0') or '0')
    prepared = _bnk_build_physical_variant_index(actual_eventids) if actual_eventids else None
    accepted = []
    rejected = []
    accepted_numeric_categories = set()
    for event in events:
        value = str(event or '').strip()
        info = _bnk_event_identifier_info(value)
        if not info:
            continue
        category = _bnk_event_category(value)
        if info.get('code') is None:
            # Decide later, after numeric physical evidence is known.
            continue
        if category not in owned_categories:
            rejected.append((value, 'physical BNK category absent'))
            continue
        physical = _bnk_choose_physical_variant(
            value, code_text, actual_eventids, allowed_codes=allowed_codes, _prepared_index=prepared
        ) if actual_eventids else None
        if physical is None:
            rejected.append((value, 'GameRes EventID not found in owned physical BNK'))
            continue
        accepted.append(value)
        accepted_numeric_categories.add(category)

    # Retain nonnumeric anchors only when there is concrete physical evidence for
    # the same category. This is the intended BASE/DEFAULT treatment for IDs made
    # of letters/alphanumeric identifiers rather than a hero/skin code.
    for event in events:
        value = str(event or '').strip()
        info = _bnk_event_identifier_info(value)
        if not info or info.get('code') is not None:
            continue
        category = _bnk_event_category(value)
        if category in accepted_numeric_categories:
            accepted.append(value)
        else:
            rejected.append((value, 'nonnumeric BASE/DEFAULT has no physical category evidence'))

    # Preserve original EventID occurrence order exactly, including repeated
    # occurrences that may belong to different DEFAULT anchors.
    accepted_keys = {x.casefold() for x in accepted}
    accepted_ordered = []
    for event in events:
        value = str(event or '').strip()
        if value.casefold() in accepted_keys:
            accepted_ordered.append(value)
    report = {
        'code': code_text,
        'owned_categories': set(owned_categories),
        'actual_eventids': list(actual_eventids),
        'accepted': list(accepted_ordered),
        'rejected': list(rejected),
    }
    return (accepted_ordered, rejected, owned_categories, owned_scans, report)


def _bnk_restore_scoped_anchor_context(scoped_events, selected_code, accepted_events):
    """Restore BASE/DEFAULT anchor occurrences around physically accepted EventIDs.

    Physical BNK validation must judge only the selected-code candidates; a BASE/DEFAULT
    anchor is not supposed to prove ownership and therefore must not be rejected merely
    because its numeric code differs from the selected code.  The pairing stage still needs
    those anchors, so preserve each accepted EventID plus the immediately preceding same-
    category occurrence that _bnk_scope_events_to_code originally retained.

    Exact occurrence order and duplicates are preserved.
    """
    scoped = list(scoped_events or [])
    accepted_keys = {str(e or '').casefold() for e in accepted_events or [] if str(e or '').strip()}
    if not scoped or not accepted_keys:
        return []
    out_indices = set()
    for idx, event in enumerate(scoped):
        value = str(event or '').strip()
        if value.casefold() not in accepted_keys:
            continue
        out_indices.add(idx)
        if idx <= 0:
            continue
        prev = scoped[idx - 1]
        prev_info = _bnk_event_identifier_info(prev)
        curr_info = _bnk_event_identifier_info(value)
        if not prev_info or not curr_info:
            continue
        if prev_info.get('category') != curr_info.get('category'):
            continue
        # Do not require the anchor itself to be physically owned; it is only a
        # DEFAULT/BASE locator for the already-confirmed selected EventID.
        out_indices.add(idx - 1)
    return [event for idx, event in enumerate(scoped) if idx in out_indices]


def _bnk_filter_pair_list_by_physical_source_events(pairs, accepted_events):
    """Keep only DEFAULT->SOURCE pairs whose SOURCE EventID was physically verified."""
    accepted = {str(e).casefold() for e in accepted_events or []}
    out = []
    for anchor, event in pairs or []:
        if str(event or '').casefold() in accepted:
            out.append((anchor, event))
    return out


def _bnk_merge_missing_source_categories_gameres_reverse(
    source_pairs, target_pairs_physical, target_pairs_gameres, source_physical_categories=None
):
    """Add TARGET-only reverse pairs using CLEANED GameRes structure.

    Normal TARGET pairing is physical-BNK authoritative when a physical target bank
    exists.  Reverse TARGET->BASE/DEFAULT pairs are different: when SOURCE lacks a
    category, the reverse must preserve the cleaned GameRes TARGET structure even if
    one of those TARGET EventIDs is absent from its physical BNK.

    target_pairs_physical is kept as a fallback for categories that have no original
    GameRes representation.  When GameRes does contain the missing category, only
    its cleaned GameRes occurrences are used for the reverse.
    """
    source_pairs = list(source_pairs or [])
    target_pairs_physical = list(target_pairs_physical or [])
    target_pairs_gameres = list(target_pairs_gameres or [])
    source_physical_categories = set(source_physical_categories or [])

    source_pair_categories = {_bnk_event_category(event) for _anchor, event in source_pairs}
    physical_by_cat = {}
    gameres_by_cat = {}
    for anchor, event in target_pairs_physical:
        cat = _bnk_event_category(event)
        if cat in {'sfx', 'vo'}:
            physical_by_cat.setdefault(cat, []).append((anchor, event))
    for anchor, event in target_pairs_gameres:
        cat = _bnk_event_category(event)
        if cat in {'sfx', 'vo'}:
            gameres_by_cat.setdefault(cat, []).append((anchor, event))

    out = list(source_pairs)
    added = []
    existing = {(str(a).casefold(), str(e).casefold()) for a, e in out}
    for category in ('sfx', 'vo'):
        if category in source_physical_categories or category in source_pair_categories:
            continue
        candidates = gameres_by_cat.get(category) or physical_by_cat.get(category) or []
        for target_default, target_event in candidates:
            pair = (target_event, target_default)
            key = (str(pair[0]).casefold(), str(pair[1]).casefold())
            if key in existing:
                continue
            out.append(pair)
            added.append(pair)
            existing.add(key)
    return (out, added)


_PHYS_EVENT_IDS = set()


def _generator_clean_eventid_noise(events, relevant_codes=None):
    """Final spelling of every EventID.

    1. Names the length byte could not settle are resolved with the real banks:
       the candidate whose hash exists in the banks wins.
    2. When (almost) every name was read exactly, nothing is trimmed any more;
       only the harmless double-underscore normalisation of the old cleanup runs.
    3. Otherwise the old cleanup runs, but a trim is undone whenever the banks
       prove the original spelling is the real one.
    """
    phys = _PHYS_EVENT_IDS
    resolved = []
    for value in (events or []):
        value = str(value or '').strip()
        if not value:
            continue
        options = _AMBIGUOUS_NAMES.get(value)
        if options and phys:
            for cand in options:
                if (get_hash(cand) & 0xFFFFFFFF) in phys:
                    value = cand
                    break
        resolved.append(value)
    total = _EXTRACT_STATS['exact'] + _EXTRACT_STATS['ambiguous']
    exact_mode = total > 0 and _EXTRACT_STATS['exact'] >= 0.9 * total
    cleaned = _generator_clean_eventid_noise_legacy(resolved, relevant_codes)
    if len(cleaned) != len(resolved):
        return resolved
    out = []
    for before, after in zip(resolved, cleaned):
        if before != after:
            if exact_mode and after == before[:-1]:
                out.append(before)           # a real letter, never trim it
                continue
            if phys and (get_hash(before) & 0xFFFFFFFF) in phys and (get_hash(after) & 0xFFFFFFFF) not in phys:
                out.append(before)
                continue
        out.append(after)
    return out


_ENGINE_STATS = {}


_SCAN_CACHE = {}


def _folder_hits(folder, hashes):
    """Which of `hashes` physically occur in the .bnk files of `folder`.

    Uses the original engine's own method: every 4-byte little-endian word at
    every byte offset.  Results are cached per folder, so each bank is read at
    most once per batch of new hashes.
    """
    hashes = {int(h) & 0xFFFFFFFF for h in hashes}
    if not folder or not os.path.isdir(folder) or not hashes:
        return set()
    entry = _SCAN_CACHE.setdefault(folder, {'done': set(), 'hit': set()})
    need = hashes - entry['done']
    if need:
        wanted = dict.fromkeys(need)
        for dirpath, _dirs, files in os.walk(folder):
            for name in files:
                if not name.lower().endswith('.bnk'):
                    continue
                try:
                    with open(os.path.join(dirpath, name), 'rb') as fh:
                        raw = fh.read()
                except OSError:
                    continue
                entry['hit'].update(_bnk_find_known_hashes_fast(raw, wanted))
        entry['done'] |= need
    return entry['hit'] & hashes


def _recover_uncovered_pairs(output_lines, source_code, target_code, raw_events_by_code, source_folder):
    """Add pairs for source audio that the generated TXT would leave silent.

    Any EventID whose hash really exists in the SOURCE banks but is not the
    source side of a pair keeps its source-skin name after patching, so the
    target would never trigger it.  Those events are paired with the same
    action under the target code.  Existing pairs are never changed.
    """
    mask = 0xFFFFFFFF
    owners = [str(source_code)]
    base = _generator_base_code_for_selected_code(source_code)
    if base and str(base) != str(source_code):
        owners.append(str(base))
    cands = []
    for owner in owners:
        for event in raw_events_by_code.get(owner, []):
            for cand in dict.fromkeys([event, event[:-1]]):
                if cand:
                    cands.append((owner, cand))
    hits = _folder_hits(source_folder, {get_hash(c) & mask for _o, c in cands})
    if not hits:
        return output_lines
    pairs = [(output_lines[i], output_lines[i + 1]) for i in range(0, len(output_lines) - 1, 2)]
    covered = {get_hash(s) & mask for _t, s in pairs}
    used_targets = {t.casefold() for t, _s in pairs}
    added = 0
    for owner, cand in cands:
        h = get_hash(cand) & mask
        if h not in hits or h in covered:
            continue
        target = _bnk_derive_target_event_from_source(cand, owner, str(target_code))
        if not target or target.casefold() in used_targets:
            continue
        pairs.append((target, cand))
        covered.add(h)
        used_targets.add(target.casefold())
        added += 1
    if added:
        _ENGINE_STATS[str(target_code)] = _ENGINE_STATS.get(str(target_code), 0) + added
        _elog(f'[RECOVER] target {target_code}: {added} extra pair(s)')
    return [x for pair in pairs for x in pair]



# ══════════════════════════════════════════════════════════════════════════════
#  ENTRANCE SOUNDS  (Play_show_* / Play_show_vo_*)
# ══════════════════════════════════════════════════════════════════════════════
_ENTRANCE_RX = re.compile(rb"(?i)play_show_(vo_)?(\d{3,})(?!\d)")
_EVIDENCE_GROUPS = (("Document.unity3d", "LoadResModule.unity3d"),
                    ("HeroCostume_native.unity3d", "GameResAlternative.unity3d"))


def _scan_bundle(raw):
    hits = set()

    def feed(buf):
        for m in _ENTRANCE_RX.finditer(buf):
            cat = "show_vo" if m.group(1) else "show"
            hits.add((cat, m.group(2).decode("ascii").lstrip("0") or "0"))

    feed(raw)
    if HAS_UNITYPY:
        try:
            env = UnityPy.load(raw)
            for obj in env.objects:
                try:
                    feed(obj.get_raw_data())
                except Exception:
                    continue
        except Exception:
            pass
    return hits


def entrance_evidence(codes):
    """{(category, code): [bundle, ...]} for every entrance EventID the bundles mention."""
    wanted = {(cat, str(c).lstrip("0") or "0") for c in codes for cat in ("show", "show_vo")}
    evidence = {}
    for group in _EVIDENCE_GROUPS:
        if wanted and all(key in evidence for key in wanted):
            break
        for name in group:
            path = bundle_path(name)
            if not os.path.isfile(path):
                continue
            try:
                with open(path, "rb") as fh:
                    hits = _scan_bundle(fh.read())
            except OSError:
                continue
            for key in hits & wanted:
                evidence.setdefault(key, []).append(name.replace(".unity3d", ""))
    return evidence


def physical_hits(code, names):
    result = {}
    folder = os.path.join(CACHE_DIR, str(code))
    hashes = {n: struct.pack("<I", get_hash(n) & 0xFFFFFFFF) for n in names}
    for dirpath, _dirs, files in os.walk(folder):
        for fn in files:
            low = fn.lower()
            if not low.endswith(".bnk") or not re.match(r"(zzp_)?show(_vo)?_", low):
                continue
            try:
                with open(os.path.join(dirpath, fn), "rb") as fh:
                    data = fh.read()
            except OSError:
                continue
            for name, blob in hashes.items():
                if blob in data:
                    result.setdefault(name, []).append(fn)
    return result


def entrance_pairs(source, target, add_low):
    """TXT order is TARGET line, then SOURCE line."""
    pairs = [
        (f"Play_show_{target}", f"Play_show_{source}"),
        (f"Play_show_vo_{target}", f"Play_show_vo_{source}"),
    ]
    if add_low:
        pairs += [(t + "_low", s + "_low") for t, s in pairs]
    return pairs


def inject_entrance(target, new_pairs):
    path = os.path.join(CACHE_DIR, f"{target}.txt")
    lines = []
    if os.path.isfile(path):
        with open(path, "r", encoding="utf-8", errors="ignore") as fh:
            lines = [ln.strip() for ln in fh if ln.strip()]
    pairs = [(lines[i], lines[i + 1]) for i in range(0, len(lines) - 1, 2)]
    by_source = {s.casefold(): t for t, s in pairs}
    added = 0
    for t, s in new_pairs:
        existing = by_source.get(s.casefold())
        if existing is None:
            pairs.append((t, s))
            by_source[s.casefold()] = t
            added += 1
    if added:
        with open(path, "w", encoding="utf-8", newline="\n") as fh:
            fh.write("\n".join(x for pair in pairs for x in pair) + "\n")
    return added


# ══════════════════════════════════════════════════════════════════════════════
#  RUN LOG
# ══════════════════════════════════════════════════════════════════════════════
class RunLog:
    def __init__(self):
        self.fh = None
        self.patched = 0
        self.hits = 0
        self.last = ""
        self.warns = []

    def open(self):
        try:
            os.makedirs(APP_DIR, exist_ok=True)
            self.fh = open(LOG_PATH, "w", encoding="utf-8")
        except OSError:
            self.fh = None

    def write(self, text):
        if text.startswith(("[!]", "[BNK SELECT]")) and ("skipped" in text or "no bank" in text):
            self.warns.append(text)
        if self.fh:
            self.fh.write(text.rstrip("\n") + "\n")
            self.fh.flush()

    def close(self):
        if self.fh:
            self.fh.close()
            self.fh = None


RUNLOG = RunLog()
_OK_RX = re.compile(r"\[OK\]\s+(\w+)/(\w+):\s+\S+\[(.*?)\]\s+->\s+\S+/(\S+)\s+\|\s+hash replacements=(\d+)")


def engine_sink(message):
    RUNLOG.write(message)
    m = _OK_RX.search(message)
    if m:
        RUNLOG.patched += 1
        RUNLOG.hits += int(m.group(5))
        name = m.group(4)
        LIVE.update(f"Patching   {TXT}{name}{R}   {DIM}{RUNLOG.patched} done{R}")
    elif "[BNK OPEN]" in message or "[BNK READ]" in message:
        LIVE.update(f"Scanning banks   {DIM}{message.split('] ', 1)[-1][:28]}{R}")


# ══════════════════════════════════════════════════════════════════════════════
#  1 · DOWNLOAD BNKs
# ══════════════════════════════════════════════════════════════════════════════
def common_chips(cfg):
    return [("Version", f"{WARN}{cfg.get('version') or '-'}{R}"),
            ("Output", f"{TXT}{short(OUTPUT_DIR, term_w() - 16)}{R}")]


def bundle_stage(cfg):
    """Fetch the game data into the private cache. Returns the bank-name index."""
    version = cfg["version"]
    prepare_cache(version)
    paths, total = step("Fetching game data", lambda: fetch_bundles(version))
    missing_required = [n for n, req in BUNDLES.items() if req and not paths.get(n)]
    got = [n for n in BUNDLES if paths.get(n)]
    if missing_required:
        err("Game data unavailable", "check the version and your connection")
        return None
    ok("Game data", f"{len(got)}/{len(BUNDLES)} bundles · {human(total) if total else 'cached'}")
    for n in BUNDLES:
        if not paths.get(n):
            info(f"{n.replace('.unity3d', '')} not available (optional)")
    index = step("Indexing bank names", lambda: index_bnk_names([paths.get(n) for n in BUNDLES]))
    ok("Bank index", f"{len(index):,} names" + ("" if HAS_UNITYPY else " · install UnityPy for the full index"))
    return index


# ══════════════════════════════════════════════════════════════════════════════
#  BNK STUDIO
# ══════════════════════════════════════════════════════════════════════════════
def collect_outputs(target, since):
    folder = os.path.join(OUTPUT_DIR, str(target))
    files, total, bad = 0, 0, 0
    for dirpath, _dirs, names in os.walk(folder):
        for fn in names:
            if not fn.lower().endswith(".bnk"):
                continue
            path = os.path.join(dirpath, fn)
            try:
                if os.path.getmtime(path) < since:
                    continue
                size = os.path.getsize(path)
                with open(path, "rb") as fh:
                    magic = fh.read(4)
            except OSError:
                continue
            files += 1
            total += size
            if magic != b"BKHD":
                bad += 1
    return files, total, bad


CATEGORY_ORDER = ("sfx", "vo", "show", "show_vo")


def categories_of(target, since):
    """Which bank categories were written for a target."""
    found = set()
    for _d, _s, names in os.walk(os.path.join(OUTPUT_DIR, str(target))):
        for fn in names:
            low = fn.lower()
            if not low.endswith(".bnk"):
                continue
            low = re.sub(r"^zzp_", "", low)
            for cat in ("show_vo", "show", "vo", "sfx"):
                if low.startswith(cat + "_"):
                    found.add(cat)
                    break
    return found


def verify_pairs(target, source_code):
    """How many source names of the EventID list really exist in the source banks."""
    path = os.path.join(CACHE_DIR, f"{target}.txt")
    try:
        with open(path, "r", encoding="utf-8", errors="ignore") as fh:
            lines = [ln.strip() for ln in fh if ln.strip()]
    except OSError:
        return 0, 0, []
    names = [lines[i + 1] for i in range(0, len(lines) - 1, 2) if not lines[i + 1].lower().endswith("_low")]
    names = list(dict.fromkeys(names))
    hits = _folder_hits(os.path.join(CACHE_DIR, source_code), [get_hash(n) for n in names])
    bad = [n for n in names if (get_hash(n) & 0xFFFFFFFF) not in hits]
    return len(names) - len(bad), len(names), bad


def run_studio(cfg):
    header("BNK STUDIO", "download  ·  analyze  ·  patch  ·  export", common_chips(cfg))
    if not cfg.get("version"):
        err("No game version set.", "open Settings first")
        pause()
        return
    if not HAS_UNITYPY:
        err("UnityPy is required.", "pip install UnityPy")
        pause()
        return

    section("What do you want to swap?")
    while True:
        raw = ask("Hero number  (1-999)", cfg.get("last_hero") or None)
        if raw.isdigit() and 1 <= int(raw) <= 999:
            hero = int(raw)
            break
        err("Hero must be a number from 1 to 999.")
    while True:
        try:
            src_skin = parse_skins(ask("Source skin  (1-99)", cfg.get("last_source") or None), single=True)[0]
            break
        except ValueError as exc:
            err(str(exc))
    tgt_skins = []
    while not tgt_skins:
        try:
            tgt_skins = [s for s in parse_skins(ask("Target skin(s)  (e.g. 7, 8 9)", cfg.get("last_targets") or None)) if s != src_skin]
        except ValueError as exc:
            err(str(exc))
            continue
        if not tgt_skins:
            err("Targets must differ from the source skin.")
    cfg["last_hero"], cfg["last_source"], cfg["last_targets"] = str(hero), str(src_skin), " ".join(map(str, tgt_skins))
    save_config(cfg)

    source = make_code(hero, src_skin)
    targets = [make_code(hero, s) for s in tgt_skins]
    print()
    card([f"{DIM}hero{R}     {TXT}{hero}{R}",
          f"{DIM}source{R}   {WARN}{source}{R}  {DIM}(skin {src_skin}){R}",
          f"{DIM}targets{R}  {WARN}{'  '.join(targets)}{R}  {DIM}(skin {', '.join(map(str, tgt_skins))}){R}"])

    global _ENGINE_SINK, _RELAXED_VALIDATION
    started = time.time()
    RUNLOG.open()
    RUNLOG.patched = RUNLOG.hits = 0
    _ENGINE_SINK = engine_sink
    global _ALIAS_ENABLED, _SEMANTIC_ENABLED, _BASE_ENABLED, _CROSS_ENABLED, _COMPLETE_ENABLED
    _ALIAS_ENABLED = bool(cfg.get("aliases", True))
    _SEMANTIC_ENABLED = bool(cfg.get("semantic", True))
    _BASE_ENABLED = bool(cfg.get("base", True))
    _CROSS_ENABLED = bool(cfg.get("cross", True))
    _COMPLETE_ENABLED = bool(cfg.get("complete", True))
    _ENGINE_STATS.clear()
    _EXTRACT_STATS.update(exact=0, ambiguous=0)
    _AMBIGUOUS_NAMES.clear()
    global _TEMPLATES
    _TEMPLATES = None
    _FILL_STATS.clear()
    _RECORD_STATS.clear()
    _SCAN_CACHE.clear()
    summary, run_error = [], None
    try:
        summary = _studio_pipeline(cfg, hero, src_skin, tgt_skins, source, targets, started)
    except KeyboardInterrupt:
        LIVE.stop()
        print()
        warn("Cancelled.")
    except Exception as exc:
        LIVE.stop()
        run_error = exc
        RUNLOG.write(traceback.format_exc())
    finally:
        LIVE.stop()
        _ENGINE_SINK = None
        _RELAXED_VALIDATION = False
        RUNLOG.close()
        clean_work([source] + targets, cfg.get("keep_banks", False))

    if run_error is not None:
        print()
        card([f"{BAD}Something went wrong{R}", f"{TXT}{str(run_error)[:term_w() - 6]}{R}",
              f"{DIM}details: Settings › View last log{R}"], BAD)
    elif summary:
        _print_summary(summary, started)
    pause()


_TEMPLATES = None
_ASSET_EVENTS = {}
_RECORDS = {}
_ALIASES = {}
_FILL_STATS = {}
_RECORD_STATS = {}
_SEP_RX = re.compile(rb"\x08.\x01\x00", re.S)
_PRINTABLE = frozenset(range(33, 127))


def parse_gameres_records(raw, code=None):
    """Read the (DEFAULT name -> SKIN name) table of a GameResAlternative asset.

    Layout of every record:  [len][default name] [code as int32] [len][skin name]
    The four middle bytes are the skin's own code as a little-endian 32-bit number
    (104712 -> 08 99 01 00, 1478 -> C6 05 00 00, 101614 -> EE 8C 01 00 ...).  They are
    a separator, never part of a name, and the length bytes make every name exact.
    The old reader only knew separators that start with 0x08, so almost every table
    was read as empty.  With `code` the exact separator of that asset is used.
    """
    data = bytes(raw or b"")
    if code is not None and str(code).isdigit():
        recs = _parse_records_with(data, re.compile(re.escape(struct.pack("<I", int(code))), re.S))
        if recs:
            return recs
    return _parse_records_with(data, _SEP_RX)


def _parse_records_with(data, sep_rx):
    out, expected = [], None
    for m in sep_rx.finditer(data):
        p = m.start()
        first = None
        if expected is not None and expected < p:          # follow the chain of records
            ln = data[expected]
            chunk = data[expected + 1:p]
            if ln >= 1 and expected + 1 + ln == p and all(c in _PRINTABLE for c in chunk):
                first = chunk
        if first is None:                                  # (re)synchronise on the separator
            for k in range(1, min(p, 255)):
                if data[p - k - 1] == k and all(c in _PRINTABLE for c in data[p - k:p]):
                    first = data[p - k:p]
                    break
        ln2 = data[p + 4] if p + 4 < len(data) else 0
        second = data[p + 5:p + 5 + ln2]
        if first is None or ln2 < 1 or len(second) != ln2 or not all(c in _PRINTABLE for c in second):
            expected = None
            continue
        a, b = first.decode("ascii"), second.decode("ascii")
        expected = p + 5 + ln2
        if re.match(r"(?i)(play|stop)_", a) and re.match(r"(?i)(play|stop)_", b):
            out.append((a, b))
    return out


def _action_template(name):
    """'Play_vo_1471_atklong' -> 'Play_vo_{C}_atklong' (None when there is no hero code)."""
    m = _CODE_RX.search(str(name or ""))
    return name.replace(m.group(0), "{C}", 1) if m else None


def resolve_crossed_pairs(exact, source, target):
    """Fix table pairs whose two names are DIFFERENT, KNOWN actions.

    The skin table can say  atklong <- skill02.  Both names are standard actions
    that every hero has (basic attack vs. 2nd skill), so the sound called skill02
    is the 2nd skill's, and the source's own atklong sound belongs to atklong.
    When the source really contains that atklong sound the pairs become
        atklong <- atklong      (the sound the target's basic attack should use)
        skill02 <- skill02      (the sound the target's 2nd skill should use)
    A pair is only treated this way when
      * both names match an action pattern seen on other heroes (so a truly
        different, unique name is a deliberate mismatch and the table keeps it),
      * the source physically has the sound of the target name's action, and
      * neither name is already claimed by another table pair.
    Otherwise the table pair stays exactly as it is (fallback names still apply).
    Returns (pairs, number_of_pairs_fixed).
    """
    templates = set(_TEMPLATES or [])
    if not templates:
        return exact, 0
    mask = 0xFFFFFFFF
    base = _generator_base_code_for_selected_code(source)
    owners = [source] + ([base] if base and base != source else [])
    folder = os.path.join(CACHE_DIR, source)
    used_t = {tg.casefold() for tg, _s in exact}
    used_s = {s.casefold() for _t, s in exact}
    out, fixed = [], 0
    for tg, s in exact:
        tt, ts = _action_template(tg), _action_template(s)
        if not tt or not ts or tt == ts or tt not in templates or ts not in templates:
            out.append((tg, s))
            continue
        cand = None
        for o in owners:
            name = tt.replace("{C}", o)
            if name.casefold() not in used_s and _folder_hits(folder, [get_hash(name)]):
                cand = name
                break
        natural = ts.replace("{C}", target)
        if not cand or natural.casefold() in used_t:
            out.append((tg, s))
            continue
        out.append((tg, cand))          # atklong  <- the source's own atklong
        out.append((natural, s))        # skill02  <- the sound called skill02
        used_s.add(cand.casefold())
        used_t.add(natural.casefold())
        fixed += 1
        RUNLOG.write(f"[SEMANTIC] {target}: table said {tg} <- {s}; now {tg} <- {cand} and {natural} <- {s}")
    return out, fixed


def apply_records(source, target):
    """Build the authoritative pairs straight from the game's own tables.

    default name D  --(source table)-->  S   (what the source skin plays)
    default name D  --(target table)-->  T   (what the target triggers; D itself
                                              when the target has no entry)
    Every D gives one pair (T <- S).  These go FIRST in the TXT, so nothing
    guessed later can steal their EventIDs.  Returns the number of record pairs.
    """
    src_rec = _RECORDS.get(str(source), [])
    tgt_rec = _RECORDS.get(str(target), [])
    if not src_rec and not tgt_rec:
        return 0
    ds, dt = dict(src_rec), dict(tgt_rec)
    order = [d for d, _s in src_rec] + [d for d, _s in tgt_rec if d not in ds]
    exact, seen = [], set()
    for d in order:
        if d in seen:
            continue
        seen.add(d)
        s, tg = ds.get(d, d), dt.get(d, d)
        if s.casefold() != tg.casefold():
            exact.append((tg, s))
    if _SEMANTIC_ENABLED:
        exact, _fixed = resolve_crossed_pairs(exact, str(source), str(target))
    path = os.path.join(CACHE_DIR, f"{target}.txt")
    extra = []
    if os.path.isfile(path):
        with open(path, "r", encoding="utf-8", errors="ignore") as fh:
            lines = [ln.strip() for ln in fh if ln.strip()]
        extra = [(lines[i], lines[i + 1]) for i in range(0, len(lines) - 1, 2)]
    used_s = {s.casefold() for _t, s in exact}
    used_t = {tg.casefold() for tg, _s in exact}
    kept = []
    for tg, s in extra:                      # guessed pairs only fill what the tables leave open
        if s.casefold() in used_s or tg.casefold() in used_t:
            continue
        kept.append((tg, s))
        used_s.add(s.casefold())
        used_t.add(tg.casefold())
    with open(path, "w", encoding="utf-8", newline="\n") as fh:
        fh.write("\n".join(x for pair in exact + kept for x in pair) + "\n")
    # Mismatch fallback: a source event renamed to a DIFFERENT default name
    # (e.g. skill02 -> atklong) must also answer to its natural target name.
    taken = {tg.casefold() for tg, _s in exact + kept}
    aliases, blocked = [], 0
    for tg, s in exact:
        natural = _bnk_derive_target_event_from_source(s, str(source), str(target))
        if not natural or natural.casefold() == tg.casefold():
            continue
        if natural.casefold() in taken:
            blocked += 1
            RUNLOG.write(f"[ALIAS] {target}: {natural} already used by another pair - kept")
            continue
        taken.add(natural.casefold())
        aliases.append((natural, tg))
    _ALIASES[str(target)] = aliases
    _RECORD_STATS[str(target)] = (len(exact), len(extra) - len(kept))
    RUNLOG.write(f"[RECORDS] {target}: {len(exact)} exact pair(s), {len(extra) - len(kept)} guessed pair(s) dropped as conflicting")
    return len(exact)
_CODE_RX = re.compile(r"\d{4,6}")


def harvest_templates():
    """Hero-independent EventID patterns, e.g. 'Play_{C}_skill01_cast'.

    Taken from the names of EVERY hero in GameResAlternative, so a skin that has
    no list of its own (default skins, skins without exclusive audio) can still
    be mapped through the patterns every other hero uses.
    """
    global _TEMPLATES
    if _TEMPLATES is not None:
        return _TEMPLATES
    found = set()
    _ASSET_EVENTS.clear()
    _RECORDS.clear()
    rel = _generator_pick_gameres_auto()
    if rel:
        try:
            assets = _bnk_gameres_byte_assets(os.path.join(INPUT_FOLDER, rel))
            for code in assets:
                recs = []
                for _name, obj in assets[code]:
                    recs.extend(parse_gameres_records(_bnk_asset_read_raw_bytes(obj), code))
                _RECORDS[str(code)] = recs
                evs = _bnk_extract_play_events_from_assets(assets[code])
                _ASSET_EVENTS[str(code)] = list(evs)
                for ev in evs:
                    m = _CODE_RX.search(ev)
                    if m:
                        found.add(ev.replace(m.group(0), "{C}"))
        except Exception as exc:
            RUNLOG.write(f"[TEMPLATES] failed: {exc}")
    _TEMPLATES = sorted(found)
    RUNLOG.write(f"[TEMPLATES] {len(_TEMPLATES)} patterns")
    return _TEMPLATES


def template_fill(hero, source, target):
    """Complete a target's EventID list from what the SOURCE banks really contain.

    GameResAlternative only lists skins with exclusive audio.  For every other
    target the list was missing or held nothing but entrance sounds, so no
    sfx / vo bank was ever patched.  Here every pattern is tried against the
    source banks (under the source code, its base code and sibling skins); each
    one that exists physically is paired with the same action under the target
    code.  Existing pairs are never touched.  Returns the number of pairs added.
    """
    mask = 0xFFFFFFFF
    templates = harvest_templates()
    if not templates:
        return 0
    src_folder = os.path.join(CACHE_DIR, source)
    templates = list(templates)
    known = set(templates)
    for dirpath, _dirs, files in os.walk(src_folder):          # names written in plain text inside the banks
        for fn in files:
            if not fn.lower().endswith(".bnk"):
                continue
            try:
                with open(os.path.join(dirpath, fn), "rb") as fh:
                    literal = _bnk_extract_plain_eventids_from_bnk(fh.read())
            except OSError:
                continue
            for ev in literal:
                m = _CODE_RX.search(ev)
                if m:
                    tpl = ev.replace(m.group(0), "{C}")
                    if tpl not in known:
                        known.add(tpl)
                        templates.append(tpl)
    path = os.path.join(CACHE_DIR, f"{target}.txt")
    lines = []
    if os.path.isfile(path):
        with open(path, "r", encoding="utf-8", errors="ignore") as fh:
            lines = [ln.strip() for ln in fh if ln.strip()]
    pairs = [(lines[i], lines[i + 1]) for i in range(0, len(lines) - 1, 2)]
    covered = {get_hash(s) & mask for _t, s in pairs}
    used = {tg.casefold() for tg, _s in pairs}
    owners = [source]
    base = _generator_base_code_for_selected_code(source)
    for code in [base] + [make_code(hero, k) for k in range(1, 31)]:
        if code and code not in owners:
            owners.append(code)
    src_ids = _folder_hits(src_folder, [get_hash(tpl.replace("{C}", o)) for tpl in templates for o in owners]
                           + [get_hash(tpl.replace("{C}", o) + "_low") for tpl in templates for o in owners])
    added = 0
    for tpl in templates:
        for owner in owners:
            name = tpl.replace("{C}", owner)
            h = get_hash(name) & mask
            if h not in src_ids or h in covered:
                continue
            tname = tpl.replace("{C}", target)
            if tname.casefold() in used or tname.casefold() == name.casefold():
                continue
            for suffix in ("", "_low"):
                s2, t2 = name + suffix, tname + suffix
                if suffix and (get_hash(s2) & mask) not in src_ids:
                    continue
                if (get_hash(s2) & mask) in covered and suffix:
                    continue
                pairs.append((t2, s2))
                covered.add(get_hash(s2) & mask)
                used.add(t2.casefold())
                added += 1
            break
    if added:
        with open(path, "w", encoding="utf-8", newline="\n") as fh:
            fh.write("\n".join(x for pair in pairs for x in pair) + "\n")
    _FILL_STATS[target] = _FILL_STATS.get(target, 0) + added
    RUNLOG.write(f"[FILL] {target}: patterns={len(templates)} physical_hits={len(src_ids)} added={added}")
    return added


def _generate_for(source, targets, relaxed=False, hero=None):
    global _RELAXED_VALIDATION
    _RELAXED_VALIDATION = relaxed
    try:
        out = _generator_auto_generate_eventid_txts({"source": source, "targets": list(targets)}, "VIP") or []
    finally:
        _RELAXED_VALIDATION = False
    if hero is not None:
        harvest_templates()
        for target in targets:
            apply_records(source, target)
            template_fill(hero, source, target)
            if f"{target}.txt" not in out and os.path.isfile(os.path.join(CACHE_DIR, f"{target}.txt")):
                out = list(out) + [f"{target}.txt"]
    return out


_EVT_CODE_RX = re.compile(r"(?i)^((?:play|stop)_(?:(?:show_vo|show|vo|sfx)_)?)(\d{3,})(.*)$")


def target_bank_ownership(target):
    """Which bank categories the target skin really owns, from the files in its folder.

    own      - categories with a bank carrying the target's own code (sfx_1533 ...)
    borrowed - categories that only exist under another code (the base skin's banks
               that were downloaded because the skin has none of its own)
    """
    code = str(target).lstrip("0")
    own, borrowed = set(), {}
    for dirpath, _dirs, files in os.walk(os.path.join(CACHE_DIR, str(target))):
        for fn in files:
            low = fn.lower()
            if not low.endswith(".bnk"):
                continue
            cat = _bnk_category_from_filename(fn)
            if cat is None or (cat == "vo" and "_egg" in low):
                continue
            fcode = _bnk_code_from_filename(fn)
            if fcode == code:
                own.add(cat)
            elif fcode:
                borrowed.setdefault(cat, set()).add(fcode)
    return own, borrowed


def base_fallback_codes(target):
    """{category: base code} for every category the target skin has NO bank of.

    A skin without its own sfx / vo / show / show_vo bank plays the BASE skin's bank
    in game, so the events must carry the base code (Play_sfx_1531_..) and the output
    bank must be named after it (sfx_1531), not after the target.
    Nothing is guessed: when the folder holds no bank at all, the result is empty.
    """
    base = _generator_base_code_for_selected_code(str(target))
    if not base or base == str(target).lstrip("0"):
        return {}
    own, borrowed = target_bank_ownership(target)
    if not own and not borrowed:
        return {}
    return {cat: base for cat in ("sfx", "vo", "show", "show_vo") if cat not in own}


def _swap_event_code(name, target_code, fallback):
    m = _EVT_CODE_RX.match(str(name or ""))
    if not m or (m.group(2).lstrip("0") or "0") != target_code:
        return name
    code = fallback.get(_bnk_event_category(name))
    return f"{m.group(1)}{code}{m.group(3)}" if code else name


def apply_base_fallback(target, fallback):
    """Rename the TARGET side of the EventID list (and fallback names) to the base code."""
    code = str(target).lstrip("0")
    path = os.path.join(CACHE_DIR, f"{target}.txt")
    changed = 0
    try:
        with open(path, "r", encoding="utf-8", errors="ignore") as fh:
            lines = [ln.strip() for ln in fh if ln.strip()]
    except OSError:
        lines = []
    pairs = [(lines[i], lines[i + 1]) for i in range(0, len(lines) - 1, 2)]
    out, used = [], set()
    for tg, src in pairs:
        new = _swap_event_code(tg, code, fallback)
        if new.casefold() in used:
            RUNLOG.write(f"[BASE] {target}: {new} already used - kept the first pair")
            continue
        used.add(new.casefold())
        changed += new != tg
        out.append((new, src))
    if changed or len(out) != len(pairs):
        with open(path, "w", encoding="utf-8", newline="\n") as fh:
            fh.write("\n".join(x for pair in out for x in pair) + "\n")
    _ALIASES[str(target)] = [(_swap_event_code(n, code, fallback), _swap_event_code(e, code, fallback))
                             for n, e in _ALIASES.get(str(target), [])]
    RUNLOG.write(f"[BASE] {target}: no own {', '.join(sorted(fallback))} bank(s); "
                 f"{changed} event name(s) now use base {sorted(set(fallback.values()))}")
    return changed


def source_family_banks(source):
    """Banks the source skin owns: [(rel, category, is_zzp, lang)]."""
    out = []
    for rel in _bnk_scan_files(source, ".bnk"):
        name = os.path.basename(rel).lower()
        cat = _bnk_category_from_filename(rel)
        if cat is None or (cat == "vo" and "_egg" in name):
            continue
        if _bnk_code_from_filename(rel) != source.lstrip("0"):
            continue                              # borrowed / foreign-code banks are not ours
        out.append((rel, cat, _bnk_is_zzp(rel), _bnk_language_suffix(rel)))
    return out


def output_names(target):
    names = set()
    for _d, _s, files in os.walk(os.path.join(OUTPUT_DIR, str(target))):
        names.update(f.lower() for f in files)
    return names


def complete_bank(path, reps):
    """Finish a bank the engine already wrote.

    The engine splits the EventID list by the category in the TARGET NAME and patches
    only that category's banks.  Voice lines named without "vo" (Play_101712_atk,
    Play_sl_atkP ...) count as sfx there, so they are never swapped inside the vo
    bank.  Here every pair whose source hash is still inside the finished bank is
    applied.  Hashes the engine just wrote are never rewritten (no A->B->C chains).
    Returns the number of hashes swapped.
    """
    mask = 0xFFFFFFFF
    try:
        with open(path, "rb") as fh:
            data = fh.read()
    except OSError:
        return 0
    written = {struct.pack("<I", int(r["new_id"]) & mask) for r in reps}
    table = {}
    for r in reps:
        old = struct.pack("<I", int(r["old_id"]) & mask)
        new = struct.pack("<I", int(r["new_id"]) & mask)
        if old != new and old not in table and old not in written:
            table[old] = new
    if not table:
        return 0
    rx = re.compile(b"|".join(re.escape(k) for k in table))
    hits = [0]

    def _swap(m):
        hits[0] += 1
        return table[m.group(0)]
    out = _sub_in_hirc(rx, _swap, data)
    if hits[0]:
        with open(path, "wb") as fh:
            fh.write(out)
    return hits[0]


def fill_gaps(source, target):
    """Make the package complete.

    Every bank the source skin owns must exist for the target.  Banks the
    normal batch skipped are patched here with ALL pairs of the target (a bank
    can hold EventIDs that belong to another category).  A bank that already
    uses the target's own EventID names is passed through renamed.  Banks with
    nothing to swap are reported, never silently dropped.
    Returns (filled, passthrough, unchanged_needed_names).
    """
    path = os.path.join(CACHE_DIR, f"{target}.txt")
    try:
        with open(path, "r", encoding="utf-8", errors="ignore") as fh:
            raw_pairs = _bnk_build_pairs_from_lines(fh.readlines())
    except OSError:
        return 0, 0, []
    pairs = _bnk_apply_language_mode_to_pairs(raw_pairs, "VIP") or raw_pairs
    reps = _bnk_build_replacements_for_category(pairs)
    target_hashes = {get_hash(tg): 1 for tg, _s in pairs}
    fb = base_fallback_codes(target) if _BASE_ENABLED else {}
    for tpl in (harvest_templates() or []):          # names that already carry the target code
        target_hashes[get_hash(tpl.replace("{C}", str(target)))] = 1
        for fb_code in set(fb.values()):
            target_hashes[get_hash(tpl.replace("{C}", fb_code))] = 1
    have = output_names(target)
    filled = passthrough = crossed = 0
    unchanged = []
    src_code = source.lstrip("0")
    for rel, _cat, _zzp, _lang in source_family_banks(source):
        src_name = os.path.basename(rel)
        out_name = re.sub(rf"(?<=_){src_code}(?=[_.])", fb.get(_cat, str(target)), src_name, count=1)
        if out_name.lower() in have:
            if _CROSS_ENABLED:
                for dirpath, _dirs, files in os.walk(os.path.join(OUTPUT_DIR, str(target))):
                    for fn in files:
                        if fn.lower() == out_name.lower():
                            done = complete_bank(os.path.join(dirpath, fn), reps)
                            if done:
                                crossed += done
                                RUNLOG.write(f"[CROSS] {target}: {fn} +{done} swap(s) from other-category pairs")
            continue
        data, hits = _bnk_process_bytes(os.path.join(INPUT_FOLDER, rel), reps)
        if hits <= 0:
            with open(os.path.join(INPUT_FOLDER, rel), "rb") as fh:
                data = fh.read()
            if not _bnk_find_known_hashes_fast(data, target_hashes):
                unchanged.append(out_name)
                continue
            passthrough += 1
        else:
            filled += 1
        sub = os.path.dirname(rel)[len(source):].lstrip("/") or os.path.join("Audio", "android")
        out_dir = os.path.join(OUTPUT_DIR, str(target), sub)
        os.makedirs(out_dir, exist_ok=True)
        with open(os.path.join(out_dir, out_name), "wb") as fh:
            fh.write(data)
        have.add(out_name.lower())
        RUNLOG.write(f"[GAPFILL] {target}: {out_name} (hits={hits})")
    _FILL_STATS[f"cross:{target}"] = crossed
    return filled, passthrough, unchanged


def hirc_clone(data, clones):
    """Give an existing Event object extra names.

    clones: {existing_event_id: [new_event_id, ...]}.  The object is copied with
    a new ID and appended to the HIRC chunk (size and object count updated).
    Needed because one source event can only be RENAMED to one target name.
    Returns (new_bytes, number_of_clones).  The input is returned unchanged
    whenever the HIRC layout is not understood.
    """
    mask = 0xFFFFFFFF
    search = 0
    while True:
        pos = data.find(b"HIRC", search)
        if pos < 0 or pos + 12 > len(data):
            return data, 0
        try:
            size = struct.unpack_from("<I", data, pos + 4)[0]
            end = pos + 8 + size
            count = struct.unpack_from("<I", data, pos + 8)[0]
            cur, seen, ok_layout = pos + 12, {}, end <= len(data)
            for _ in range(count if ok_layout else 0):
                if cur + 9 > end:
                    ok_layout = False
                    break
                ln = struct.unpack_from("<I", data, cur + 1)[0]
                oid = struct.unpack_from("<I", data, cur + 5)[0]
                if cur + 5 + ln > end:
                    ok_layout = False
                    break
                seen.setdefault(oid, (cur, 5 + ln))
                cur += 5 + ln
            if ok_layout and cur == end:
                break
        except struct.error:
            pass
        search = pos + 4
    add, made = b"", 0
    for existing, new_ids in clones.items():
        if existing not in seen:
            continue
        off, ln = seen[existing]
        for nid in new_ids:
            nid &= mask
            if nid in seen:
                continue
            obj = bytearray(data[off:off + ln])
            obj[5:9] = struct.pack("<I", nid)
            if obj[0] == 4:
                # give the copy its OWN action objects: two events never share one action
                n_act = obj[9]
                first = 10
                if n_act & 0x80:
                    n_act = ((n_act & 0x7F) << 8) | obj[10]
                    first = 11
                extra = b""
                for k in range(n_act):
                    at = first + 4 * k
                    if at + 4 > len(obj):
                        break
                    aid = struct.unpack_from("<I", obj, at)[0]
                    if aid not in seen or data[seen[aid][0]] != 3:
                        continue
                    new_aid = get_hash(f"{nid:08x}_{aid:08x}") & mask
                    while new_aid in seen:
                        new_aid = (new_aid + 1) & mask
                    a_off, a_ln = seen[aid]
                    act = bytearray(data[a_off:a_off + a_ln])
                    act[5:9] = struct.pack("<I", new_aid)
                    extra += bytes(act)
                    seen[new_aid] = (a_off, a_ln)
                    made += 1
                    struct.pack_into("<I", obj, at, new_aid)
                add += extra
            add += bytes(obj)
            seen[nid] = (off, ln)
            made += 1
    if not made:
        return data, 0
    out = bytearray(data[:end]) + add + data[end:]
    struct.pack_into("<I", out, pos + 4, size + len(add))
    struct.pack_into("<I", out, pos + 8, count + made)
    return bytes(out), made


def _write_bank_ids(path, source_code, target_code):
    """Give a finished bank the ID of ITS OWN name.

    A Wwise bank carries the hash of its name in the header.  The patched copy of the
    source bank still carried the SOURCE bank's ID (sfx_1161 had the ID of sfx_101614),
    so the game could not tell it apart from / unload it as the bank it asked for.
    """
    try:
        with open(path, "rb") as fh:
            data = bytearray(fh.read())
    except OSError:
        return False
    if data[:4] != b"BKHD" or len(data) < 16:
        return False
    cur = struct.unpack_from("<I", data, 12)[0]
    stem = re.sub(r"(?i)(\.2021)?\.bnk$", "", os.path.basename(path)).lower()
    code = _bnk_code_from_filename(path)
    if not code:
        return False
    swapped = re.sub(rf"(?<=_){code}(?=_|$)", str(source_code).lstrip("0"), stem, count=1)
    options = [(swapped, stem),
               (re.sub(r"_m_[a-z0-9]+$", "", swapped), re.sub(r"_m_[a-z0-9]+$", "", stem))]
    for old_name, new_name in options:
        new_id = get_hash(new_name) & 0xFFFFFFFF
        if cur == new_id:
            return False
        if cur == (get_hash(old_name) & 0xFFFFFFFF):
            struct.pack_into("<I", data, 12, new_id)
            with open(path, "wb") as fh:
                fh.write(bytes(data))
            return True
    return False


def fix_bank_ids(source, target):
    done = 0
    for dirpath, _dirs, files in os.walk(os.path.join(OUTPUT_DIR, str(target))):
        for fn in files:
            if fn.lower().endswith(".bnk") and _write_bank_ids(os.path.join(dirpath, fn), source, target):
                done += 1
                RUNLOG.write(f"[BANKID] {target}: {fn} header ID set to its own name")
    return done


def silent_events(target):
    """Events the game's OWN bank for the target has (with sound) that the result lacks.

    Compared by EventID against the target's original banks in the cache.  These lines
    exist for the target skin but have no counterpart in the source, so they stay silent.
    """
    names = {}
    for evs in _ASSET_EVENTS.values():
        for ev in evs:
            for suffix in ("", "_low"):
                names.setdefault(get_hash(ev + suffix) & 0xFFFFFFFF, ev + suffix)
    lost = []
    originals = {}
    for dirpath, _dirs, files in os.walk(os.path.join(CACHE_DIR, str(target))):
        for fn in files:
            if fn.lower().endswith(".bnk"):
                originals[fn.lower()] = os.path.join(dirpath, fn)
    for dirpath, _dirs, files in os.walk(os.path.join(OUTPUT_DIR, str(target))):
        for fn in files:
            orig = originals.get(fn.lower())
            if not orig or not fn.lower().endswith(".bnk"):
                continue
            try:
                with open(orig, "rb") as fh:
                    before = _hirc_event_actions(fh.read())
                with open(os.path.join(dirpath, fn), "rb") as fh:
                    after = _hirc_event_actions(fh.read())
            except OSError:
                continue
            for eid, n in before.items():
                if n > 0 and eid not in after:
                    lost.append((fn, names.get(eid, f"0x{eid:08x}")))
    return lost


def apply_aliases(target):
    pairs = _ALIASES.get(str(target), [])
    clones = {}
    for new, existing in pairs:
        for suffix in ("", "_low"):
            if suffix and new.lower().endswith("_low"):
                continue
            clones.setdefault(get_hash(existing + suffix) & 0xFFFFFFFF, []).append(get_hash(new + suffix) & 0xFFFFFFFF)
    # every event the game can ask for also gets its "_low" twin (the game asks for
    # Play_x_low on low-quality settings); when the source has no _low sound the
    # normal sound answers it, so the line is never silent.
    try:
        with open(os.path.join(CACHE_DIR, f"{target}.txt"), "r", encoding="utf-8", errors="ignore") as fh:
            lines = [ln.strip() for ln in fh if ln.strip()]
    except OSError:
        lines = []
    for i in range(0, len(lines) - 1, 2):
        tg = lines[i]
        if tg.lower().endswith("_low"):
            continue
        clones.setdefault(get_hash(tg) & 0xFFFFFFFF, []).append(get_hash(tg + "_low") & 0xFFFFFFFF)
    total = 0
    for dirpath, _dirs, files in os.walk(os.path.join(OUTPUT_DIR, str(target))):
        for fn in files:
            if not fn.lower().endswith(".bnk"):
                continue
            path = os.path.join(dirpath, fn)
            try:
                with open(path, "rb") as fh:
                    data = fh.read()
                new_data, made = hirc_clone(data, clones)
                if made:
                    with open(path, "wb") as fh:
                        fh.write(new_data)
                    total += made
                    RUNLOG.write(f"[ALIAS] {target}: {fn} +{made} event(s)")
            except OSError:
                continue
    return total


def pair_categories(target):
    path = os.path.join(CACHE_DIR, f"{target}.txt")
    counts = {}
    try:
        with open(path, "r", encoding="utf-8", errors="ignore") as fh:
            lines = [ln.strip() for ln in fh if ln.strip()]
    except OSError:
        return counts
    for i in range(0, len(lines) - 1, 2):
        c = _bnk_event_category(lines[i])
        counts[c] = counts.get(c, 0) + 1
    return counts


def reasons_from(warns):
    out = []
    for w in warns:
        m = re.search(r"category (\w+); skipped", w)
        if m:
            out.append(f"{m.group(1)}: no matching source bank")
            continue
        m = re.search(r"\] (\w+)/\S+: no hash replacements in (\S+);", w)
        if m:
            out.append(f"{m.group(1)}: nothing to swap in {m.group(2)[:22]}")
    return list(dict.fromkeys(out))


# ══════════════════════════════════════════════════════════════════════════════
#  COMPLETION AGAINST THE TARGET'S OWN BANKS
# ══════════════════════════════════════════════════════════════════════════════
_COMPLETE_ENABLED = True
_CONTAINER_KINDS = (2, 5, 6, 9)          # sound, random/sequence, switch, blend


class BankModel:
    """Read-only view of a Wwise bank: events, their actions, sounds and sizes."""

    def __init__(self, data):
        self.d = data
        self.by = {}
        self.events = []
        self.didx = {}
        pos = 0
        try:
            while pos + 8 <= len(data):
                tag = data[pos:pos + 4]
                size = struct.unpack_from("<I", data, pos + 4)[0]
                if tag == b"DIDX":
                    for i in range(size // 12):
                        mid, _off, ln = struct.unpack_from("<III", data, pos + 8 + 12 * i)
                        self.didx[mid] = ln
                elif tag == b"HIRC":
                    cnt = struct.unpack_from("<I", data, pos + 8)[0]
                    cur = pos + 12
                    for _ in range(cnt):
                        kind = data[cur]
                        ln = struct.unpack_from("<I", data, cur + 1)[0]
                        oid = struct.unpack_from("<I", data, cur + 5)[0]
                        self.by.setdefault(oid, (kind, cur, ln))
                        if kind == 4:
                            self.events.append(oid)
                        cur += 5 + ln
                pos += 8 + size
        except (struct.error, IndexError):
            pass
        self._leaf_cache = {}

    def actions(self, eid):
        kind, cur, _ln = self.by[eid]
        n = self.d[cur + 9]
        first = cur + 10
        if n & 0x80:
            n = ((n & 0x7F) << 8) | self.d[cur + 10]
            first = cur + 11
        return [struct.unpack_from("<I", self.d, first + 4 * i)[0] for i in range(n)]

    def targets(self, eid):
        """Object ids the event's actions point at (the sounds / containers)."""
        out = []
        for a in self.actions(eid):
            if a in self.by and self.by[a][0] == 3:
                out.append(struct.unpack_from("<I", self.d, self.by[a][1] + 11)[0])
        return tuple(out)

    def signature(self, eid):
        sig = []
        for a in self.actions(eid):
            if a in self.by and self.by[a][0] == 3:
                cur = self.by[a][1]
                atype = struct.unpack_from("<H", self.d, cur + 9)[0]
                ext = struct.unpack_from("<I", self.d, cur + 11)[0]
                sig.append((atype, self.by.get(ext, (None,))[0]))
            else:
                sig.append((None, None))
        return tuple(sig)

    def leaves(self, oid, seen=None):
        if oid in self._leaf_cache:
            return self._leaf_cache[oid]
        seen = seen if seen is not None else set()
        if oid in seen or oid not in self.by:
            return frozenset()
        seen.add(oid)
        kind, cur, ln = self.by[oid]
        if kind == 2:
            return frozenset([oid])
        found = set()
        if kind in _CONTAINER_KINDS:
            body = self.d[cur + 9:cur + 5 + ln]
            for i in range(0, max(0, len(body) - 3)):
                w = struct.unpack_from("<I", body, i)[0]
                if w != oid and w in self.by and self.by[w][0] in _CONTAINER_KINDS:
                    found |= self.leaves(w, seen)
        self._leaf_cache[oid] = frozenset(found)
        return self._leaf_cache[oid]

    def size(self, eid):
        media = set()
        for tgt in self.targets(eid):
            for snd in self.leaves(tgt):
                kind, cur, _ln = self.by[snd]
                mid = struct.unpack_from("<I", self.d, cur + 14)[0]
                if mid in self.didx:
                    media.add(mid)
        return sum(self.didx[m] for m in media)


def _bank_files(folder):
    out = {}
    for dirpath, _dirs, files in os.walk(folder):
        for fn in files:
            if fn.lower().endswith(".bnk"):
                out.setdefault(fn.lower(), os.path.join(dirpath, fn))
    return out


def _event_names():
    names = {}
    for evs in _ASSET_EVENTS.values():
        for ev in evs:
            for suffix in ("", "_low"):
                names.setdefault(get_hash(ev + suffix) & 0xFFFFFFFF, ev + suffix)
    return names


def _groups(model, events):
    """Events that play the very same objects belong together (normal + _low twins)."""
    out = {}
    for e in events:
        out.setdefault(model.targets(e), []).append(e)
    return list(out.values())


def plan_completion(out_model, orig_model, claimed, source_ids):
    """Decide which donor sound answers each target event the output lacks.

    The target's ORIGINAL bank lists every EventID the game fires for this
    skin.  An ID that is absent from the output is silent.  Donors are source
    events whose ID the target never asks for.  A donor must act the same way
    (same action types on the same kind of object) and is picked by closeness
    of audio size; events the table never renamed (still carrying the source's
    own ID) are preferred.
    Returns ({donor_event: [new_ids]}, [unresolved ids], [(new_id, donor_id, how)]).
    """
    have = set(out_model.events)
    miss = [e for e in orig_model.events if orig_model.actions(e) and e not in have]
    if not miss:
        return {}, [], []
    donors = [e for e in out_model.events if e not in claimed and out_model.actions(e)]
    mgroups = _groups(orig_model, miss)
    dgroups = _groups(out_model, donors)
    options = []
    for mi, mg in enumerate(mgroups):
        msig, msize = orig_model.signature(mg[0]), orig_model.size(mg[0])
        for di, dg in enumerate(dgroups):
            if out_model.signature(dg[0]) != msig:
                continue
            dsize = out_model.size(dg[0])
            tier = 0 if any(e in source_ids for e in dg) else 1
            cost = tier * 10 + abs(math.log((msize + 1) / (dsize + 1))) + 0.3 * abs(len(mg) - len(dg))
            options.append((cost, mi, di, tier))
    options.sort()
    used_m, used_d, assigned = set(), set(), []
    for cost, mi, di, tier in options:
        if mi in used_m or di in used_d:
            continue
        used_m.add(mi)
        used_d.add(di)
        assigned.append((mi, di, tier))
    clones, report = {}, []
    for mi, di, tier in assigned:
        mg, dg = mgroups[mi], dgroups[di]
        for k, m in enumerate(mg):
            donor = dg[min(k, len(dg) - 1)]
            clones.setdefault(donor, []).append(m)
            report.append((m, donor, "unused source sound" if tier == 0 else "closest source sound"))
    unresolved = [m for mi, mg in enumerate(mgroups) if mi not in used_m for m in mg]
    return clones, unresolved, report


def _set_bank_id(data, name):
    out = bytearray(data)
    if out[:4] == b"BKHD" and len(out) >= 16:
        struct.pack_into("<I", out, 12, get_hash(name) & 0xFFFFFFFF)
    return bytes(out)


def _target_replacements(target):
    try:
        with open(os.path.join(CACHE_DIR, f"{target}.txt"), "r", encoding="utf-8", errors="ignore") as fh:
            raw_pairs = _bnk_build_pairs_from_lines(fh.readlines())
    except OSError:
        return []
    pairs = _bnk_apply_language_mode_to_pairs(raw_pairs, "VIP") or raw_pairs
    return _bnk_build_replacements_for_category(pairs)


def complete_target_banks(source, target):
    """Make every bank of the target as complete as the target's own bank.

    1. A zzp bank the target owns but the output lacks is built from the
       source's zzp bank, or - when the source skin has none - from the finished
       normal bank of the same category (its sounds live there).
    2. Every output bank is compared with the target's ORIGINAL bank of the same
       name: each EventID the original has and the output lacks is answered by
       the best unused source sound.
    Returns {"completed": n, "zzp": [names], "unresolved": [(file, name)]}.
    """
    result = {"completed": 0, "zzp": [], "unresolved": []}
    originals = _bank_files(os.path.join(CACHE_DIR, str(target)))
    if not originals:
        return result
    out_root = os.path.join(OUTPUT_DIR, str(target))
    outputs = _bank_files(out_root)
    source_files = _bank_files(os.path.join(CACHE_DIR, str(source)))
    names = _event_names()
    source_ids = set()
    for path in source_files.values():
        try:
            with open(path, "rb") as fh:
                source_ids.update(BankModel(fh.read()).events)
        except OSError:
            continue
    claimed = {}
    for fn, path in originals.items():
        cat = _bnk_category_from_filename(fn)
        if cat is None:
            continue
        try:
            with open(path, "rb") as fh:
                claimed.setdefault(cat, set()).update(BankModel(fh.read()).events)
        except OSError:
            continue

    reps = None
    for fn, opath in sorted(originals.items(), key=lambda kv: (not kv[0].startswith("zzp_"), kv[0])):
        cat = _bnk_category_from_filename(fn)
        if cat is None or (cat == "vo" and "_egg" in fn):
            continue
        # ── 1 · missing zzp bank ──
        if fn.startswith("zzp_") and fn not in outputs:
            normal = outputs.get(fn[4:])
            zdata = None
            for sfn, spath in source_files.items():            # the source's own zzp bank first
                if sfn.startswith("zzp_") and _bnk_category_from_filename(sfn) == cat and \
                        _bnk_language_suffix(sfn) == _bnk_language_suffix(fn):
                    reps = reps if reps is not None else _target_replacements(target)
                    patched, hits = _bnk_process_bytes(spath, reps)
                    if hits > 0:
                        zdata = patched
                        break
            if zdata is None and normal:
                with open(normal, "rb") as fh:
                    zdata = fh.read()
            if zdata is None:
                continue
            stem = re.sub(r"(?i)(\.2021)?\.bnk$", "", fn)
            zdata = _set_bank_id(zdata, stem)
            dest = os.path.join(out_root, os.path.relpath(os.path.dirname(opath), os.path.join(CACHE_DIR, str(target))), fn)
            os.makedirs(os.path.dirname(dest), exist_ok=True)
            with open(dest, "wb") as fh:
                fh.write(zdata)
            outputs[fn] = dest
            result["zzp"].append(fn)
            RUNLOG.write(f"[COMPLETE] {target}: created {fn}")
        # ── 2 · compare with the target's own bank ──
        opath_out = outputs.get(fn)
        if not opath_out:
            continue
        try:
            with open(opath, "rb") as fh:
                orig_model = BankModel(fh.read())
            with open(opath_out, "rb") as fh:
                out_data = fh.read()
            out_model = BankModel(out_data)
            clones, unresolved, report = plan_completion(out_model, orig_model, claimed.get(cat, set()), source_ids)
            if clones:
                new_data, made = hirc_clone(out_data, {d: [i for i in ids] for d, ids in clones.items()})
                if made:
                    with open(opath_out, "wb") as fh:
                        fh.write(new_data)
                    result["completed"] += len(report)
                    for new_id, donor, how in report:
                        RUNLOG.write(f"[COMPLETE] {target}: {fn}: {names.get(new_id, hex(new_id))} <- source sound "
                                     f"{hex(donor)} ({how})")
            for eid in unresolved:
                result["unresolved"].append((fn, names.get(eid, f"0x{eid:08x}")))
                RUNLOG.write(f"[COMPLETE] {target}: {fn}: {names.get(eid, hex(eid))} has no matching source sound")
        except OSError:
            continue
    return result




def _patch_target(source, target):
    mark = time.time() - 1
    failure = None
    RUNLOG.warns = []
    fallback = {}
    if _BASE_ENABLED:
        try:
            fallback = base_fallback_codes(target)
            if fallback:
                apply_base_fallback(target, fallback)
        except Exception:
            RUNLOG.write(traceback.format_exc())
    LIVE.start(f"Patching {target}")
    try:
        _bnk_process_txt_batch(source, [target], f"{target}.txt", "VIP")
    except Exception as exc:
        failure = exc
        RUNLOG.write(traceback.format_exc())
    finally:
        LIVE.stop()
    reasons = reasons_from(RUNLOG.warns)
    filled = passed = 0
    unchanged = []
    if failure is None:
        LIVE.start(f"Completing {target}")
        try:
            filled, passed, unchanged = fill_gaps(source, target)
        except Exception as exc:
            RUNLOG.write(traceback.format_exc())
        finally:
            LIVE.stop()
    aliased = 0
    if failure is None and _ALIAS_ENABLED:
        try:
            aliased = apply_aliases(target)
        except Exception:
            RUNLOG.write(traceback.format_exc())
    ids_fixed = 0
    silent = []
    completion = {"completed": 0, "zzp": [], "unresolved": []}
    if failure is None:
        try:
            ids_fixed = fix_bank_ids(source, target)
        except Exception:
            RUNLOG.write(traceback.format_exc())
        if _COMPLETE_ENABLED:
            LIVE.start(f"Matching {target} to its own banks")
            try:
                completion = complete_target_banks(source, target)
            except Exception:
                RUNLOG.write(traceback.format_exc())
            finally:
                LIVE.stop()
        try:
            silent = silent_events(target)
            for fn, name in silent:
                RUNLOG.write(f"[SILENT] {target}: {fn}: {name} exists in the target's own bank but has no source sound")
        except Exception:
            RUNLOG.write(traceback.format_exc())
    files, size, bad = collect_outputs(target, mark)
    expected = len([1 for _r, _c, _z, _l in source_family_banks(source)])
    return {"target": target, "files": files, "size": size, "bad": bad, "failure": failure,
            "cats": categories_of(target, mark), "recovered": _ENGINE_STATS.get(target, 0),
            "reasons": reasons, "aliased": aliased, "base": fallback, "filled": filled + passed, "unchanged": unchanged, "expected": expected,
            "ids_fixed": ids_fixed, "silent": silent, "completion": completion}


def _studio_pipeline(cfg, hero, src_skin, tgt_skins, source, targets, started):
    version = cfg["version"]

    # ── 1 · game data + banks ──
    section("Preparing")
    index = bundle_stage(cfg)
    if index is None:
        return []
    for skin in [src_skin] + tgt_skins:
        label = f"Banks · {make_code(hero, skin)}"
        LIVE.start(label)
        try:
            code, count, size, fell = fetch_code_banks(version, hero, skin, index)
        finally:
            LIVE.stop()
        if not count:
            if code == source:
                err(f"No banks found for source {code}")
                return []
            warn(label, "nothing downloaded - layout will be inferred")
        else:
            ok(label, f"{count} files · {human(size)}" + (" · base fallback" if fell else ""))

    global _PHYS_EVENT_IDS
    _PHYS_EVENT_IDS = set()
    step("Reading game EventID lists", harvest_templates)
    variants = set()
    for code, evs in _ASSET_EVENTS.items():
        if hero_of_code(code) == hero:
            for ev in evs:
                variants.update(get_hash(v) & 0xFFFFFFFF for v in (ev, ev[:-1], ev[:-2]) if len(v) > 6)

    def _prescan():
        for code in [source] + targets:
            _PHYS_EVENT_IDS.update(_folder_hits(os.path.join(CACHE_DIR, code), variants))
    step("Scanning banks", _prescan)

    # ── 2 · EventID analysis ──
    section("Analyzing audio")
    generated = step("Reading EventIDs", lambda: _generate_for(source, targets, hero=hero))
    total = _EXTRACT_STATS["exact"] + _EXTRACT_STATS["ambiguous"]
    if total:
        ok("EventID names", f"{_EXTRACT_STATS['exact'] * 100 // total}% read exactly")
    if not generated:
        warn("No EventID list could be built from the game data")
    for name in generated:
        target = name[:-4]
        good, whole, bad = verify_pairs(target, source)
        extra = _ENGINE_STATS.get(target, 0)
        filled = _FILL_STATS.get(target, 0)
        exact_n = _RECORD_STATS.get(target, (0, 0))[0]
        ok(f"{target}", f"{_count_pairs(os.path.join(CACHE_DIR, name))} pairs"
           + (f" · {exact_n} exact" if exact_n else "")
           + (f" · +{filled} from patterns" if filled else "")
           + (f" · +{extra} recovered" if extra else "") + (f" · {good}/{whole} names verified" if whole else ""))
        cats_n = pair_categories(target)
        info("  ".join(f"{c} {cats_n[c]}" for c in CATEGORY_ORDER if c in cats_n) or "no pairs")
        for n in bad[:8]:
            RUNLOG.write(f"[UNVERIFIED] {target}: {n}")

    # ── 3 · entrance sounds ──
    section("Entrance sounds")
    evidence = step("Checking entrance EventIDs", lambda: entrance_evidence([source] + targets))
    phys = physical_hits(source, [f"Play_show_{source}", f"Play_show_vo_{source}"])
    has_evidence = bool(phys) or any(evidence.get((c, source.lstrip('0') or '0')) for c in ("show", "show_vo"))
    txt_ready = []
    for target in targets:
        exists = os.path.isfile(os.path.join(CACHE_DIR, f"{target}.txt"))
        if not exists and not has_evidence:
            warn(f"{target}", "no EventID list and no entrance evidence - skipped")
            continue
        added = inject_entrance(target, entrance_pairs(source, target, True))
        ok(f"{target}", f"+{added} entrance pairs" if added else "entrance already covered")
        txt_ready.append(target)
    if not txt_ready:
        err("Nothing to patch.")
        return []

    # ── 4 · patch (with an automatic second chance) ──
    section("Patching banks")
    results = []
    for target in txt_ready:
        res = _patch_target(source, target)
        missing = [c for c in ("sfx", "vo") if c not in res["cats"]]
        if missing and not res["failure"]:
            warn(f"{target}", f"no {' / '.join(missing)} banks - retrying with relaxed checks")
            _generate_for(source, [target], relaxed=True, hero=hero)
            inject_entrance(target, entrance_pairs(source, target, True))
            retry = _patch_target(source, target)
            if len(retry["cats"]) > len(res["cats"]) or retry["files"] > res["files"]:
                res = retry
                res["relaxed"] = True
        cats = "  ".join((f"{GOOD}{c}{R}" if c in res["cats"] else f"{DIM}{c}{R}") for c in CATEGORY_ORDER)
        if res["failure"]:
            err(f"{target}", str(res["failure"])[:30])
        elif res["files"]:
            ok(f"{target}", f"{res['files']} banks · {human(res['size'])}" + (f" · {res['bad']} invalid" if res["bad"] else ""))
            print(f"      {cats}" + (f"   {DIM}(relaxed checks){R}" if res.get("relaxed") else ""))
            if res.get("base"):
                info("no own " + " / ".join(c for c in CATEGORY_ORDER if c in res["base"])
                     + f" bank: named after base {sorted(set(res['base'].values()))[0]}")
            if _FILL_STATS.get(f"cross:{target}"):
                info(f"{_FILL_STATS[f'cross:{target}']} voice/sfx name(s) completed in banks of another category")
            if res.get("aliased"):
                info(f"{res['aliased']} fallback name(s) added for mismatched events")
            if res.get("filled"):
                info(f"{res['filled']} bank(s) completed from the source")
            comp = res.get("completion") or {}
            if comp.get("zzp"):
                info("zzp bank(s) built: " + ", ".join(n.split(".")[0] for n in comp["zzp"]))
            if comp.get("completed"):
                info(f"{comp['completed']} event(s) the skin's own bank has were missing - filled from the source")
            if comp.get("unresolved"):
                info(f"{len(comp['unresolved'])} event(s) have no matching source sound - see log")
            if res.get("ids_fixed"):
                info(f"{res['ids_fixed']} bank header ID(s) corrected to the bank's own name")
            if res.get("silent"):
                info(f"{len(res['silent'])} line(s) of the target have no source sound (silent) - see log")
            if res.get("unchanged"):
                info(f"{len(res['unchanged'])} source bank(s) have nothing to swap: skipped")
            for why in res.get("reasons", [])[:3]:
                info(why)
        else:
            warn(f"{target}", "no bank was written")
        results.append(res)
    return results


def _count_pairs(path):
    try:
        with open(path, "r", encoding="utf-8", errors="ignore") as fh:
            return sum(1 for ln in fh if ln.strip()) // 2
    except OSError:
        return 0


def _print_summary(results, started):
    total_files = sum(r["files"] for r in results)
    total_size = sum(r["size"] for r in results)
    print()
    lines = [f"{GOOD if total_files else WARN}{'Done' if total_files else 'Finished with warnings'}{R}  "
             f"{DIM}in {fmt_time(time.time() - started)}{R}", ""]
    for r in results:
        mark = f"{BAD}✗" if r["failure"] else (f"{GOOD}✓" if r["files"] else f"{WARN}!")
        lines.append(f"{mark}{R} {TXT}{r['target']:<8}{R} {WARN}{r['files']:>3}{R} {DIM}banks · {human(r['size'])}{R}")
    lines += ["", f"{DIM}total{R}  {TXT}{total_files} banks · {human(total_size)}{R}",
              f"{DIM}saved to{R}  {TXT}{short(OUTPUT_DIR, term_w() - 16)}{R}"]
    card(lines, GOOD if total_files else WARN)


# ══════════════════════════════════════════════════════════════════════════════
#  3 · SETTINGS
# ══════════════════════════════════════════════════════════════════════════════
def ask_version(prompt="Game version  (e.g. 1250.1)"):
    while True:
        value = ask(prompt)
        if value:
            return value
        err("Version cannot be empty.")


def first_run_setup(cfg):
    header("BNK TOOLKIT", "welcome · one-time setup")
    info("Your version is saved. Change it later in Settings.")
    cfg["version"] = ask_version()
    save_config(cfg)
    ok("Saved", cfg["version"])
    time.sleep(0.8)


def view_log():
    header("LAST RUN LOG", "technical details of the previous run")
    try:
        with open(LOG_PATH, "r", encoding="utf-8", errors="ignore") as fh:
            lines = fh.read().splitlines()
    except OSError:
        info("No log yet.")
        pause()
        return
    keep = [ln for ln in lines if ln.strip()][-40:]
    print()
    for ln in keep:
        print(f" {DIM}{ln[:term_w() - 3]}{R}")
    pause()


def run_settings(cfg):
    while True:
        cache_size = dir_size(CACHE_DIR)
        header("SETTINGS", "", [("Version", f"{WARN}{cfg.get('version') or '-'}{R}")])
        print()
        on = lambda v: f"{GOOD}on{R}" if v else f"{DIM}off{R}"
        menu_item("1", "Game version", f"currently {cfg.get('version') or '-'}")
        menu_item("2", "Keep downloaded banks", "faster repeat runs, uses space", on(cfg.get("keep_banks", False)))
        menu_item("3", "Fallback names", "also name mismatched events by their natural name", on(cfg.get("aliases", True)))
        menu_item("4", "Match by action", "atk stays atk, skill02 stays skill02, even if the table crosses them", on(cfg.get("semantic", True)))
        menu_item("5", "Base fallback", "skins without own banks use the base skin's bank and names", on(cfg.get("base", True)))
        menu_item("6", "Complete banks", "swap names that sit in a bank of another category", on(cfg.get("cross", True)))
        menu_item("7", "Match target banks", "fill events the skin's own bank has; build zzp banks", on(cfg.get("complete", True)))
        menu_item("8", "View last log", "technical details of the previous run")
        menu_item("9", "Clear cache", f"private cache: {human(cache_size)}")
        menu_item("10", "Back")
        choice = ask("Select")
        if choice == "1":
            new = ask("New version  (Enter = keep)")
            if new and new != cfg.get("version"):
                cfg["version"] = new
                save_config(cfg)
                ok("Saved", new)
                time.sleep(0.7)
        elif choice == "2":
            cfg["keep_banks"] = not cfg.get("keep_banks", False)
            save_config(cfg)
        elif choice == "3":
            cfg["aliases"] = not cfg.get("aliases", True)
            save_config(cfg)
        elif choice == "4":
            cfg["semantic"] = not cfg.get("semantic", True)
            save_config(cfg)
        elif choice == "5":
            cfg["base"] = not cfg.get("base", True)
            save_config(cfg)
        elif choice == "6":
            cfg["cross"] = not cfg.get("cross", True)
            save_config(cfg)
        elif choice == "7":
            cfg["complete"] = not cfg.get("complete", True)
            save_config(cfg)
        elif choice == "8":
            view_log()
        elif choice == "9":
            for name in os.listdir(CACHE_DIR):
                path = os.path.join(CACHE_DIR, name)
                shutil.rmtree(path, ignore_errors=True) if os.path.isdir(path) else _silent_remove(path)
            ok("Cache cleared")
            time.sleep(0.7)
        elif choice in ("10", "", "0", "b"):
            return


# ══════════════════════════════════════════════════════════════════════════════
#  MAIN MENU
# ══════════════════════════════════════════════════════════════════════════════
def menu_item(num, label, hint="", tag=""):
    print(f"   {ACC}{num}{R} {DIM}›{R} {BOLD}{TXT}{label}{R}" + (f"   {tag}" if tag else ""))
    if hint:
        print(f"       {DIM}{hint}{R}")


def draw_main(cfg):
    header("BNK TOOLKIT", "audio swap studio", common_chips(cfg))
    print()
    menu_item("1", "BNK Studio", "download · analyze · patch · export to saved/")
    menu_item("2", "Settings", "version · cache · log")
    menu_item("3", "Exit")


def main():
    if not ensure_dirs():
        header("BNK TOOLKIT", "storage not ready")
        err(f"Cannot create {OUTPUT_DIR}")
        info("In Termux run:  termux-setup-storage   then restart.")
        pause()
        return
    cfg = load_config()
    try:
        if not cfg.get("version"):
            first_run_setup(cfg)
        while True:
            draw_main(cfg)
            choice = ask("Select")
            try:
                if choice == "1":
                    run_studio(cfg)
                elif choice == "2":
                    run_settings(cfg)
                elif choice in ("3", "0", "q", "exit"):
                    break
                else:
                    warn("Pick 1-3.")
                    time.sleep(0.7)
            except Abort:
                continue
            except KeyboardInterrupt:
                LIVE.stop()
                print()
                warn("Cancelled.")
                time.sleep(0.7)
            except Exception as exc:
                LIVE.stop()
                err(f"Unexpected error: {exc}")
                try:
                    RUNLOG.open()
                    RUNLOG.write(traceback.format_exc())
                    RUNLOG.close()
                except Exception:
                    pass
                pause()
    except (KeyboardInterrupt, Abort):
        pass
    clear()
    print(f"\n  {gradient('BNK TOOLKIT')} {DIM}· session closed{R}\n")


if __name__ == "__main__":
    main()
