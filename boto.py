#!/usr/bin/env python3
"""
urb4n_m3m0r1.py — a small Telegram front-end for the SonicBit seedbox API.

Env:
    TG_TOKEN        bot token (required)
    SONICBIT_KEY    SonicBit API key (required for anything but --probe)
    TG_ALLOWED_IDS  comma-separated numeric user ids (strongly recommended)
    HTTP_TIMEOUT    SonicBit request timeout in seconds (default 30)
    HTTP_RETRIES    attempts per SonicBit request (default 3)
    LOG_LEVEL       CRITICAL | ERROR | WARNING | INFO | DEBUG (default INFO)

  python3 urb4n_m3m0r1.py            # run the bot
  python3 urb4n_m3m0r1.py --probe    # dump reachability/shape info, no Telegram needed

Paths and verbs are guesses until `--probe` confirms them. Fix `BASE` and the
endpoint paths below before running against a real account.
"""

import argparse
import asyncio
import functools
import html
import logging
import math
import os
import re
import sys
import time
from typing import Any, Optional

import httpx
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.constants import ParseMode
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

# --------------------------------------------------------------------------- #
# config
# --------------------------------------------------------------------------- #

BASE = os.environ.get("SONICBIT_BASE", "https://sonicbit.example.invalid/api").rstrip("/")
TOKEN = os.environ.get("TG_TOKEN", "")
KEY = os.environ.get("SONICBIT_KEY", "")

_raw_ids = [x.strip() for x in os.environ.get("TG_ALLOWED_IDS", "").split(",")]
ALLOWED: set[int] = set()
for _x in _raw_ids:
    if not _x:
        continue
    try:
        ALLOWED.add(int(_x))
    except ValueError:
        print(f"TG_ALLOWED_IDS: skipping non-numeric entry {_x!r}", file=sys.stderr)

if not TOKEN:
    print("TG_TOKEN is not set", file=sys.stderr)
    sys.exit(2)

def _env_num(name: str, default: float, cast=float, minimum: float = 1) -> Any:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        val = cast(raw)
    except ValueError:
        print(f"{name}: ignoring non-numeric value {raw!r}", file=sys.stderr)
        return default
    if not math.isfinite(val) or val < minimum:
        print(f"{name}: ignoring out-of-range value {raw!r}", file=sys.stderr)
        return default
    return val


HTTP_TIMEOUT = _env_num("HTTP_TIMEOUT", 30.0)
TIMEOUT = httpx.Timeout(HTTP_TIMEOUT, connect=min(10.0, HTTP_TIMEOUT))
RETRIES = _env_num("HTTP_RETRIES", 3, cast=int)
BACKOFF = 0.8                  # seconds, multiplied by attempt number
MAX_TG_MSG = 3900              # out of Telegram's 4096, headroom for entities
MAX_UPLOAD = 5 * 1024 * 1024   # cap on .torrent file size
MAX_IDLEN = 48                 # callback_data budget: 2 + 48 < 64

_log_level = os.environ.get("LOG_LEVEL", "").strip().upper() or "INFO"
if _log_level not in ("CRITICAL", "ERROR", "WARNING", "INFO", "DEBUG"):
    print(f"LOG_LEVEL: unknown level {_log_level!r}, using INFO", file=sys.stderr)
    _log_level = "INFO"
logging.basicConfig(
    format="%(asctime)s %(levelname)-7s %(name)s %(message)s", level=_log_level
)
log = logging.getLogger("urb4n_m3m0r1")

# magnet: xt is not necessarily the first parameter, and both 40-hex and
# 32-char base32 btih forms exist. Search rather than anchor.
BTIH_RE = re.compile(r"xt=urn:btih:([A-Fa-f0-9]{40}|[A-Za-z2-7]{32})\b")
MAGNET_RE = re.compile(r"magnet:\?[^\s]{8,}")
TID_RE = re.compile(r"^[A-Za-z0-9_-]{1,48}$")

# --------------------------------------------------------------------------- #
# helpers
# --------------------------------------------------------------------------- #

def esc(s: Any) -> str:
    return html.escape(str(s), quote=False)


def human(n: Any) -> str:
    """Bytes → short human string. Non-numeric input passes through."""
    try:
        val = float(n)
    except (TypeError, ValueError):
        return "—" if n in (None, "") else esc(n)
    if math.isnan(val):
        return "—"
    if math.isinf(val):
        return "∞"
    if val < 0:
        return "-" + human(-val)
    if val < 1024:
        return f"{val:.0f} B"
    for unit in ("KB", "MB", "GB", "TB", "PB"):
        val /= 1024.0
        if val < 1024:
            return f"{val:.1f} {unit}"
    return f"{val:.1f} EB"


def chunks(text: str, limit: int = MAX_TG_MSG) -> list[str]:
    """Split on lines, never inside a surrogate pair."""
    out: list[str] = []
    buf = ""
    for line in text.splitlines(keepends=True):
        if len(buf) + len(line) > limit:
            if buf:
                out.append(buf)
                buf = ""
            while len(line) > limit:
                cut = limit
                if "\ud800" <= line[cut - 1] <= "\udbff" and cut < len(line):
                    cut -= 1
                out.append(line[:cut])
                line = line[cut:]
        buf += line
    if buf:
        out.append(buf)
    return out or ["(empty)"]


def advance(cur: Any, total: Any) -> int:
    """Percent done, tolerating '#', '1.5 GB', None."""
    try:
        c, t = float(cur), float(total)
    except (TypeError, ValueError):
        return 0
    if not t or t <= 0 or math.isnan(c) or math.isnan(t):
        return 0
    return max(0, min(100, round(100 * c / t)))


def size_of(t: dict) -> float:
    """Numeric size in bytes, 0 for missing/garbage values."""
    try:
        val = float(t.get("size") or 0)
    except (TypeError, ValueError):
        return 0.0
    return val if math.isfinite(val) and val > 0 else 0.0


def bar(pct: int, width: int = 12) -> str:
    filled = round(width * max(0, min(100, pct)) / 100)
    return "▓" * filled + "░" * (width - filled)


def finish_bar(pct: int) -> str:
    return "▰" * (1 if pct >= 100 else 0) or "▱"


def valid_tid(tid: Any) -> str:
    s = str(tid or "")
    return s if TID_RE.match(s) and len(s) <= MAX_IDLEN else ""


def guard(update: Update) -> Optional[int]:
    uid = update.effective_user.id if update.effective_user else None
    if ALLOWED and uid not in ALLOWED:
        return uid
    return None


def denied_note(uid: Optional[int]) -> str:
    return f"Not allowed (your id: <code>{esc(uid)}</code>)"


# --------------------------------------------------------------------------- #
# SonicBit client
# --------------------------------------------------------------------------- #

class SonicBitError(RuntimeError):
    pass


async def _api(client: httpx.AsyncClient, method: str, path: str, **kw) -> Any:
    """One API call with 429/5xx backoff. Returns parsed JSON."""
    url = f"{BASE}{path}"
    hdrs = {"Authorization": f"Bearer {KEY}", "Accept": "application/json"}
    last: Optional[Exception] = None

    for attempt in range(1, RETRIES + 1):
        try:
            r = await client.request(method, url, headers=hdrs, **kw)
        except httpx.HTTPError as e:
            last = e
            if attempt == RETRIES:
                raise SonicBitError(f"network: {e}") from e
            await asyncio.sleep(BACKOFF * attempt)
            continue

        if r.status_code in (429, 500, 502, 503, 504) and attempt < RETRIES:
            retry_after = r.headers.get("retry-after")
            wait = float(retry_after) if retry_after and retry_after.isdigit() else BACKOFF * attempt
            log.warning("%s %s -> %s, retrying in %.1fs", method, path, r.status_code, wait)
            await asyncio.sleep(wait)
            continue

        body = r.text[:400]
        if r.status_code >= 400:
            raise SonicBitError(f"HTTP {r.status_code}: {body[:120]}")

        if not body.strip():
            return None
        try:
            return r.json()
        except ValueError:
            raise SonicBitError(f"non-JSON reply: {body[:120]}")

    raise SonicBitError(f"network: {last}")


def make_client() -> httpx.AsyncClient:
    return httpx.AsyncClient(timeout=TIMEOUT, follow_redirects=True)


async def fetch_list(client: httpx.AsyncClient) -> list[dict]:
    data = await _api(client, "GET", "/torrents")
    if isinstance(data, list):
        return [t for t in data if isinstance(t, dict)]
    if isinstance(data, dict):
        for k in ("torrents", "data", "items", "list"):
            v = data.get(k)
            if isinstance(v, list):
                return [t for t in v if isinstance(t, dict)]
        return []
    raise SonicBitError(f"unexpected list payload: {type(data).__name__}")


def title_of(t: dict) -> str:
    return t.get("name") or t.get("title") or t.get("file") or valid_tid(t.get("id")) or "?"


def card(t: dict, idx: int) -> str:
    pct = advance(t.get("progress", t.get("downloaded", 0)), t.get("size", 0))
    bits = [
        f"<b>{idx}. {esc(title_of(t))}</b>",
        f"<code>{bar(pct)}</code> {pct}%",
        f"size <b>{human(t.get('size'))}</b> · ratio {esc(t.get('ratio', '—'))}",
    ]
    if t.get("status") or t.get("state"):
        bits.append(f"state <code>{esc(t.get('status') or t.get('state'))}</code>")
    if pct < 100:
        bits.append(f"↓ {human(t.get('downloaded'))} / ↑ {human(t.get('uploaded'))}")
    else:
        bits.append(f"seeding · ↑ {human(t.get('uploaded'))}")
    return "\n".join(bits)


def list_kb(rows: list[dict]) -> InlineKeyboardMarkup:
    kb = []
    for i, t in enumerate(rows, start=1):
        tid = valid_tid(t.get("id"))
        if tid:
            kb.append([
                InlineKeyboardButton(f"{i}. {title_of(t)[:28]}", callback_data=f"i:{tid}"),
                InlineKeyboardButton("✖", callback_data=f"r:{tid}"),
            ])
    kb.append([InlineKeyboardButton("⟳ refresh", callback_data="L")])
    return InlineKeyboardMarkup(kb)


# --------------------------------------------------------------------------- #
# views
# --------------------------------------------------------------------------- #

async def render_list(update: Update, ctx: ContextTypes.DEFAULT_TYPE, edit: bool) -> None:
    async with make_client() as client:
        try:
            rows = await fetch_list(client)
        except SonicBitError as e:
            text = f"⚠️ <b>list failed</b>\n<code>{esc(e)}</code>"
            kb = InlineKeyboardMarkup([[InlineKeyboardButton("⟳ retry", callback_data="L")]])
        else:
            if rows:
                total = sum(size_of(t) for t in rows)
                head = f"<b>{len(rows)} torrent(s)</b> · {human(total)}"
                text = head + "\n\n" + "\n\n".join(card(t, i) for i, t in enumerate(rows, 1))
                kb = list_kb(rows)
            else:
                text = "Nothing seeding. Send a magnet link or a .torrent file to add one."
                kb = InlineKeyboardMarkup([[InlineKeyboardButton("⟳ refresh", callback_data="L")]])

    msg = update.effective_message
    parts = chunks(text)
    if edit and len(parts) == 1:
        await msg.edit_text(text, parse_mode=ParseMode.HTML, reply_markup=kb,
                            disable_web_page_preview=True)
    else:
        # Too long for one message: a single edit would fail, so send fresh pages.
        last = len(parts) - 1
        for i, part in enumerate(parts):
            await msg.reply_text(part, parse_mode=ParseMode.HTML,
                                 reply_markup=kb if i == last else None,
                                 disable_web_page_preview=True)


async def show(update: Update, text: str, **kw) -> None:
    """Edit the bot's message when reached from a button, otherwise reply.

    Commands arrive on the user's own message, which the bot cannot edit.
    """
    if update.callback_query is not None:
        await update.effective_message.edit_text(text, **kw)
    else:
        await update.effective_message.reply_text(text, **kw)


async def render_info(update: Update, ctx: ContextTypes.DEFAULT_TYPE, tid: str) -> None:
    async with make_client() as client:
        try:
            t = await _api(client, "GET", f"/torrents/{tid}")
            if isinstance(t, dict) and isinstance(t.get("data"), dict):
                t = t["data"]
            if not isinstance(t, dict):
                raise SonicBitError("info payload is not an object")
        except SonicBitError as e:
            await show(
                update,
                f"⚠️ <b>info failed</b>\n<code>{esc(e)}</code>",
                parse_mode=ParseMode.HTML,
                reply_markup=InlineKeyboardMarkup(
                    [[InlineKeyboardButton("‹ back", callback_data="L")]]),
            )
            return

    text = card(t, 1)
    extra = []
    for k in ("hash", "magnet", "added", "created", "tracker"):
        if t.get(k):
            extra.append(f"{k} <code>{esc(t[k])[:120]}</code>")
    if extra:
        text += "\n\n" + "\n".join(extra)

    kb = InlineKeyboardMarkup([[
        InlineKeyboardButton("✖ remove", callback_data=f"r:{tid}"),
        InlineKeyboardButton("‹ back", callback_data="L"),
    ]])
    await show(
        update, text, parse_mode=ParseMode.HTML, reply_markup=kb, disable_web_page_preview=True
    )


async def render_remove_ask(update: Update, ctx: ContextTypes.DEFAULT_TYPE, tid: str) -> None:
    kb = InlineKeyboardMarkup([[
        InlineKeyboardButton("yes, remove", callback_data=f"R:{tid}"),
        InlineKeyboardButton("cancel", callback_data=f"i:{tid}"),
    ]])
    await show(
        update,
        f"Remove torrent <code>{esc(tid)}</code> and its files?",
        parse_mode=ParseMode.HTML, reply_markup=kb,
    )


async def render_remove_do(update: Update, ctx: ContextTypes.DEFAULT_TYPE, tid: str) -> None:
    ctx.user_data["last_remove"] = tid
    async with make_client() as client:
        try:
            await _api(client, "DELETE", f"/torrents/{tid}")
        except SonicBitError as e:
            await show(
                update,
                f"⚠️ <b>remove failed</b>\n<code>{esc(e)}</code>",
                parse_mode=ParseMode.HTML,
                reply_markup=InlineKeyboardMarkup(
                    [[InlineKeyboardButton("‹ back", callback_data="L")]]),
            )
            return
    await show(
        update,
        f"✅ removed <code>{esc(tid)}</code>",
        parse_mode=ParseMode.HTML,
        reply_markup=InlineKeyboardMarkup(
            [[InlineKeyboardButton("⟳ list", callback_data="L")]]),
    )


# --------------------------------------------------------------------------- #
# handlers
# --------------------------------------------------------------------------- #

def guarded(fn):
    @functools.wraps(fn)
    async def wrapper(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
        uid = guard(update)
        if uid is not None:
            msg = update.effective_message
            if msg:
                await msg.reply_text(denied_note(uid), parse_mode=ParseMode.HTML)
            return
        try:
            await fn(update, ctx)
        except Exception as e:      # noqa: BLE001 - last line of defence
            log.exception("handler %s failed", fn.__name__)
            note = f"⚠️ <code>{esc(e)}</code>"
            cq = update.callback_query
            if cq:
                try:
                    await cq.message.edit_text(note, parse_mode=ParseMode.HTML)
                except Exception:                              # noqa: BLE001
                    await cq.answer("failed", show_alert=False)
            else:
                msg = update.effective_message
                if msg:
                    await msg.reply_text(note, parse_mode=ParseMode.HTML)
    return wrapper


@guarded
async def cmd_start(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    text = (
        "<b>urb4n-m3m0r1</b>\n\n"
        "Send a <code>magnet:</code> link or a <code>.torrent</code> file to add it.\n"
        "/list — what is seeding\n"
        "/info &lt;id&gt; — one torrent\n"
        "/remove &lt;id&gt; — delete one\n"
        "/probe — check the API shape\n"
    )
    await update.effective_message.reply_text(
        text, parse_mode=ParseMode.HTML,
        reply_markup=InlineKeyboardMarkup(
            [[InlineKeyboardButton("⟳ list", callback_data="L")]]),
    )


@guarded
async def cmd_list(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    await render_list(update, ctx, edit=False)


@guarded
async def cmd_info(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    args = ctx.args
    tid = valid_tid(args[0]) if args else ""
    if not tid:
        await update.effective_message.reply_text("usage: /info <id>")
        return
    await render_info(update, ctx, tid)


@guarded
async def cmd_remove(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    args = ctx.args
    tid = valid_tid(args[0]) if args else ""
    if not tid:
        await update.effective_message.reply_text("usage: /remove <id>")
        return
    await render_remove_ask(update, ctx, tid)


@guarded
async def on_button(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    cq = update.callback_query
    await cq.answer()
    data = cq.data or ""
    verb, _, arg = data.partition(":")
    tid = valid_tid(arg)
    if data == "L":
        await render_list(update, ctx, edit=True)
    elif verb == "i" and tid:
        await render_info(update, ctx, tid)
    elif verb == "r" and tid:
        await render_remove_ask(update, ctx, tid)
    elif verb == "R" and tid:
        await render_remove_do(update, ctx, tid)
    else:
        await cq.answer("unknown action")


@guarded
async def on_magnet(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    text = (update.effective_message.text or "").strip()
    link = MAGNET_RE.search(text)
    m = BTIH_RE.search(link.group(0)) if link else None
    if not m:
        await update.effective_message.reply_text("no btih in that link")
        return
    magnet = link.group(0)
    note = await update.effective_message.reply_text(f"adding <code>{m.group(1)[:16]}…</code>",
                                                    parse_mode=ParseMode.HTML)
    async with make_client() as client:
        try:
            await _api(client, "POST", "/torrents", json={"magnet": magnet})
        except SonicBitError as e:
            await note.edit_text(f"⚠️ <b>add failed</b>\n<code>{esc(e)}</code>",
                                 parse_mode=ParseMode.HTML)
            return
    await note.edit_text("✅ magnet queued",
                         reply_markup=InlineKeyboardMarkup(
                             [[InlineKeyboardButton("⟳ list", callback_data="L")]]))


@guarded
async def on_document(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    doc = update.effective_message.document
    if not doc or not (doc.file_name or "").lower().endswith(".torrent"):
        return
    if doc.file_size and doc.file_size > MAX_UPLOAD:
        await update.effective_message.reply_text("file over 5 MB, send a magnet instead")
        return
    tg_file = await doc.get_file()
    blob = await tg_file.download_as_bytearray()
    note = await update.effective_message.reply_text("uploading…")
    async with make_client() as client:
        try:
            await _api(client, "POST", "/torrents",
                       files={"file": (doc.file_name, bytes(blob),
                                       "application/x-bittorrent")})
        except SonicBitError as e:
            await note.edit_text(f"⚠️ <b>upload failed</b>\n<code>{esc(e)}</code>",
                                 parse_mode=ParseMode.HTML)
            return
    await note.edit_text("✅ torrent queued",
                         reply_markup=InlineKeyboardMarkup(
                             [[InlineKeyboardButton("⟳ list", callback_data="L")]]))


# --------------------------------------------------------------------------- #
# probe / main
# --------------------------------------------------------------------------- #

async def probe() -> int:
    """Reachable-but-blind check: no Telegram token needed."""
    if not KEY:
        print("SONICBIT_KEY is not set", file=sys.stderr)
        return 2
    async with make_client() as client:
        for method, path in (("GET", "/torrents"), ("GET", "/me"), ("GET", "/account")):
            try:
                data = await _api(client, method, path)
            except SonicBitError as e:
                print(f"{method} {path:<14} ✗  {e}")
                continue
            shape = type(data).__name__
            if isinstance(data, dict):
                keys = ", ".join(list(data)[:8])
                print(f"{method} {path:<14} ✓  dict{{{keys}}}")
            elif isinstance(data, list):
                first = data[0] if data else None
                print(f"{method} {path:<14} ✓  list[{len(data)}]"
                      + (f" first={type(first).__name__}" if first is not None else ""))
            else:
                print(f"{method} {path:<14} ✓  {shape}")
            await asyncio.sleep(0.5)
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description="urb4n-m3m0r1 SonicBit bot")
    ap.add_argument("--probe", action="store_true", help="check API reachability and shape")
    ap.add_argument("-v", "--verbose", action="store_true", help="debug logging")
    args = ap.parse_args()

    if args.verbose:
        logging.getLogger().setLevel(logging.DEBUG)

    if args.probe:
        return asyncio.run(probe())

    if not KEY:
        print("SONICBIT_KEY is not set", file=sys.stderr)
        return 2
    if not ALLOWED:
        log.warning("TG_ALLOWED_IDS empty — anyone who finds the bot gets access")

    app = Application.builder().token(TOKEN).build()
    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CommandHandler("list", cmd_list))
    app.add_handler(CommandHandler("info", cmd_info))
    app.add_handler(CommandHandler("remove", cmd_remove))
    app.add_handler(CommandHandler("probe", on_probe))
    app.add_handler(CallbackQueryHandler(on_button))
    app.add_handler(MessageHandler(filters.TEXT & filters.Regex(MAGNET_RE), on_magnet))
    app.add_handler(MessageHandler(filters.Document.FileExtension("torrent"), on_document))

    log.info("polling as %s", BASE)
    app.run_polling(allowed_updates=Update.ALL_TYPES, drop_pending_updates=True)
    return 0


@guarded
async def on_probe(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    note = await update.effective_message.reply_text("probing…")
    rc = await probe()
    await note.edit_text("probe done, see bot log" if rc == 0 else "probe failed, see bot log")


if __name__ == "__main__":
    raise SystemExit(main())
