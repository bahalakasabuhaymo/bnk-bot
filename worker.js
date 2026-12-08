// BNK Studio - Cloudflare Worker
// Answers every Telegram tap instantly (menus, keypads, settings) and starts the
// heavy swap job on GitHub Actions. Paste this whole file into a Worker.
//
// Variables / secrets the Worker needs (Settings -> Variables and secrets):
//   BOT_TOKEN       Telegram bot token                      (secret)
//   WEBHOOK_SECRET  letters/digits/_/- only, you invent it  (secret)
//   ALLOWED_USERS   your numeric Telegram id (comma list for several)
//   GH_TOKEN        GitHub fine-grained token, Actions: read & write   (secret)
//   GH_REPO         e.g. yourname/bnk-bot
//   GAME_VERSION    optional default, e.g. 1250.1
//   GH_BRANCH       optional, default "main"
// Optional KV binding named KV: remembers version + options between visits.

const OPTIONS = {
  aliases: "Fallback names", semantic: "Match by action", base: "Base fallback",
  cross: "Complete banks", complete: "Match target banks", keep_banks: "Keep downloads",
};
const DEFAULT_OPTS = { aliases: true, semantic: true, base: true, cross: true, complete: true, keep_banks: false };
const MAX_TARGETS = 6;
const PER_PAGE = 20;

const esc = (s) => String(s).replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;");
const b = (text, data) => ({ text, callback_data: data });
const num = (v) => (/^\d+$/.test(v) ? parseInt(v, 10) : NaN);

// ── Telegram + storage ───────────────────────────────────────────────────────
async function tg(env, method, body) {
  try {
    const r = await fetch(`https://api.telegram.org/bot${env.BOT_TOKEN}/${method}`, {
      method: "POST", headers: { "content-type": "application/json" }, body: JSON.stringify(body),
    });
    return await r.json();
  } catch (e) { return {}; }
}
const send = (env, chat, p) => tg(env, "sendMessage", { chat_id: chat, text: p.text, parse_mode: "HTML", reply_markup: { inline_keyboard: p.kb } });
const edit = (env, chat, mid, p) => tg(env, "editMessageText", { chat_id: chat, message_id: mid, text: p.text, parse_mode: "HTML", reply_markup: { inline_keyboard: p.kb } });

async function getSettings(env) {
  let s = {};
  try { if (env.KV) s = JSON.parse((await env.KV.get("settings")) || "{}"); } catch (e) {}
  return { version: s.version || env.GAME_VERSION || "", opts: { ...DEFAULT_OPTS, ...(s.opts || {}) } };
}
async function saveSettings(env, s) { if (env.KV) await env.KV.put("settings", JSON.stringify(s)); }

// ── pages ────────────────────────────────────────────────────────────────────
function pageMain(s) {
  return {
    text: `🎧 <b>BNK Studio</b>\nSwap hero sound banks between skins.\n\nGame version: <code>${esc(s.version || "not set")}</code>`,
    kb: [[b("🔁 New swap", "N")], [b("⚙️ Settings", "O"), b("❓ Help", "?")]],
  };
}

function keypad(prefix, cur, opts) {
  const rows = [["1", "2", "3"], ["4", "5", "6"], ["7", "8", "9"]].map((r) => r.map((k) => b(k, `${prefix}|${cur}|${k}`)));
  rows.push([b(opts.dot ? "." : " ", opts.dot ? `${prefix}|${cur}|.` : "noop"), b("0", `${prefix}|${cur}|0`), b("⌫", `${prefix}|${cur}|<`)]);
  return rows;
}

function pageHero(cur) {
  const kb = keypad("H", cur, {});
  kb.push([b("Next ➡️", `H|${cur}|ok`)], [b("✖ Cancel", "M")]);
  return { text: `🔁 <b>New swap</b> · step 1 of 3\n\nHero number: <b>${cur || "–"}</b>\nTap the digits (1–999).`, kb };
}

function pageSource(hero, cur) {
  const kb = keypad(`S|${hero}`, cur, {});
  kb.push([b("Next ➡️", `S|${hero}|${cur}|ok`)], [b("⬅️ Back", `H|${hero}|`), b("✖ Cancel", "M")]);
  return { text: `🔁 <b>New swap</b> · step 2 of 3\nHero <b>${hero}</b>\n\nSource skin (the one to copy): <b>${cur || "–"}</b>\nTap the digits (1–99).`, kb };
}

function pageTargets(hero, src, sel, page) {
  const list = [];
  for (let n = 1; n <= 99; n++) if (n !== src) list.push(n);
  const pages = Math.ceil(list.length / PER_PAGE);
  page = Math.min(Math.max(page, 1), pages);
  const key = (p, k) => `T|${hero}|${src}|${sel.join(",")}|${p}|${k}`;
  const slice = list.slice((page - 1) * PER_PAGE, page * PER_PAGE);
  const kb = [];
  for (let i = 0; i < slice.length; i += 5) {
    kb.push(slice.slice(i, i + 5).map((n) => b(`${sel.includes(n) ? "✅" : ""}${n}`, key(page, `t${n}`))));
  }
  kb.push([b("◀", key(page - 1, "-")), b(`${page}/${pages}`, key(page, "-")), b("▶", key(page + 1, "-"))]);
  if (sel.length) kb.push([b(`Review ➡️  (${sel.length} picked)`, `R|${hero}|${src}|${sel.join(",")}`)]);
  kb.push([b("⬅️ Back", `S|${hero}|${src}|`), b("✖ Cancel", "M")]);
  return {
    text: `🔁 <b>New swap</b> · step 3 of 3\nHero <b>${hero}</b> · source skin <b>${src}</b>\n\nTap the skins that should receive it (max ${MAX_TARGETS}):\n<b>${sel.join(", ") || "none yet"}</b>`,
    kb,
  };
}

function pageReview(s, hero, src, sel) {
  const ok = !!s.version;
  const kb = [];
  if (ok) kb.push([b("🚀 Start swap", `G|${hero}|${src}|${sel.join(",")}`)]);
  else kb.push([b("🏷 Set game version first", "V||")]);
  kb.push([b("✏️ Change skins", `T|${hero}|${src}|${sel.join(",")}|1|-`)], [b("✖ Cancel", "M")]);
  return {
    text: `📋 <b>Ready?</b>\n\nHero: <b>${hero}</b>\nCopy skin <b>${src}</b> → skins <b>${sel.join(", ")}</b>\nGame version: <code>${esc(s.version || "not set")}</code>`,
    kb,
  };
}

function pageSettings(s) {
  const kb = [];
  let row = [];
  for (const [k, label] of Object.entries(OPTIONS)) {
    row.push(b(`${s.opts[k] ? "✅" : "❌"} ${label}`, `O|${k}`));
    if (row.length === 2) { kb.push(row); row = []; }
  }
  if (row.length) kb.push(row);
  kb.push([b(`🏷 Game version: ${s.version || "not set"}`, `V|${s.version}|`)], [b("⬅️ Back", "M")]);
  return { text: "⚙️ <b>Settings</b>\nTap an option to turn it on or off.", kb };
}

function pageVersion(cur) {
  const kb = keypad("V", cur, { dot: true });
  kb.push([b("💾 Save", `V|${cur}|ok`)], [b("⬅️ Back", "O")]);
  return { text: `🏷 <b>Game version</b>\n\nCurrent entry: <b>${cur || "–"}</b>\nExample: 1250.1`, kb };
}

const pageHelp = () => ({
  text: "❓ <b>Help</b>\n\n1. Tap <b>New swap</b>\n2. Enter the hero, the source skin, then pick target skins\n3. Tap <b>Start swap</b>\n\nThe finished banks arrive here as zip files (a few minutes).",
  kb: [[b("⬅️ Back", "M")]],
});

// ── GitHub dispatch ──────────────────────────────────────────────────────────
async function dispatch(env, inputs) {
  const r = await fetch(`https://api.github.com/repos/${env.GH_REPO}/actions/workflows/bot.yml/dispatches`, {
    method: "POST",
    headers: {
      Authorization: `Bearer ${env.GH_TOKEN}`, Accept: "application/vnd.github+json",
      "User-Agent": "bnk-bot", "X-GitHub-Api-Version": "2022-11-28",
    },
    body: JSON.stringify({ ref: env.GH_BRANCH || "main", inputs }),
  });
  if (r.status === 204) return null;
  return `GitHub said ${r.status}: ${(await r.text()).slice(0, 200)}`;
}

// ── update handling ──────────────────────────────────────────────────────────
const allowed = (env, id) => String(env.ALLOWED_USERS || "").split(/[,\s]+/).filter(Boolean).includes(String(id));

async function onCallback(cq, env) {
  const msg = cq.message || {};
  const chat = msg.chat && msg.chat.id, mid = msg.message_id;
  let toast;
  try {
    if (!chat || !allowed(env, cq.from && cq.from.id)) return;
    const s = await getSettings(env);
    const p = (cq.data || "").split("|");
    let page = null;

    switch (p[0]) {
      case "M": case "menu": page = pageMain(s); break;
      case "?": page = pageHelp(); break;
      case "N": page = pageHero(""); break;

      case "H": {                                   // H|cur|key
        let cur = p[1] || "", k = p[2] || "";
        if (k === "<") cur = cur.slice(0, -1);
        else if (/^\d$/.test(k) && cur.length < 3) cur += k;
        else if (k === "ok") {
          const h = num(cur);
          if (!(h >= 1 && h <= 999)) { toast = "Hero must be 1–999"; page = pageHero(cur); break; }
          page = pageSource(h, ""); break;
        }
        page = pageHero(cur); break;
      }
      case "S": {                                   // S|hero|cur|key
        const hero = num(p[1]); let cur = p[2] || "", k = p[3] || "";
        if (k === "<") cur = cur.slice(0, -1);
        else if (/^\d$/.test(k) && cur.length < 2) cur += k;
        else if (k === "ok") {
          const sk = num(cur);
          if (!(sk >= 1 && sk <= 99)) { toast = "Skin must be 1–99"; page = pageSource(hero, cur); break; }
          page = pageTargets(hero, sk, [], 1); break;
        }
        page = pageSource(hero, cur); break;
      }
      case "T": {                                   // T|hero|src|sel|page|key
        const hero = num(p[1]), src = num(p[2]);
        let sel = p[3] ? p[3].split(",").map(Number) : [];
        const pg = num(p[4]) || 1, k = p[5] || "-";
        if (k[0] === "t") {
          const n = parseInt(k.slice(1), 10);
          if (sel.includes(n)) sel = sel.filter((x) => x !== n);
          else if (sel.length >= MAX_TARGETS) toast = `Max ${MAX_TARGETS} skins`;
          else sel.push(n);
          sel.sort((a, c) => a - c);
        }
        page = pageTargets(hero, src, sel, pg); break;
      }
      case "R": {                                   // R|hero|src|sel
        const sel = (p[3] || "").split(",").filter(Boolean).map(Number);
        page = pageReview(s, num(p[1]), num(p[2]), sel); break;
      }
      case "G": {                                   // G|hero|src|sel  -> start the job
        const hero = num(p[1]), src = num(p[2]);
        const sel = (p[3] || "").split(",").filter(Boolean).map(Number);
        const bad = !(hero >= 1 && hero <= 999) || !(src >= 1 && src <= 99) || !sel.length || sel.length > MAX_TARGETS || !s.version;
        if (bad) { page = pageMain(s); toast = "Something is missing"; break; }
        const err = await dispatch(env, {
          hero: String(hero), source: String(src), targets: sel.join(","),
          chat: String(chat), message: String(mid), version: s.version, options: JSON.stringify(s.opts),
        });
        page = err
          ? { text: `❌ Could not start the job.\n<code>${esc(err)}</code>`, kb: [[b("🏠 Menu", "M")]] }
          : { text: `⏳ <b>Queued</b>\nHero ${hero}: skin ${src} → ${sel.join(", ")}\n\nThe job starts in about 30 seconds; this message will show progress.`, kb: [] };
        break;
      }
      case "O": {                                   // O|key  (or just "O")
        if (p[1] && OPTIONS[p[1]] !== undefined) { s.opts[p[1]] = !s.opts[p[1]]; await saveSettings(env, s); }
        page = pageSettings(s); break;
      }
      case "V": {                                   // V|cur|key
        let cur = (p[1] || "").replace(/[^0-9.]/g, ""), k = p[2] || "";
        if (k === "<") cur = cur.slice(0, -1);
        else if (/^[0-9.]$/.test(k) && cur.length < 12) cur += k;
        else if (k === "ok") {
          if (!/^\d+(\.\d+)*$/.test(cur)) { toast = "Use a format like 1250.1"; page = pageVersion(cur); break; }
          s.version = cur;
          if (!env.KV) toast = "Saved until the Worker restarts (add the KV binding to keep it)";
          await saveSettings(env, s);
          page = pageSettings(s); break;
        }
        page = pageVersion(cur); break;
      }
      default: break;                               // "noop" etc.
    }
    if (page) await edit(env, chat, mid, page);
  } finally {
    await tg(env, "answerCallbackQuery", { callback_query_id: cq.id, text: toast });
  }
}

async function onMessage(m, env) {
  const chat = m.chat && m.chat.id;
  if (!chat) return;
  if (!allowed(env, m.from && m.from.id)) {
    await tg(env, "sendMessage", { chat_id: chat, text: `Not authorised.\nYour Telegram ID is ${m.from && m.from.id}. Add it to ALLOWED_USERS.` });
    return;
  }
  await send(env, chat, pageMain(await getSettings(env)));   // any text opens the menu
}

export default {
  async fetch(req, env, ctx) {
    const url = new URL(req.url);

    if (url.pathname === "/setup") {                 // open once in a browser: /setup?key=WEBHOOK_SECRET
      if (url.searchParams.get("key") !== env.WEBHOOK_SECRET) return new Response("wrong key", { status: 403 });
      const hook = await tg(env, "setWebhook", {
        url: `${url.origin}/`, secret_token: env.WEBHOOK_SECRET,
        allowed_updates: ["message", "callback_query"], drop_pending_updates: true,
      });
      const cmds = await tg(env, "setMyCommands", { commands: [{ command: "menu", description: "Open the menu" }] });
      return new Response(JSON.stringify({ webhook: hook, commands: cmds, kv: !!env.KV }, null, 2));
    }

    if (req.method !== "POST") return new Response("ok");
    if (req.headers.get("X-Telegram-Bot-Api-Secret-Token") !== env.WEBHOOK_SECRET) return new Response("forbidden", { status: 403 });
    const upd = await req.json().catch(() => ({}));
    ctx.waitUntil((async () => {
      try {
        if (upd.callback_query) await onCallback(upd.callback_query, env);
        else if (upd.message) await onMessage(upd.message, env);
      } catch (e) { console.log("error", String(e)); }
    })());
    return new Response("ok");
  },
};
