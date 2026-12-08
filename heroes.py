#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Builds data/heroes.json (which heroes exist and which skins each has) from the game's own files,
and data/probe_report.txt (a readable dump of what is inside those files, used to find hero names).

    python heroes.py 1250.1

Environment: BOT_TOKEN, JOB_CHAT, JOB_MSG (optional) -> a Telegram message when finished.
"""
import os

os.environ["NO_COLOR"] = "1"
os.environ.setdefault("BNK_BASE", "/tmp/bnk_out")
os.environ.setdefault("BNK_HOME", "/tmp/bnk_home")

import collections
import datetime
import json
import re
import sys
import traceback

import requests

import bnk_toolkit as bnk

OUT_DIR = "data"
BANK_RX = re.compile(r"^(?:zzp_)?(?:sfx|vo|show_vo|show)_(\d{4,6})(?:_|\.)")
# Well-known hero names, used only as search words to find which asset stores the name table.
SENTINELS = ["Miya", "Balmond", "Saber", "Alucard", "Layla", "Eudora", "Zilong", "Tigreal", "Franco", "Karina", "Hanabi"]
PRINTABLE_RUN = re.compile(rb"[\x20-\x7e]{5,}")
REPORT_LIMIT = 380_000


def code_to_hero_skin(code):
    """Inverse of make_code. Returns (hero, skin) or None when the code is not a hero/skin code."""
    code = str(code)
    hero = bnk.hero_of_code(code)
    if not hero or not 1 <= hero <= 999:
        return None
    skin = int(code) % (10 if len(code) == 4 else 100)
    if not 1 <= skin <= 99:
        return None
    try:
        return (hero, skin) if bnk.make_code(hero, skin) == code else None
    except ValueError:
        return None


def collect_codes(paths):
    """code -> evidence, from bank file names (Document/LoadResModule) and GameResAlternative assets."""
    codes = collections.defaultdict(lambda: {"banks": 0, "gameres": False})
    index = bnk.index_bnk_names([paths.get(n) for n in bnk.BUNDLES])
    for fn in index:
        m = BANK_RX.match(fn.lower())
        if m:
            codes[m.group(1)]["banks"] += 1
    gr = paths.get("GameResAlternative.unity3d")
    if gr:
        try:
            for code in bnk._bnk_gameres_byte_assets(gr):
                codes[str(code)]["gameres"] = True
        except Exception:
            print("GameResAlternative scan failed:\n" + traceback.format_exc())
    return codes, len(index)


def build_heroes(codes, names):
    heroes = {}
    for code, ev in codes.items():
        hs = code_to_hero_skin(code)
        if not hs:
            continue
        hero, skin = hs
        entry = heroes.setdefault(str(hero), {"name": names.get(hero), "skins": [], "exclusive": []})
        if skin not in entry["skins"]:
            entry["skins"].append(skin)
        if ev["gameres"] and skin not in entry["exclusive"]:
            entry["exclusive"].append(skin)
    for entry in heroes.values():
        entry["skins"].sort()
        entry["exclusive"].sort()
    return dict(sorted(heroes.items(), key=lambda kv: int(kv[0])))


# ── probe ────────────────────────────────────────────────────────────────────
def printable_ratio(raw):
    if not raw:
        return 0.0
    return sum(1 for c in raw if 32 <= c < 127 or c in (9, 10, 13)) / len(raw)


def context(raw, pos, width=90):
    chunk = raw[max(0, pos - width):pos + width]
    text = "".join(chr(c) if 32 <= c < 127 else "." for c in chunk)
    hexs = raw[max(0, pos - 12):pos + 12].hex(" ")
    return f"text: {text}\n      hex : {hexs}"


def probe(paths):
    import UnityPy
    lines = []
    w = lines.append
    for name, path in paths.items():
        if not path:
            w(f"\n##### {name}: NOT DOWNLOADED")
            continue
        try:
            env = UnityPy.load(path)
            objs = list(env.objects)
        except Exception:
            w(f"\n##### {name}: cannot open\n{traceback.format_exc()}")
            continue
        types = collections.Counter(o.type.name for o in objs)
        w(f"\n##### {name}   file {os.path.getsize(path):,} bytes   {len(objs)} objects")
        w("types: " + ", ".join(f"{k}={v}" for k, v in types.most_common()))
        try:
            keys = list(env.container.keys())
            w(f"container paths: {len(keys)}; first 40:")
            for k in keys[:40]:
                w("   " + str(k))
        except Exception:
            pass

        rows, hits = [], collections.defaultdict(list)
        for o in objs:
            try:
                raw = bytes(o.get_raw_data())
            except Exception:
                continue
            nm = ""
            if len(objs) <= 6000 or o.type.name in ("TextAsset", "MonoBehaviour"):
                try:
                    d = o.read()
                    nm = str(getattr(d, "m_Name", "") or getattr(d, "name", "") or "")
                except Exception:
                    pass
            rows.append((o.type.name, nm, len(raw), raw))
            for word in SENTINELS:
                for enc, label in ((word.encode(), "utf8"), (word.encode("utf-16-le"), "utf16")):
                    pos = raw.find(enc)
                    if pos >= 0:
                        hits[word].append((o.type.name, nm, len(raw), label, pos, raw))

        w(f"-- largest 60 objects (type, name, bytes):")
        for t, nm, size, _raw in sorted(rows, key=lambda r: -r[2])[:60]:
            w(f"   {t:<14} {size:>10,}  {nm}")
        text_assets = [r for r in rows if r[0] == "TextAsset"]
        w(f"-- TextAssets: {len(text_assets)} (names, first 150):")
        for t, nm, size, _raw in text_assets[:150]:
            w(f"   {size:>9,}  {nm}")

        w("-- samples of the 25 biggest TextAssets:")
        for t, nm, size, raw in sorted(text_assets, key=lambda r: -r[2])[:25]:
            ratio = printable_ratio(raw[:4000])
            if ratio > 0.9:
                w(f"   [{nm}] text-like ({ratio:.0%}):\n      " + raw[:300].decode("utf-8", "replace").replace("\n", "\n      "))
            else:
                runs = [m.group(0).decode("ascii") for m in PRINTABLE_RUN.finditer(raw)][:20]
                w(f"   [{nm}] binary ({ratio:.0%}), first strings: {runs}")

        w("-- hero-name search (well-known names as search words):")
        if not hits:
            w("   none of the search words occur in this bundle")
        for word, found in hits.items():
            w(f"   '{word}': in {len(found)} object(s)")
            for t, nm, size, label, pos, raw in found[:3]:
                w(f"      {t} '{nm}' ({size:,} bytes) as {label} at offset {pos}")
                w("      " + context(raw, pos).replace("\n", "\n      "))
    text = "\n".join(lines)
    return text[:REPORT_LIMIT]


# ── main ─────────────────────────────────────────────────────────────────────
def notify(text):
    token, chat = os.environ.get("BOT_TOKEN"), os.environ.get("JOB_CHAT")
    if not (token and chat):
        return
    mid = os.environ.get("JOB_MSG")
    method, data = ("editMessageText", {"message_id": mid}) if mid else ("sendMessage", {})
    try:
        requests.post(f"https://api.telegram.org/bot{token}/{method}",
                      data={"chat_id": chat, "text": text, **data,
                            "reply_markup": json.dumps({"inline_keyboard": [[{"text": "🏠 Menu", "callback_data": "menu"}]]})},
                      timeout=30)
    except Exception:
        pass


def main(version):
    os.makedirs(OUT_DIR, exist_ok=True)
    bnk.prepare_cache(version)
    paths, _total = bnk.fetch_bundles(version)
    if not paths.get("GameResAlternative.unity3d"):
        notify(f"❌ Could not download the game data for version {version}. Check the version number.")
        sys.exit(1)
    codes, n_names = collect_codes(paths)
    names = {}                                   # filled in once the probe report shows where names live
    heroes = build_heroes(codes, names)
    with open(os.path.join(OUT_DIR, "heroes.json"), "w", encoding="utf-8") as fh:
        json.dump({"version": version, "generated": datetime.datetime.utcnow().isoformat() + "Z",
                   "bank_names_seen": n_names, "heroes": heroes}, fh, ensure_ascii=False, separators=(",", ":"))
    report = probe(paths)
    with open(os.path.join(OUT_DIR, "probe_report.txt"), "w", encoding="utf-8") as fh:
        fh.write(f"version {version}\n{len(heroes)} heroes, {sum(len(h['skins']) for h in heroes.values())} skins\n{report}")
    notify(f"✅ Hero list updated for {version}: {len(heroes)} heroes, "
           f"{sum(len(h['skins']) for h in heroes.values())} skins found.")
    print(f"{len(heroes)} heroes written")


if __name__ == "__main__":
    if not bnk.HAS_UNITYPY:
        notify("❌ UnityPy is missing on the runner.")
        sys.exit("UnityPy missing")
    main(sys.argv[1] if len(sys.argv) > 1 else os.environ.get("JOB_VERSION", ""))
