"""LOLSOFT Web — FastAPI backend"""
from __future__ import annotations

import asyncio
import io
import json
import os
import re
import sqlite3
import threading
import time
import urllib.parse
import zipfile
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

_KYIV_TZ = ZoneInfo("Europe/Kyiv")
from pathlib import Path
from typing import Any

import requests
from apscheduler.schedulers.background import BackgroundScheduler
from fastapi import FastAPI, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

# ─── Paths ────────────────────────────────────────────────────────────────────
BASE_DIR    = Path(__file__).parent
STATIC_DIR  = BASE_DIR / "static"
# If /data is mounted (Render Persistent Disk), store mutable files there
_DATA_DIR   = Path(os.environ.get("DATA_DIR", str(BASE_DIR)))
CONFIG_PATH = _DATA_DIR / "lolsoft_config.json"
DB_PATH     = _DATA_DIR / "lolsoft_stats.db"

MY_PROFILE_ID = "9542364"
API_BASE      = "https://prod-api.lzt.market"

# ─── Config ───────────────────────────────────────────────────────────────────

def load_config() -> dict:
    # 1. try CONFIG_JSON env var (persists across Render redeploys)
    env_json = os.environ.get("CONFIG_JSON", "")
    env_cfg: dict = {}
    if env_json:
        try:
            env_cfg = json.loads(env_json)
        except Exception:
            pass

    # 2. try local file (written by save_config during session)
    file_cfg: dict = {}
    try:
        file_cfg = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    except Exception:
        pass

    # prefer file if it has markets (user saved during this session),
    # otherwise fall back to env var, otherwise defaults
    if file_cfg.get("markets"):
        cfg = file_cfg
    elif env_cfg:
        cfg = env_cfg
    else:
        cfg = file_cfg or {"token": "", "autorefresh": False,
                           "autobump": False, "markets": []}

    if not cfg.get("token"):
        cfg["token"] = os.environ.get("LOLZ_TOKEN", "")
    return cfg

def save_config(cfg: dict):
    try:
        CONFIG_PATH.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception:
        pass

# ─── API helpers ──────────────────────────────────────────────────────────────

def _headers(token: str) -> dict:
    return {"Authorization": f"Bearer {token.strip()}",
            "Accept": "application/json", "User-Agent": "LOLSOFT/2.0"}

def url_to_api(url: str) -> str:
    p = urllib.parse.urlsplit(url)
    return API_BASE + p.path + ("?" + p.query if p.query else "")

def fmt_time(ts) -> str:
    if not ts:
        return "—"
    try:
        return datetime.fromtimestamp(int(ts), tz=_KYIV_TZ).strftime("%d.%m %H:%M")
    except Exception:
        return "—"

def fetch_listings(market_url: str, token: str, count: int) -> list[dict]:
    resp = requests.get(url_to_api(market_url), headers=_headers(token), timeout=20)
    if resp.status_code == 401:
        raise RuntimeError("Невірний токен (401)")
    resp.raise_for_status()
    parsed = []
    for it in resp.json().get("items", [])[:count]:
        item_id     = str(it.get("item_id", ""))
        title       = it.get("title") or it.get("title_en") or f"#{item_id}"
        price       = it.get("price", "?")
        currency    = it.get("price_currency", "") or it.get("currency", "")
        seller      = it.get("seller") or {}
        seller_id   = str(seller.get("user_id", ""))
        seller_name = seller.get("username", "?")
        state       = it.get("item_state", "")
        bumped_at   = (it.get("refreshed_date") or it.get("bumped_at") or it.get("up_timestamp")
                       or it.get("refreshed_at") or it.get("updated_at"))
        parsed.append({
            "id": item_id, "title": title,
            "link": f"https://lzt.market/{item_id}/",
            "seller": seller_name, "seller_id": seller_id,
            "price": f"{price} {currency}".strip(),
            "is_mine": seller_id == MY_PROFILE_ID,
            "is_pinned": bool(it.get("is_sticky") or it.get("sticky")),
            "is_closed": state in ("sold", "closed", "deleted"),
            "bumped_at": bumped_at,
        })
    return parsed

_tag_id_map: dict[str, int] = {}

def fetch_my_tags(token: str) -> list[str]:
    global _tag_id_map
    resp = requests.get(f"{API_BASE}/me", headers=_headers(token), timeout=20)
    resp.raise_for_status()
    data = resp.json()
    tags = []
    user = data.get("user") or data
    for t in (user.get("tags") or []):
        if isinstance(t, dict):
            title  = (t.get("title") or t.get("name") or "").strip()
            tag_id = t.get("tag_id") or t.get("id")
            if title:
                tags.append(title)
                if tag_id is not None:
                    _tag_id_map[title] = int(tag_id)
        elif isinstance(t, str) and t.strip():
            tags.append(t.strip())
    return sorted(set(tags))

def fetch_tag_items_sorted(token: str, tag_id: int, max_pages: int = 20, strict: bool = False) -> list[dict]:
    """Fetch active items for a tag sorted by oldest bump first (pdate_to_up).
    strict: raise on any error instead of returning a partial list (when the full list must be exact)."""
    result, page = [], 1
    while page <= max_pages:
        resp = requests.get(
            f"{API_BASE}/user/{MY_PROFILE_ID}/items",
            params={"show": "active", "order_by": "pdate_to_up",
                    "tag_id[]": tag_id, "page": page},
            headers=_headers(token), timeout=30)
        if resp.status_code == 429:
            raise requests.HTTPError("429 rate limit on item fetch")
        if resp.status_code != 200:
            if strict:
                raise requests.HTTPError(f"[{resp.status_code}] {resp.text[:100]} (сторінка {page})")
            break
        items = resp.json().get("items", [])
        if not items:
            break
        result.extend(items)
        page += 1
    return result

_tag_items_cache: dict[str, list[dict]] = {}
_cache_loaded_at: str = ""

# Per-market locks are used (self._bump_lock); no global serialization needed
# Global semaphore: max 3 concurrent LOLZ bump API calls across all markets
_bump_api_sem  = threading.Semaphore(3)
_market_queue  = threading.Semaphore(1)   # only 1 market bumps at a time

def items_for_tag(tag: str) -> list[dict]:
    return list(_tag_items_cache.get(tag.strip(), []))

def _do_stick_request(token: str, item_id: str, method: str) -> tuple[bool, str]:
    """method: 'POST' for stick, 'DELETE' for unstick. Retries once on 429."""
    ok_codes = (200, 201) if method == "POST" else (200, 204)
    for attempt in range(2):
        try:
            fn = requests.post if method == "POST" else requests.delete
            resp = fn(f"{API_BASE}/{item_id}/stick", headers=_headers(token), timeout=15)
            if resp.status_code in ok_codes:
                return True, ""
            if resp.status_code == 429 and attempt == 0:
                time.sleep(2)
                continue
            try:
                msg = resp.json().get("message") or resp.json().get("error") or ""
            except Exception:
                msg = resp.text[:80]
            return False, f"[{resp.status_code}] {msg[:80]}"
        except Exception as e:
            return False, str(e)[:80]
    return False, "[429] rate limit"

def stick_item(token: str, item_id: str) -> tuple[bool, str]:
    return _do_stick_request(token, item_id, "POST")

def unstick_item(token: str, item_id: str) -> tuple[bool, str]:
    return _do_stick_request(token, item_id, "DELETE")

def _is_pinned(it: dict) -> bool:
    return bool(it.get("is_sticky") or it.get("sticky") or it.get("is_pinned"))

def _item_tag_names(it: dict) -> list[str]:
    """Names of the user's own tags on a lot (LOLZ gives tags as a dict or list of objects / ids)."""
    id_to_name = {v: k for k, v in _tag_id_map.items()}
    raw = it.get("tags") or {}
    names = []
    for t in (raw.values() if isinstance(raw, dict) else raw):
        tid = (t.get("tag_id") or t.get("id")) if isinstance(t, dict) else t
        name = id_to_name.get(tid) if isinstance(tid, int) else None
        if name and name not in names:
            names.append(name)
    return names

def _bump_ts(it: dict) -> float:
    return it.get("refreshed_date") or it.get("bumped_at") or it.get("up_timestamp") or 0

def _update_cached_item(tag: str, item_id: str, **fields) -> bool:
    for c in _tag_items_cache.get(tag.strip(), []):
        if str(c.get("item_id", "")) == item_id:
            c.update(fields)
            return True
    return False

def _set_cached_pin(tag: str, item_id: str, pinned: bool, item: dict | None = None):
    pin = {"is_sticky": pinned, "is_pinned": pinned, "sticky": pinned}
    if not _update_cached_item(tag, item_id, **pin) and item is not None and tag.strip() in _tag_items_cache:
        _tag_items_cache[tag.strip()].append({**item, **pin})

def _replace_tag_cache(tag: str, fresh_items: list[dict]):
    """Make a tag's cache exactly the tag's full live list: sold/deleted lots (and their pins) drop out.
    Lots already cached keep their object (shared with other tags), updated with live pin state."""
    known = {str(x.get("item_id", "")): x for lst in _tag_items_cache.values() for x in lst}
    out = []
    for it in fresh_items:
        obj = known.get(str(it.get("item_id", "")))
        if obj is None:
            obj = it
        else:
            ts = max(_bump_ts(obj), _bump_ts(it))
            obj.update(it)
            obj["refreshed_date"] = ts
        p = _is_pinned(it)
        obj.update(is_sticky=p, is_pinned=p, sticky=p)
        out.append(obj)
    _tag_items_cache[tag.strip()] = out

def _drop_from_cache(item_ids: set[str]):
    """Remove sold/deleted lots from every tag's cache, so their pins stop counting."""
    if not item_ids:
        return
    for tag, lst in list(_tag_items_cache.items()):
        if any(str(x.get("item_id", "")) in item_ids for x in lst):
            _tag_items_cache[tag] = [x for x in lst if str(x.get("item_id", "")) not in item_ids]

def _lot_gone_or_unpinned(token: str, item_id: str) -> tuple[bool, bool]:
    """Live check of one lot after LOLZ refused to unpin it → (slot_is_free, lot_still_active)."""
    try:
        resp = requests.get(f"{API_BASE}/{item_id}", headers=_headers(token), timeout=20)
    except requests.RequestException:
        return False, True
    if resp.status_code == 404:
        return True, False
    if resp.status_code != 200:
        return False, True
    data = resp.json()
    it = data.get("item") if isinstance(data.get("item"), dict) else data
    active = it.get("item_state", "active") == "active"
    return (not active or not _is_pinned(it)), active

# Global API limit pause: when LOLZ returns "ліміт", all markets pause until this time
_api_limit_until: float = 0.0
API_LIMIT_PAUSE_SEC = 120  # 2 minutes

def bump_item(token: str, item_id: str) -> tuple[bool, str]:
    try:
        resp = requests.post(f"{API_BASE}/{item_id}/bump",
                             headers=_headers(token), timeout=15)
        if resp.status_code in (200, 201):
            return True, ""
        try:
            body = resp.json()
            msg  = body.get("message") or body.get("error") or ""
        except Exception:
            msg = resp.text[:100]
        code = resp.status_code
        ml   = msg.lower()
        raw  = f"[{code}] {msg[:80]}"
        # temporary per-minute rate limit: 429 or flood/wait messages
        if code == 429 or any(x in ml for x in ("flood","wait","подожд","зачекайте","too many")):
            return False, f"ratelimit: {raw}"
        # daily bump limit exhausted: any "лимит/limit" text that is NOT a rate limit
        if "лимит" in ml or "limit" in ml:
            return False, f"ліміт: {raw}"
        if code == 404 or any(x in ml for x in ("not found","deleted","sold")):
            return False, f"продано/видалено: {raw}"
        if code == 403:
            return False, f"заборонено: {raw}"
        return False, raw
    except Exception as e:
        return False, str(e)[:80]

# ─── SQLite ───────────────────────────────────────────────────────────────────

def db_conn() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH, timeout=30)
    conn.execute("PRAGMA journal_mode=WAL")  # readers don't wait for the sales sync's writes
    conn.execute("""CREATE TABLE IF NOT EXISTS bumps (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        market_name TEXT, tag TEXT,
        item_id TEXT, item_title TEXT,
        success INTEGER DEFAULT 0, reason TEXT,
        logged_at TEXT
    )""")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_logged ON bumps(logged_at)")
    # tags: JSON list of the lot's tag names; NULL = not resolved yet
    conn.execute("""CREATE TABLE IF NOT EXISTS sales (
        op_id TEXT PRIMARY KEY, item_id TEXT, title TEXT, tags TEXT,
        amount REAL, sold_ts INTEGER, sold_day TEXT
    )""")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_sales_day ON sales(sold_day)")
    # amount = RUB (incoming_sum); amount_usd = LOLZ's own USD value (convertedIncomingSum), NULL if not given
    if "amount_usd" not in {r[1] for r in conn.execute("PRAGMA table_info(sales)")}:
        conn.execute("ALTER TABLE sales ADD COLUMN amount_usd REAL")
    conn.commit()
    return conn

def record_bump(market_name: str, tag: str, item_id: str,
                item_title: str, success: bool, reason: str):
    # stats only: a DB hiccup must never abort the bump/pin flow
    try:
        conn = db_conn()
        try:
            conn.execute(
                "INSERT INTO bumps (market_name,tag,item_id,item_title,success,reason,logged_at)"
                " VALUES (?,?,?,?,?,?,?)",
                (market_name, tag, item_id, item_title, int(success), reason,
                 datetime.now(_KYIV_TZ).isoformat(timespec="seconds"))
            )
            conn.commit()
        finally:
            conn.close()
    except sqlite3.Error as e:
        broadcaster.emit(f"⚠ [{market_name}] статистику бампу не записано: {e}", "warn")

def today_iso() -> str:
    return datetime.now(_KYIV_TZ).replace(hour=0,minute=0,second=0,microsecond=0).isoformat()

def stat_summary() -> dict:
    conn = db_conn()
    t = today_iso()
    total_all    = conn.execute("SELECT COUNT(*) FROM bumps").fetchone()[0]
    total_today  = conn.execute("SELECT COUNT(*) FROM bumps WHERE logged_at>=?", (t,)).fetchone()[0]
    ok_today     = conn.execute("SELECT COUNT(*) FROM bumps WHERE success=1 AND logged_at>=?", (t,)).fetchone()[0]
    fail_today   = conn.execute("SELECT COUNT(*) FROM bumps WHERE success=0 AND logged_at>=?", (t,)).fetchone()[0]
    # last 48 hourly buckets for chart
    chart = conn.execute(
        "SELECT strftime('%Y-%m-%dT%H:00', logged_at) AS h,"
        " SUM(success), SUM(1-success) FROM bumps"
        " WHERE logged_at >= date('now','localtime')"
        " GROUP BY h ORDER BY h"
    ).fetchall()
    conn.close()
    return dict(total_all=total_all, total_today=total_today,
                ok_today=ok_today, fail_today=fail_today,
                chart=[{"hour": r[0], "ok": r[1] or 0, "fail": r[2] or 0} for r in chart])


def default_market(name="Новий ринок") -> dict:
    return {
        "name": name, "url": "", "tags": [],
        "count": 10, "top_n": 1,
        "refresh_interval": 60, "bump_interval": 60,
        "enabled": True, "work_from": "", "work_to": "",
        "max_bumps_per_day": 0,
    }

# ─── WebSocket log broadcaster ────────────────────────────────────────────────

class LogBroadcaster:
    def __init__(self):
        self._clients: list[WebSocket] = []
        self._lock = asyncio.Lock()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._log: list[dict] = []

    def set_loop(self, loop):
        self._loop = loop

    async def connect(self, ws: WebSocket):
        await ws.accept()
        async with self._lock:
            self._clients.append(ws)
        # replay last 50 messages
        for msg in self._log[-50:]:
            try:
                await ws.send_json(msg)
            except Exception:
                pass

    async def disconnect(self, ws: WebSocket):
        async with self._lock:
            try:
                self._clients.remove(ws)
            except ValueError:
                pass

    # ANSI colour codes for Render log viewer
    _ANSI = {
        "ok":    "\033[32m",   # green
        "error": "\033[31m",   # red
        "warn":  "\033[33m",   # yellow
        "info":  "\033[36m",   # cyan
    }
    _RESET = "\033[0m"

    def emit(self, text: str, level: str = "info"):
        msg = {"text": text, "level": level,
               "time": datetime.now(_KYIV_TZ).strftime("%H:%M:%S")}
        self._log = (self._log + [msg])[-200:]
        # Print to stdout for Render logs — skip noise (same filter as UI console)
        _noise = ("— ліміт, кулдаун", "не вдалось підняти", "⏰", "🔄")
        if not any(n in text for n in _noise):
            colour = self._ANSI.get(level, "")
            print(f"{colour}[{msg['time']}] {text}{self._RESET}", flush=True)
        if self._loop and self._loop.is_running():
            asyncio.run_coroutine_threadsafe(self._broadcast(msg), self._loop)

    async def _broadcast(self, msg: dict):
        async with self._lock:
            dead = []
            for ws in self._clients:
                try:
                    await ws.send_json(msg)
                except Exception:
                    dead.append(ws)
            for ws in dead:
                try:
                    self._clients.remove(ws)
                except ValueError:
                    pass

broadcaster = LogBroadcaster()

# ─── Per-market bump engine ───────────────────────────────────────────────────

class MarketEngine:
    """Runs refresh + bump for one market in background threads via APScheduler."""

    ITEM_COOLDOWN_SEC = 3600  # 1 hour cooldown after failed bump
    EMPTY_TAG_PAUSE_SEC = 600  # tag with no lots: re-check in 10 min
    PIN_BLOCK_SEC = 3600       # lot LOLZ refused to (un)pin: retry after 1h

    def __init__(self, cfg: dict, token_fn):
        self.cfg          = cfg
        self.token_fn     = token_fn  # callable → str
        self._cooldowns:     dict[str, float] = {}   # item_id → expires_at
        self._cooldown_tags: dict[str, str]   = {}   # item_id → tag_name
        self._tag_pauses:    dict[str, float] = {}   # tag_name → pause_until (whole-tag cooldown)
        self._unstick_blocked: dict[str, float] = {}  # item_id → until; LOLZ refused unstick (403)
        self._stick_blocked:   dict[str, float] = {}  # item_id → until; LOLZ refused stick (403)
        self._stick_lock = threading.Lock()      # serialize stick/unstick operations per market
        self._bump_lock = threading.Lock()       # prevent concurrent bump_tick runs
        self._manual_lock = threading.Lock()     # prevent duplicate manual bumps
        self._current_tag_idx: int = 0           # which tag we're currently bumping
        self._tag_bump_count:  int = 0           # bumps done on current tag so far

    def get_token(self) -> str:
        return self.token_fn()

    def dry_run_tick(self):
        """Fetch items per tag and log last-bump time without calling bump API."""
        token = self.get_token()
        if not token:
            return
        name = self.cfg.get("name", "?")
        active_tags = [
            (t.get("tag", "").strip(), max(1, t.get("count", 1)))
            for t in self.cfg.get("tags", [])
            if t.get("tag", "").strip()
        ]
        if not active_tags:
            broadcaster.emit(f"🧪 [{name}] немає тегів", "warn")
            return
        now = time.time()
        broadcaster.emit(f"🧪 [{name}] сухий прогін — {len(active_tags)} тегів", "info")
        for tag, bumps_needed in active_tags:
            tag_id = _tag_id_map.get(tag)
            if not tag_id:
                broadcaster.emit(f"🧪 [{name}][{tag}] tag_id не знайдено", "warn")
                continue
            try:
                items = fetch_tag_items_sorted(token, tag_id)
            except Exception as e:
                broadcaster.emit(f"🧪 [{name}][{tag}] помилка: {e}", "warn")
                continue
            if not items:
                broadcaster.emit(f"🧪 [{name}][{tag}] 0 лотів", "warn")
                continue
            for idx, it in enumerate(items[:bumps_needed + 2]):
                iid   = str(it.get("item_id", ""))
                title = it.get("title") or it.get("title_en") or f"#{iid}"
                pdate = it.get("refreshed_date") or it.get("pdate") or it.get("up_timestamp") or it.get("bumped_at") or 0
                lot_link = f"[{title}](https://lzt.market/{iid}/)"
                if pdate:
                    secs_ago = int(now - pdate)
                    if secs_ago < 3600:
                        ago = f"{secs_ago // 60}хв тому"
                    elif secs_ago < 86400:
                        h = secs_ago // 3600
                        m = (secs_ago % 3600) // 60
                        ago = f"{h}год {m}хв тому"
                    else:
                        d = secs_ago // 86400
                        h = (secs_ago % 86400) // 3600
                        ago = f"{d}д {h}год тому"
                    ready = "✅ вільний" if secs_ago >= self.ITEM_COOLDOWN_SEC else f"🔒 ще {(self.ITEM_COOLDOWN_SEC - secs_ago)//60}хв"
                else:
                    ago = "невідомо"
                    ready = "?"
                broadcaster.emit(f"🧪 [{name}][{tag}] #{idx+1} {lot_link} — {ago} | {ready}", "info")

    def _is_active_hours(self) -> bool:
        name = self.cfg.get("name", "?")
        ignore = self.cfg.get("ignore_hours", False)
        work_from = self.cfg.get("work_from", "")
        work_to   = self.cfg.get("work_to", "")
        if ignore:
            return True
        if not work_from or not work_to:
            return True
        try:
            now = datetime.now(_KYIV_TZ).strftime("%H:%M")
            result = work_from <= now <= work_to
            return result
        except Exception as e:
            broadcaster.emit(f"⚠ [{name}] _is_active_hours помилка: {e}", "warn")
            return True


    def refresh_tick(self):
        if not self.cfg.get("enabled", True):
            return
        if not self._is_active_hours():
            return
        token = self.get_token()
        if not token:
            return
        name  = self.cfg.get("name", "?")
        url   = self.cfg.get("url", "")
        count = self.cfg.get("count", 10)
        try:
            listings = fetch_listings(url, token, count)
            broadcaster.emit(f"🔄 [{name}] оновлено {len(listings)} лотів", "info")
        except Exception as e:
            if "429" not in str(e):
                broadcaster.emit(f"⚠ [{name}] refresh: {e}", "warn")

    def bump_tick(self, manual: bool = False):
        # per-market lock: skip tick if this market is already running
        if manual:
            acquired = self._bump_lock.acquire(blocking=True, timeout=60)
        else:
            acquired = self._bump_lock.acquire(blocking=False)
        if not acquired:
            return
        try:
            # global queue: only 1 market runs at a time — no overlapping API calls
            with _market_queue:
                self._bump_tick_inner(manual=manual)
        finally:
            self._bump_lock.release()

    def _bump_tick_inner(self, manual: bool = False):
        global _api_limit_until
        if not self.cfg.get("enabled", True):
            return
        # always purge expired cooldowns regardless of working hours
        _now = time.time()
        expired = [k for k, v in list(self._cooldowns.items()) if v <= _now]
        for k in expired:
            del self._cooldowns[k]
            self._cooldown_tags.pop(k, None)
        # global API limit pause — all markets wait until limit resets
        if _api_limit_until > _now and not manual:
            secs_left = int(_api_limit_until - _now)
            name = self.cfg.get("name", "?")
            broadcaster.emit(f"⏳ [{name}] пауза ліміту — ще {secs_left//60}хв {secs_left%60}с", "warn")
            return
        if not self._is_active_hours() and not manual:
            name     = self.cfg.get("name","?")
            work_from = self.cfg.get("work_from","")
            now_dt   = datetime.now(_KYIV_TZ)
            if work_from:
                wf_h, wf_m = int(work_from[:2]), int(work_from[3:])
                next_start = now_dt.replace(hour=wf_h, minute=wf_m, second=0, microsecond=0)
                if next_start <= now_dt:
                    next_start += timedelta(days=1)
                diff = int((next_start - now_dt).total_seconds())
                h, rem = divmod(diff, 3600)
                m = rem // 60
                till = f"через {h}г {m}хв" if h else f"через {m}хв"
                broadcaster.emit(f"⏰ [{name}] поза робочим часом — наступний бамп о {work_from} ({till})", "info")
            else:
                broadcaster.emit(f"⏰ [{name}] поза робочим часом — пропуск", "info")
            return

        token = self.get_token()
        if not token:
            return
        name  = self.cfg.get("name", "?")
        url   = self.cfg.get("url", "")
        top_n = self.cfg.get("top_n", 1)

        # Build active tag list: [{tag, count}, ...]
        tag_cfgs = [t for t in self.cfg.get("tags", []) if t.get("tag", "").strip()]
        if not tag_cfgs:
            broadcaster.emit(f"⚠ [{name}] немає тегів", "warn")
            return

        now = time.time()
        num_tags = len(tag_cfgs)
        start = self._current_tag_idx % num_tags
        top_cache: list = []

        def top_ids():
            if not top_cache:
                try:
                    listings = fetch_listings(url, token, top_n)
                    top_cache.append({lot["id"] for lot in listings[:top_n]})
                except Exception as e:
                    if "429" not in str(e):
                        broadcaster.emit(f"⚠ [{name}] top-N перевірка: {e}", "warn")
                    top_cache.append(None)
            return top_cache[0]

        # 1 bump per tick: walk tags from the current one; paused / empty / all-on-cooldown tags are skipped
        for attempt in range(num_tags):
            idx    = (start + attempt) % num_tags
            tcfg   = tag_cfgs[idx]
            tag    = tcfg.get("tag", "").strip()
            tag_id = _tag_id_map.get(tag)
            if not tag_id:
                broadcaster.emit(f"⚠ [{name}][{tag}] tag_id не знайдено — наступний тег", "warn")
                continue
            if self._tag_pauses.get(tag, 0) > now:
                continue
            if idx != self._current_tag_idx:
                self._current_tag_idx = idx
                self._tag_bump_count  = 0
            if not self._bump_in_tag(token, name, tag, tag_id, max(1, tcfg.get("count", 1)), num_tags,
                                     manual, now, top_ids if (url and top_n > 0) else None):
                return

        soonest = min((p for p in (self._tag_pauses.get(t.get("tag", "").strip(), 0) for t in tag_cfgs)
                       if p > now), default=0)
        if soonest:
            broadcaster.emit(f"⏳ [{name}] всі теги на паузі — найближчий через {int((soonest - now) // 60)}хв", "warn")

    def _bump_in_tag(self, token: str, name: str, tag: str, tag_id: int, bumps_quota: int,
                     num_tags: int, manual: bool, now: float, top_ids) -> bool:
        """Bump one lot of `tag`. Returns True when the tag had nothing to bump and the next tag should be tried."""
        global _api_limit_until
        if top_ids:
            ids = top_ids()
            if ids and ids & {str(it.get("item_id", "")) for it in items_for_tag(tag)}:
                broadcaster.emit(f"✅ [{name}][{tag}] вже в топ-{self.cfg.get('top_n', 1)}, пропуск", "ok")
                return False

        # only the first page is needed: list is sorted oldest-bumped first
        try:
            sorted_items = fetch_tag_items_sorted(token, tag_id, max_pages=1)
        except Exception as e:
            broadcaster.emit(f"⚠ [{name}][{tag}] отримання лотів: {e}", "warn")
            return False

        if not sorted_items:
            self._tag_pauses[tag] = now + self.EMPTY_TAG_PAUSE_SEC
            broadcaster.emit(
                f"⚠ [{name}][{tag}] лоти не знайдено — тег пропущено на {self.EMPTY_TAG_PAUSE_SEC // 60}хв", "warn")
            return True

        earliest = 0.0
        for it in sorted_items:
            iid   = str(it.get("item_id", ""))
            title = it.get("title") or it.get("title_en") or f"#{iid}"
            lot_link = f"[{title}](https://lzt.market/{iid}/)"

            pdate = it.get("refreshed_date") or it.get("pdate") or it.get("up_timestamp") or it.get("bumped_at") or 0

            # in-memory cooldown (bumped or failed this session)
            cd = self._cooldowns.get(iid, 0)
            if cd > now:
                earliest = min(earliest, cd) if earliest else cd
                continue

            # bumped < 1h ago → this and every fresher lot after it isn't ready
            if pdate and (now - pdate) < self.ITEM_COOLDOWN_SEC:
                ready_at = pdate + self.ITEM_COOLDOWN_SEC
                self._cooldowns[iid] = ready_at
                self._cooldown_tags[iid] = tag
                earliest = min(earliest, ready_at) if earliest else ready_at
                break

            # --- bump exactly 1 item ---
            with _bump_api_sem:
                if _api_limit_until > time.time() and not manual:
                    return False
                time.sleep(0.3)
                ok, reason = bump_item(token, iid)

            if ok:
                self._cooldowns[iid] = now + self.ITEM_COOLDOWN_SEC
                self._cooldown_tags[iid] = tag
                self._tag_bump_count += 1
                broadcaster.emit(
                    f"✅ [{name}][{tag}] {lot_link}  (тег {self._tag_bump_count}/{bumps_quota})", "ok"
                )
                record_bump(name, tag, iid, title, True, "")
                it["refreshed_date"] = int(time.time())
                _update_cached_item(tag, iid, refreshed_date=it["refreshed_date"])
                self._auto_stick_after_bump(token, name, tag, iid, it)
                # rotate to next tag after quota
                if self._tag_bump_count >= bumps_quota:
                    self._current_tag_idx = (self._current_tag_idx + 1) % num_tags
                    self._tag_bump_count  = 0

            elif reason.startswith("продано/видалено"):
                self._cooldowns[iid] = now + self.ITEM_COOLDOWN_SEC
                self._cooldown_tags[iid] = tag
                record_bump(name, tag, iid, title, False, reason)
                broadcaster.emit(f"🗑 [{name}][{tag}] {lot_link} — не знайдено", "warn")

            elif reason.startswith("ліміт") or reason.startswith("заборонено"):
                # daily bump limit exhausted → global pause all markets
                record_bump(name, tag, iid, title, False, reason)
                _api_limit_until = now + API_LIMIT_PAUSE_SEC
                mins = API_LIMIT_PAUSE_SEC // 60
                broadcaster.emit(f"🚫 [{name}][{tag}] {lot_link} — ліміт підняттів, пауза всіх ринків на {mins}хв", "warn")

            elif reason.startswith("ratelimit"):
                broadcaster.emit(f"⏱ [{name}][{tag}] rate limit LOLZ — пауза 30с", "warn")
                time.sleep(30)

            elif reason.startswith("кулдаун"):
                if pdate and pdate > 0:
                    remaining = max(60, self.ITEM_COOLDOWN_SEC - (now - pdate))
                else:
                    remaining = self.ITEM_COOLDOWN_SEC
                self._tag_pauses[tag] = now + remaining
                self._cooldowns[iid]  = now + remaining
                self._cooldown_tags[iid] = tag
                mins_left = remaining // 60
                broadcaster.emit(f"⏳ [{name}][{tag}] {lot_link} — кулдаун LOLZ, пауза тегу {mins_left}хв", "warn")

            else:
                broadcaster.emit(f"⛔ [{name}][{tag}] {lot_link} — {reason}", "error")
                record_bump(name, tag, iid, title, False, reason)
                if any(reason.startswith(f"[{c}]") for c in ("500","502","503","504")):
                    return False
                self._cooldowns[iid] = now + self.ITEM_COOLDOWN_SEC
                self._cooldown_tags[iid] = tag

            return False  # 1 bump attempt per tick

        until = earliest or (now + self.EMPTY_TAG_PAUSE_SEC)
        self._tag_pauses[tag] = until
        broadcaster.emit(
            f"⏳ [{name}][{tag}] всі лоти на кд — пауза тегу {max(1, int((until - now) // 60))}хв, далі наступний тег",
            "warn")
        return True

    def _auto_stick_after_bump(self, token: str, name: str, tag: str, iid: str, it: dict):
        """After a successful bump, pin the bumped item and rotate oldest pinned out."""
        cfg = load_config()
        target = cfg.get("tag_sticky", {}).get(tag, 0)
        if target <= 0:
            return

        with self._stick_lock:
            self._auto_stick_locked(token, name, tag, iid, it, target)

    def _auto_stick_locked(self, token: str, name: str, tag: str, iid: str, it: dict, target: int):
        now = time.time()
        if _api_limit_until > now or self._stick_blocked.get(iid, 0) > now:
            return
        if tag.strip() not in _tag_items_cache:
            # right after a restart the lots cache is empty: we'd see 0 pins and skip unpinning the old one
            broadcaster.emit(f"📌 [{name}][{tag}] кеш лотів ще вантажиться — закріплення пропущено", "info")
            return
        pinned = [x for x in _tag_items_cache.get(tag.strip(), []) if _is_pinned(x)]
        if any(str(x.get("item_id", "")) == iid for x in pinned):
            return

        # free a slot first; never pin over the limit if the old pin couldn't be removed
        need = len(pinned) + 1 - target
        if need > 0 and self._unpin_oldest(token, name, tag, pinned, need, "📌", "знято старий") < need:
            broadcaster.emit(
                f"⚠ [{name}][{tag}] старий пін не знято ({len(pinned)}/{target}) — новий не закріплюю", "warn")
            return

        title = it.get("title") or it.get("title_en") or f"#{iid}"
        ok_s, err_s = stick_item(token, iid)
        if ok_s:
            _set_cached_pin(tag, iid, True, it)
            broadcaster.emit(f"📌 [{name}][{tag}] закріплено: {title[:40]}", "ok")
        else:
            if "[403]" in err_s:
                self._stick_blocked[iid] = now + self.PIN_BLOCK_SEC
            broadcaster.emit(f"⚠ [{name}][{tag}] не вдалось закріпити {title[:40]}: {err_s}", "warn")

    def _unpin_oldest(self, token: str, name: str, tag: str, pinned: list[dict], count: int,
                      icon: str, what: str) -> int:
        """Unpin up to `count` lots, oldest bump first, moving on to the next lot when one fails."""
        now = time.time()
        removed = 0
        for old in sorted(pinned, key=_bump_ts):
            if removed >= count:
                break
            old_id = str(old.get("item_id", ""))
            if self._unstick_blocked.get(old_id, 0) > now:
                continue
            title = old.get("title") or old.get("title_en") or f"#{old_id}"
            ok_u, err_u = unstick_item(token, old_id)
            if not ok_u and "[403]" in err_u:
                # LOLZ refuses to unpin a lot that was sold or is no longer pinned — its slot is already free
                free, active = _lot_gone_or_unpinned(token, old_id)
                if free:
                    if active:
                        _set_cached_pin(tag, old_id, False)
                    else:
                        _drop_from_cache({old_id})
                    removed += 1
                    broadcaster.emit(f"{icon} [{name}][{tag}] {title[:40]} вже не закріплений на LOLZ "
                                     f"({'знято' if active else 'продано'}) — місце вільне", "info")
                    continue
            if ok_u:
                _set_cached_pin(tag, old_id, False)
                removed += 1
                broadcaster.emit(f"{icon} [{name}][{tag}] {what}: {title[:40]}", "info")
            else:
                broadcaster.emit(f"⚠ [{name}][{tag}] не вдалось зняти {title[:40]}: {err_u}", "warn")
                if "[403]" not in err_u:
                    break  # rate limit / network — retrying other lots now would fail the same way
                self._unstick_blocked[old_id] = now + self.PIN_BLOCK_SEC
        return removed

    def pin_cleanup_tick(self):
        """Every 15 min: fetch real pinned state from API, unpin excess oldest-first."""
        global _api_limit_until
        if not self.cfg.get("enabled", True):
            return
        if _api_limit_until > time.time():
            return  # global pause active — skip silently
        token = self.get_token()
        if not token:
            return
        name = self.cfg.get("name", "?")
        cfg  = load_config()
        tag_sticky = cfg.get("tag_sticky", {})
        if not tag_sticky:
            return

        own_tags = {t.get("tag", "").strip() for t in self.cfg.get("tags", [])}
        for tag, target in tag_sticky.items():
            if target <= 0 or tag.strip() not in own_tags:
                continue
            tag_id = _tag_id_map.get(tag)
            if not tag_id:
                continue
            if _api_limit_until > time.time():
                return  # pause set mid-loop — abort
            try:
                items = fetch_tag_items_sorted(token, tag_id, strict=True)
            except Exception as e:
                if "429" in str(e):
                    _api_limit_until = time.time() + API_LIMIT_PAUSE_SEC
                    broadcaster.emit(
                        f"⚠ [{name}][{tag}] pin_cleanup 429 — пауза всіх ринків {API_LIMIT_PAUSE_SEC//60}хв", "warn"
                    )
                    return
                broadcaster.emit(f"⚠ [{name}][{tag}] pin_cleanup fetch: {e}", "warn")
                continue

            with self._stick_lock:
                _replace_tag_cache(tag, items)
                pinned = [x for x in items if _is_pinned(x)]
                excess = len(pinned) - target
                if excess > 0:
                    self._unpin_oldest(token, name, tag, pinned, excess, "🧹",
                                       f"знято зайвий пін (було {len(pinned)}, ліміт {target})")


# ─── Sales (sold lots) ────────────────────────────────────────────────────────

SALES_SYNC_MIN = 10
SALES_LOOKUPS_PER_SYNC = 80  # item lookups for tags of sold lots (payments carry no tags)
# LOLZ service tags (set by the market itself) — never used as the sale's tag
SYSTEM_TAGS = {"автобай", "валидный", "невалид", "перепродан", "перепродан после продажи", "масс. загрузка"}
_sales_lock  = threading.Lock()
_sales_state = {"last_sync": "", "error": "", "path": "", "format_logged": False, "usd_backfilled": False}

def _fetch_sold_page(token: str, page: int) -> tuple[list[dict], bool]:
    """One page of 'sold_item' payment operations, newest first → (operations, has_next_page)."""
    paths = [_sales_state["path"]] if _sales_state["path"] else [f"/user/{MY_PROFILE_ID}/payments", "/user/payments"]
    err = ""
    for path in paths:
        resp = requests.get(f"{API_BASE}{path}", params={"type": "sold_item", "page": page},
                            headers=_headers(token), timeout=30)
        if resp.status_code == 429:
            raise requests.HTTPError("429 rate limit")
        if resp.status_code != 200:
            err = f"[{resp.status_code}] {resp.text[:120]}"
            continue
        _sales_state["path"] = path
        data = resp.json()
        ops = data.get("payments") or []
        if isinstance(ops, dict):
            ops = list(ops.values())
        has_next = data.get("hasNextPage")
        return ops, bool(ops) if has_next is None else bool(has_next)
    raise requests.HTTPError(f"історія платежів {err}")

def _lolz_usd(converted, rub: float) -> float | None:
    """USD value of LOLZ's convertedIncomingSum (number or display string like '2.71 $');
    None when it isn't in dollars (e.g. the account's display currency is RUB)."""
    if isinstance(converted, (int, float)):
        num, text = float(converted), ""
    elif isinstance(converted, str):
        m = re.search(r"\d[\d\s]*(?:[.,]\d+)?", converted)
        if not m:
            return None
        num, text = float(re.sub(r"\s", "", m.group()).replace(",", ".")), converted.lower()
    else:
        return None
    if any(s in text for s in ("₽", "rub", "руб", "€", "eur", "₴", "uah", "₸", "kzt")):
        return None
    if "$" in text or "usd" in text:
        return num
    return num if num > 0 and abs(num - rub) > 0.005 else None  # equal to the RUB sum → not converted

def _parse_sale(op: dict) -> dict | None:
    if op.get("operation_type") not in (None, "sold_item"):
        return None
    item = op.get("item") if isinstance(op.get("item"), dict) else {}
    op_id = op.get("operation_id") or op.get("id")
    ts = int(op.get("operation_date") or 0)
    if not op_id or not ts:
        return None
    rub = float(op.get("incoming_sum") or item.get("price") or 0)
    return {
        "op_id":      str(op_id),
        "item_id":    str(op.get("item_id") or item.get("item_id") or ""),
        "title":      item.get("title") or op.get("title") or "",
        "tags":       _item_tag_names(item) if item.get("tags") else None,
        "amount":     rub,
        "amount_usd": _lolz_usd(op.get("convertedIncomingSum"), rub),
        "sold_ts":    ts,
    }

def _resolve_sold_item(token: str, item_id: str, budget: list[int]) -> tuple[list[str] | None, str]:
    """Tags + title of a sold lot: from the lots cache, else one item API call while budget lasts."""
    tags, title = [], ""
    for tag, items in _tag_items_cache.items():
        for it in items:
            if str(it.get("item_id", "")) == item_id:
                tags.append(tag)
                title = title or it.get("title") or ""
                break
    if tags or not item_id:
        return tags, title
    if budget[0] <= 0:
        return None, ""
    budget[0] -= 1
    time.sleep(0.3)
    resp = requests.get(f"{API_BASE}/{item_id}", headers=_headers(token), timeout=20)
    if resp.status_code == 429:
        raise requests.HTTPError("429 rate limit")
    if resp.status_code != 200:
        return [], ""
    data = resp.json()
    it = data.get("item") if isinstance(data.get("item"), dict) else data
    return _item_tag_names(it), it.get("title") or ""

def _fetch_sold_ops(token: str, page: int) -> tuple[list[dict], bool]:
    ops, has_next = _fetch_sold_page(token, page)
    if ops and not _sales_state["format_logged"]:
        _sales_state["format_logged"] = True
        sample = ops[0]
        rub = float(sample.get("incoming_sum") or 0)
        usd = _lolz_usd(sample.get("convertedIncomingSum"), rub)
        verdict = f"{usd}$ (курс LOLZ 1$ ≈ {rub / usd:.2f}₽)" if usd else "не в доларах — рахую за зовнішнім курсом"
        broadcaster.emit(f"💰 LOLZ продаж: incoming_sum={sample.get('incoming_sum')!r}, "
                         f"convertedIncomingSum={sample.get('convertedIncomingSum')!r} → {verdict}", "info")
    return ops, has_next

def _resolve_or_defer(token: str, item_id: str, budget: list[int]) -> tuple[list[str] | None, str]:
    """Like _resolve_sold_item, but a 429 just stops further lookups this round (tags stay NULL for later)."""
    try:
        return _resolve_sold_item(token, item_id, budget)
    except requests.HTTPError as e:
        if "429" not in str(e):
            raise
        budget[0] = 0
        return None, ""

def _store_sales(conn: sqlite3.Connection, token: str, sales: list[dict], budget: list[int]):
    """Upsert sales; tags/title are looked up first, so the DB write lock is held only briefly."""
    for s in sales:
        row = conn.execute("SELECT tags, title FROM sales WHERE op_id=?", (s["op_id"],)).fetchone()
        need_tags = s["tags"] is None and (row is None or row[0] is None)
        need_title = not s["title"] and (row is None or not row[1])
        if need_tags or need_title:
            tags, title = _resolve_or_defer(token, s["item_id"], budget)
            s["tags"] = s["tags"] if s["tags"] is not None else tags
            s["title"] = s["title"] or title
    for s in sales:
        conn.execute(
            "INSERT INTO sales (op_id,item_id,title,tags,amount,amount_usd,sold_ts,sold_day)"
            " VALUES (?,?,?,?,?,?,?,?)"
            " ON CONFLICT(op_id) DO UPDATE SET item_id=excluded.item_id, amount=excluded.amount,"
            " amount_usd=COALESCE(excluded.amount_usd, sales.amount_usd),"
            " sold_ts=excluded.sold_ts, sold_day=excluded.sold_day,"
            " title=COALESCE(NULLIF(excluded.title,''), sales.title), tags=COALESCE(excluded.tags, sales.tags)",
            (s["op_id"], s["item_id"], s["title"],
             None if s["tags"] is None else json.dumps(s["tags"], ensure_ascii=False),
             s["amount"], s["amount_usd"], s["sold_ts"],
             datetime.fromtimestamp(s["sold_ts"], _KYIV_TZ).strftime("%Y-%m-%d")))
    conn.commit()

def _sync_new_sales(conn: sqlite3.Connection, token: str) -> int:
    """Pull sales newer than what's stored (stops at the first page that is already known).
    Once per process it also walks back to fill LOLZ's USD sums into rows imported without them."""
    known = dict(conn.execute("SELECT op_id, amount_usd FROM sales").fetchall())
    missing_usd = {k for k, v in known.items() if v is None}
    backfill = bool(missing_usd) and not _sales_state["usd_backfilled"]
    new: dict[str, dict] = {}
    upd: dict[str, dict] = {}
    for page in range(1, (30 if not known or backfill else 5) + 1):
        ops, has_next = _fetch_sold_ops(token, page)
        sales = list(filter(None, map(_parse_sale, ops)))
        if page == 1 and not any(s["amount_usd"] is not None for s in sales):
            backfill = False  # LOLZ gives no USD sums: nothing to fill in
        for s in sales:
            if s["op_id"] not in known:
                new[s["op_id"]] = s
            elif backfill and s["op_id"] in missing_usd and s["amount_usd"] is not None:
                upd[s["op_id"]] = s
        if not has_next:
            break
        if {str(o.get("operation_id") or o.get("id")) for o in ops} <= known.keys() \
                and not (backfill and missing_usd - upd.keys()):
            break
    if backfill:
        _sales_state["usd_backfilled"] = True
    budget = [SALES_LOOKUPS_PER_SYNC]
    _store_sales(conn, token, list(new.values()) + list(upd.values()), budget)
    _drop_from_cache({s["item_id"] for s in new.values()})  # sold lots lose their pin on LOLZ
    # lots whose tags couldn't be resolved earlier, newest first (each costs one item lookup)
    resolved = []
    for op_id, item_id in conn.execute(
            "SELECT op_id, item_id FROM sales WHERE tags IS NULL ORDER BY sold_ts DESC").fetchall():
        if budget[0] <= 0:
            break
        tags, title = _resolve_or_defer(token, item_id, budget)
        if tags is not None:
            resolved.append((json.dumps(tags, ensure_ascii=False), title, op_id))
    conn.executemany("UPDATE sales SET tags=?, title=COALESCE(NULLIF(title,''), ?) WHERE op_id=?", resolved)
    conn.commit()
    if new:
        broadcaster.emit(f"💰 Продажі: +{len(new)} нових", "ok")
    return len(new)

def _resync_day(conn: sqlite3.Connection, token: str, day: str) -> int:
    """Re-pull every sale of one Kyiv day from LOLZ and replace that day's rows."""
    start = datetime.strptime(day, "%Y-%m-%d").replace(tzinfo=_KYIV_TZ)
    t0, t1 = int(start.timestamp()), int((start + timedelta(days=1)).timestamp())
    fetched: dict[str, dict] = {}
    complete = False
    for page in range(1, 61):
        ops, has_next = _fetch_sold_ops(token, page)
        for s in filter(None, map(_parse_sale, ops)):
            if t0 <= s["sold_ts"] < t1:
                fetched[s["op_id"]] = s
        if not has_next or not ops or min(int(o.get("operation_date") or 0) for o in ops) < t0:
            complete = True
            break
    _store_sales(conn, token, list(fetched.values()), [SALES_LOOKUPS_PER_SYNC])
    if complete:  # drop rows LOLZ no longer lists for that day (e.g. refunded)
        for (op_id,) in conn.execute("SELECT op_id FROM sales WHERE sold_day=?", (day,)).fetchall():
            if op_id not in fetched:
                conn.execute("DELETE FROM sales WHERE op_id=?", (op_id,))
    conn.commit()
    broadcaster.emit(f"💰 Продажі за {day} оновлено вручну: {len(fetched)} шт", "ok")
    return len(fetched)

def _run_sales_sync(job) -> str:
    """Run a sales job with the DB open; returns the error text ('' on success)."""
    token = sched_mgr._token()
    if not token:
        return "токен не задано"
    conn = db_conn()
    try:
        job(conn, token)
        _sales_state.update(last_sync=datetime.now(_KYIV_TZ).strftime("%H:%M"), error="")
    except Exception as e:
        conn.commit()
        _sales_state["error"] = str(e)[:150]
        if "429" not in str(e):
            broadcaster.emit(f"⚠ Продажі: {e}", "warn")
    finally:
        conn.close()
    return _sales_state["error"]

def sync_sales():
    usd_rate()  # keep the exchange rate warm for the Sold tab
    if _api_limit_until > time.time() or not _sales_lock.acquire(blocking=False):
        return
    try:
        _run_sales_sync(_sync_new_sales)
    finally:
        _sales_lock.release()

# ─── USD exchange rate (LOLZ payments are in RUB) ─────────────────────────────

_fx = {"rub_per_usd": 0.0, "checked": 0.0}
_FX_SOURCES = (
    ("https://open.er-api.com/v6/latest/USD", lambda d: d["rates"]["RUB"]),
    ("https://www.cbr-xml-daily.ru/daily_json.js", lambda d: d["Valute"]["USD"]["Value"] / d["Valute"]["USD"]["Nominal"]),
)

def usd_rate() -> float:
    """Rubles per 1 USD, refreshed hourly; 0 if no source has answered yet."""
    if time.time() - _fx["checked"] < (3600 if _fx["rub_per_usd"] else 600):
        return _fx["rub_per_usd"]
    _fx["checked"] = time.time()
    for url, pick in _FX_SOURCES:
        try:
            r = requests.get(url, timeout=8)
            r.raise_for_status()
            rate = float(pick(r.json()))
            if rate > 0:
                _fx["rub_per_usd"] = rate
                break
        except Exception:
            continue
    return _fx["rub_per_usd"]

# ─── Scheduler manager ────────────────────────────────────────────────────────

def _safe_job(fn):
    """Wrap a scheduler job so an unhandled exception never kills the job thread."""
    def wrapper(*args, **kwargs):
        try:
            fn(*args, **kwargs)
        except Exception as e:
            broadcaster.emit(f"⛔ Критична помилка в {fn.__name__}: {e}", "error")
    wrapper.__name__ = fn.__name__
    return wrapper


class SchedulerManager:
    def __init__(self):
        self._sched   = BackgroundScheduler(
            timezone="UTC",
            job_defaults={"misfire_grace_time": 300, "coalesce": True, "max_instances": 1},
        )
        self._engines: dict[str, MarketEngine] = {}
        self._cfg     = load_config()
        self._sched.start()

    def _token(self) -> str:
        return self._cfg.get("token", "")

    def reload(self, cfg: dict):
        self._cfg = cfg
        self._sched.remove_all_jobs()
        self._engines.clear()

        # load cache immediately in background; schedule next refresh in 15 min
        threading.Thread(target=self._warmup_cache, daemon=True).start()
        self._sched.add_job(_safe_job(self._warmup_cache), "interval", minutes=15,
                            start_date=datetime.now(_KYIV_TZ) + timedelta(minutes=15),
                            id="cache_refresh", replace_existing=True)
        # first run after the lots cache has loaded, so fresh sales get their tags from it
        self._sched.add_job(_safe_job(sync_sales), "interval", minutes=SALES_SYNC_MIN,
                            start_date=datetime.now(_KYIV_TZ) + timedelta(minutes=3),
                            id="sales_sync", replace_existing=True)

        if not cfg.get("autobump", False) and not cfg.get("autorefresh", False):
            return

        active_markets = [m for m in cfg.get("markets", []) if m.get("enabled", True)]
        for idx, mkt in enumerate(active_markets):
            name    = mkt.get("name", "?")
            engine  = MarketEngine(mkt, self._token)
            self._engines[name] = engine
            market_delay = max(1, cfg.get("market_delay_sec", 5))
            stagger = idx * market_delay  # configurable offset between markets

            if cfg.get("autorefresh", False):
                ri = max(30, mkt.get("refresh_interval", 60))
                self._sched.add_job(_safe_job(engine.refresh_tick), "interval", seconds=ri,
                                    start_date=datetime.now(_KYIV_TZ) + timedelta(seconds=stagger),
                                    id=f"refresh_{name}", replace_existing=True)

            if cfg.get("autobump", False):
                bi = max(30, mkt.get("bump_interval", 60))
                self._sched.add_job(_safe_job(engine.bump_tick), "interval", seconds=bi,
                                    start_date=datetime.now(_KYIV_TZ) + timedelta(seconds=stagger),
                                    id=f"bump_{name}", replace_existing=True)
                # pin cleanup every 15 min; stagger by 30s per market so they don't pile up
                pin_stagger = idx * 30
                self._sched.add_job(_safe_job(engine.pin_cleanup_tick), "interval", minutes=15,
                                    start_date=datetime.now(_KYIV_TZ) + timedelta(minutes=15, seconds=pin_stagger),
                                    id=f"pinclean_{name}", replace_existing=True)


    def _warmup_cache(self):
        global _tag_items_cache, _tag_id_map, _cache_loaded_at
        token = self._token()
        if not token:
            # Retry every 60s until token is available (e.g. env var may appear after container init)
            broadcaster.emit("⚠ Кеш: токен не задано — повтор через 60с", "warn")
            threading.Timer(60, self._warmup_cache).start()
            return
        try:
            broadcaster.emit("━━━ 📦 ОНОВЛЕННЯ КЕШУ ЛОТІВ ━━━", "ok")
            fetch_my_tags(token)
            # per tag: LOLZ lists at most 10 pages of /user/items (~1000 lots), but every tag fits
            old_by_id = {str(x.get("item_id", "")): x for lst in _tag_items_cache.values() for x in lst}
            by_id: dict[str, dict] = {}  # one object per lot, shared by all its tags
            cache: dict[str, list[dict]] = {}
            for tag_name, tag_id in list(_tag_id_map.items()):
                if tag_name.strip().lower() in SYSTEM_TAGS:
                    continue
                cache[tag_name] = []
                for it in fetch_tag_items_sorted(token, tag_id, strict=True):
                    iid = str(it.get("item_id", ""))
                    if iid not in by_id:
                        old = old_by_id.get(iid)  # keep our newer bump time if the API lags
                        if old and _bump_ts(old) > (it.get("refreshed_date") or 0):
                            it["refreshed_date"] = _bump_ts(old)
                        by_id[iid] = it
                    cache[tag_name].append(by_id[iid])
                time.sleep(0.3)
            _tag_items_cache = cache
            _cache_loaded_at = datetime.now(_KYIV_TZ).strftime("%H:%M:%S")
            total = sum(len(v) for v in cache.values())
            broadcaster.emit(
                f"━━━ ✅ КЕШ ГОТОВИЙ: {len(by_id)} лотів | {total} по тегах | {_cache_loaded_at} ━━━", "ok")
        except Exception as e:
            broadcaster.emit(f"⚠ Кеш: {e}", "warn")

sched_mgr = SchedulerManager()

# ─── FastAPI app ──────────────────────────────────────────────────────────────

app = FastAPI(title="LOLSOFT Web")

@app.on_event("startup")
async def startup():
    broadcaster.set_loop(asyncio.get_event_loop())
    cfg = load_config()
    sched_mgr.reload(cfg)


@app.get("/health")
def health():
    """Render health check endpoint — always returns 200 if the process is alive."""
    return {"ok": True, "time": datetime.now(_KYIV_TZ).isoformat()}

# ─── REST endpoints ───────────────────────────────────────────────────────────

@app.get("/api/status")
def get_status():
    now = time.time()
    token_ok = bool(sched_mgr._token())
    jobs = sched_mgr._sched.get_jobs()
    engines = sched_mgr._engines
    cache_total = sum(len(v) for v in _tag_items_cache.values())
    markets_info = []
    for name, eng in engines.items():
        active_tags = [t.get("tag","") for t in eng.cfg.get("tags",[]) if t.get("tag","").strip()]
        cd_count = sum(1 for v in eng._cooldowns.values() if v > now)
        markets_info.append({
            "name": name,
            "enabled": eng.cfg.get("enabled", True),
            "tags": active_tags,
            "cooldowns": cd_count,
        })
    limit_paused = _api_limit_until > now
    return {
        "token_ok": token_ok,
        "jobs_count": len(jobs),
        "cache_total": cache_total,
        "cache_loaded_at": _cache_loaded_at,
        "markets": markets_info,
        "server_time": datetime.now(_KYIV_TZ).strftime("%H:%M:%S"),
        "api_limit_paused": limit_paused,
        "api_limit_secs_left": max(0, int(_api_limit_until - now)) if limit_paused else 0,
    }

class ConfigIn(BaseModel):
    data: dict

@app.get("/api/config")
def get_config():
    cfg = load_config()
    # mask token
    masked = {**cfg}
    if masked.get("token"):
        t = masked["token"]
        masked["token"] = t[:8] + "…" + t[-4:] if len(t) > 12 else "****"
        masked["_token_set"] = True
    else:
        masked["_token_set"] = False
    return masked

@app.post("/api/config")
def set_config(body: ConfigIn):
    cfg = body.data
    old = load_config()
    tok = cfg.get("token", "")
    if not tok or "…" in tok or tok == "****":
        cfg["token"] = old.get("token", "") or os.environ.get("LOLZ_TOKEN", "")
    # edited only from the Sold tab; a stale copy from the markets form must not overwrite it
    cfg["tag_cost"] = old.get("tag_cost", {})
    cfg.pop("tag_profit", None)

    # Detect if only layout changed (tag_positions) — avoid scheduler restart
    _sched_keys = {"autobump", "autorefresh", "markets"}
    old_sched = {k: old.get(k) for k in _sched_keys}
    new_sched = {k: cfg.get(k) for k in _sched_keys}
    scheduler_changed = (old_sched != new_sched)

    # always on
    cfg["autobump"] = True
    cfg["autorefresh"] = True

    save_config(cfg)

    if scheduler_changed:
        sched_mgr.reload(cfg)
        broadcaster.emit("⚙ Налаштування збережено", "info")

    return {"ok": True}

@app.get("/api/stats")
def get_stats():
    return stat_summary()

@app.get("/api/tags")
def get_tags():
    return sorted(_tag_id_map.keys())

@app.get("/api/cache-status")
def cache_status():
    tags = [
        {"tag": tag, "count": len(items)}
        for tag, items in _tag_items_cache.items()
    ]
    return {
        "loaded_at": _cache_loaded_at,
        "total_items": sum(t["count"] for t in tags),
        "tags": tags,
    }

@app.get("/api/logs")
def get_logs():
    return broadcaster._log[-100:]

@app.get("/api/bump-log")
def get_bump_log():
    conn = db_conn()
    rows = conn.execute(
        "SELECT market_name, tag, item_id, item_title, success, reason, logged_at"
        " FROM bumps WHERE logged_at >= date('now','localtime')"
        " ORDER BY logged_at DESC LIMIT 500"
    ).fetchall()
    conn.close()
    return [{"market_name":r[0],"tag":r[1],"item_id":r[2],"item_title":r[3],
             "success":bool(r[4]),"reason":r[5],"logged_at":r[6]} for r in rows]

@app.post("/api/refresh-cache")
def refresh_cache():
    threading.Thread(target=sched_mgr._warmup_cache, daemon=True).start()
    return {"ok": True}

@app.post("/api/restart-jobs")
def restart_jobs():
    """Reload scheduler jobs from current config (recovery without redeploy)."""
    cfg = load_config()
    sched_mgr.reload(cfg)
    broadcaster.emit("🔄 Планувальник перезапущено", "info")
    return {"ok": True}

@app.post("/api/refresh-tags")
def refresh_tags():
    def _do():
        token = sched_mgr._token()
        if not token:
            broadcaster.emit("⚠ Немає токена для завантаження тегів", "warn")
            return
        try:
            broadcaster.emit("🏷 Оновлення тегів…", "info")
            tags = fetch_my_tags(token)
            broadcaster.emit(f"🏷 Теги завантажено: {', '.join(tags)}", "ok")
        except Exception as e:
            broadcaster.emit(f"⚠ Теги: {e}", "warn")
    threading.Thread(target=_do, daemon=True).start()
    return {"ok": True}

@app.get("/api/day-stats")
def day_stats(date: str = "today"):
    conn = db_conn()
    if date == "yesterday":
        day_filter = "date('now','localtime','-1 day')"
        day_end    = "date('now','localtime')"
        where = f"logged_at >= {day_filter} AND logged_at < {day_end}"
    else:
        day_filter = "date('now','localtime')"
        where = f"logged_at >= {day_filter}"
    rows = conn.execute(
        f"SELECT market_name, success, reason FROM bumps WHERE {where}"
    ).fetchall()
    conn.close()
    total = len(rows)
    ok    = sum(1 for r in rows if r[1])
    # failed due to limit/cooldown (actual bump attempts that hit wall)
    limit_fails = sum(1 for r in rows if not r[1] and r[2] and r[2].startswith("ліміт"))
    # per market
    by_market: dict[str, dict] = {}
    for r in rows:
        name = r[0] or "?"
        if name not in by_market:
            by_market[name] = {"ok": 0, "fail": 0}
        if r[1]:
            by_market[name]["ok"] += 1
        else:
            by_market[name]["fail"] += 1
    # attach max_bumps_per_day from config
    cfg = load_config()
    max_map = {m.get("name", ""): m.get("max_bumps_per_day", 0)
               for m in cfg.get("markets", [])}
    return {
        "total": total,
        "ok": ok,
        "fail": total - ok,
        "limit_fails": limit_fails,
        "by_market": [{"name": k, **v, "max_bumps_per_day": max_map.get(k, 0)}
                      for k, v in by_market.items()],
    }

@app.get("/api/market-status")
def market_status():
    cfg = load_config()
    token = cfg.get("token", "")
    result = []
    for mkt in cfg.get("markets", []):
        name = mkt.get("name", "")
        engine = sched_mgr._engines.get(name)
        listings = []
        if token:
            try:
                listings = fetch_listings(mkt["url"], token, 10)
            except Exception:
                pass
        result.append({
            "name": name,
            "enabled": mkt.get("enabled", True),
            "active": engine is not None,
            "work_from": mkt.get("work_from", ""),
            "work_to": mkt.get("work_to", ""),
            "listings": listings,
        })
    return result

@app.get("/api/cooldowns-detail")
def get_cooldowns_detail():
    """Return per-item cooldown details: title, tag, market, seconds_left."""
    now = time.time()
    rows = []
    for name, engine in sched_mgr._engines.items():
        for iid, exp in list(engine._cooldowns.items()):
            if exp <= now:
                continue
            tag = engine._cooldown_tags.get(iid, "?")
            secs_left = int(exp - now)
            # try to find title from cache
            title = iid
            for it in _tag_items_cache.get(tag, []):
                if str(it.get("item_id", "")) == iid:
                    title = it.get("title", iid)[:60]
                    break
            rows.append({
                "market": name,
                "tag": tag,
                "item_id": iid,
                "title": title,
                "secs_left": secs_left,
                "mins_left": round(secs_left / 60, 1),
            })
    rows.sort(key=lambda r: r["secs_left"])
    return {"total": len(rows), "items": rows}

@app.get("/api/bump-limit")
def get_bump_limit():
    now = time.time()
    paused = _api_limit_until > now
    return {
        "paused": paused,
        "pause_until": _api_limit_until if paused else 0,
        "pause_secs_left": max(0, int(_api_limit_until - now)) if paused else 0,
    }


@app.get("/api/cooldown-stats")
def get_cooldown_stats():
    now = time.time()
    cfg = load_config()
    tag_sticky: dict[str, int] = cfg.get("tag_sticky", {})
    result = []
    for tag, items in _tag_items_cache.items():
        total = len(items)
        on_cd = 0
        for engine in sched_mgr._engines.values():
            on_cd += sum(
                1 for iid, exp in engine._cooldowns.items()
                if exp > now and engine._cooldown_tags.get(iid) == tag
            )
        price_sum = 0.0
        currency = ""
        sticky_current = sum(1 for it in items if _is_pinned(it))
        for it in items:
            try:
                price_sum += float(it.get("price", 0) or 0)
                if not currency:
                    currency = "$"
            except (TypeError, ValueError):
                pass
        # Collect tag-level pause across all engines for this tag
        tag_pause_until = 0.0
        for engine in sched_mgr._engines.values():
            tp = engine._tag_pauses.get(tag, 0)
            if tp > tag_pause_until:
                tag_pause_until = tp
        tag_pause_secs = max(0, int(tag_pause_until - now)) if tag_pause_until > now else 0

        # Most recent bump time across all items in cache (max pdate)
        last_bump_ts = 0
        for it in items:
            ts = it.get("refreshed_date") or it.get("pdate") or it.get("up_timestamp") or it.get("bumped_at") or 0
            if ts and ts > last_bump_ts:
                last_bump_ts = ts
        last_bump_ago_secs = int(now - last_bump_ts) if last_bump_ts else None

        result.append({
            "tag": tag, "total": total, "cooldown": on_cd,
            "price_sum": round(price_sum, 2), "currency": currency,
            "sticky_current": sticky_current,
            "sticky_target": tag_sticky.get(tag, 0),
            "tag_pause_secs": tag_pause_secs,
            "last_bump_ago_secs": last_bump_ago_secs,
        })
    return sorted(result, key=lambda r: r["tag"])

class TagPositionsIn(BaseModel):
    positions: dict[str, int]

@app.post("/api/tag-positions")
def set_tag_positions(body: TagPositionsIn):
    cfg = load_config()
    cfg["tag_positions"] = body.positions
    save_config(cfg)
    return {"ok": True}

@app.post("/api/tag-sticky")
async def set_tag_sticky(req: Request):
    body   = await req.json()
    tag    = body.get("tag", "")
    target = max(0, int(body.get("target", 0)))
    if not tag:
        raise HTTPException(400, "tag required")
    cfg = load_config()
    tag_sticky = cfg.get("tag_sticky", {})
    tag_sticky[tag] = target
    cfg["tag_sticky"] = tag_sticky
    save_config(cfg)
    return {"ok": True, "tag": tag, "target": target}

@app.post("/api/tag-cost")
async def set_tag_cost(req: Request):
    """Save cost prices (USD per lot) for several tags: {"costs": {tag: value}}; empty value removes it."""
    body = await req.json()
    cfg = load_config()
    costs = cfg.setdefault("tag_cost", {})
    for tag, raw in (body.get("costs") or {}).items():
        tag = tag.strip()
        if not tag:
            continue
        if raw in (None, ""):
            costs.pop(tag, None)
            continue
        try:
            costs[tag] = max(0.0, round(float(raw), 4))
        except (TypeError, ValueError):
            raise HTTPException(400, f"собівартість для {tag} має бути числом")
    save_config(cfg)
    return {"ok": True, "costs": costs}

def _sales_day(date: str) -> str:
    try:
        return datetime.strptime(date, "%Y-%m-%d").strftime("%Y-%m-%d")
    except ValueError:
        return datetime.now(_KYIV_TZ).strftime("%Y-%m-%d")

@app.post("/api/sales/sync")
def sales_sync_now(date: str = ""):
    """Manual refresh: pull new sales, then re-pull the whole chosen day from LOLZ."""
    day = _sales_day(date)
    if not _sales_lock.acquire(timeout=120):
        raise HTTPException(409, "синхронізація вже йде, спробуй за хвилину")
    try:
        err = _run_sales_sync(_sync_new_sales) or _run_sales_sync(lambda conn, token: _resync_day(conn, token, day))
    finally:
        _sales_lock.release()
    if err:
        raise HTTPException(502, f"LOLZ: {err}")
    return {"ok": True, "day": day}

@app.get("/api/sales")
def get_sales(date: str = ""):
    now_kyiv = datetime.now(_KYIV_TZ)
    today = now_kyiv.strftime("%Y-%m-%d")
    day = _sales_day(date)
    cost = {k: float(v) for k, v in (load_config().get("tag_cost") or {}).items() if v is not None}

    conn = db_conn()
    rows = conn.execute("SELECT item_id, title, tags, amount, amount_usd, sold_ts FROM sales"
                        " WHERE sold_day=? ORDER BY sold_ts DESC", (day,)).fetchall()
    since = (now_kyiv - timedelta(days=29)).strftime("%Y-%m-%d")
    hist_rows = conn.execute("SELECT sold_day, tags, amount, amount_usd FROM sales WHERE sold_day>=?",
                             (since,)).fetchall()
    conn.close()

    # USD = LOLZ's own sum; the external rate is only a fallback for sales LOLZ gave no USD for
    need_ext = any(r[4] is None for r in rows) or any(r[3] is None for r in hist_rows)
    ext_rate = usd_rate() if need_ext else 0.0
    usd_ok = not need_ext or ext_rate > 0
    pairs = [(r[2], r[3]) for r in hist_rows if r[2] and r[3]]
    lolz_rate = sum(a for a, _ in pairs) / sum(u for _, u in pairs) if pairs else 0.0

    def value(rub, usd):
        # shown amount: USD when every sale has one, else RUB for all (no mixing currencies)
        if not usd_ok:
            return rub or 0
        return usd if usd is not None else (rub or 0) / ext_rate

    def pick_tag(tags_json):
        # a lot counts in one tag only: the first that has a cost set, else its first non-system tag
        if tags_json is None:
            return "⏳ визначається"
        tags = [t for t in (json.loads(tags_json) or []) if t.strip().lower() not in SYSTEM_TAGS]
        return next((t for t in tags if t in cost), tags[0] if tags else "Без тегу")

    def sale_profit(tag, usd_value):
        # revenue (USD) minus the tag's cost price; unknown without a cost or a USD value
        return usd_value - cost[tag] if usd_ok and tag in cost else None

    new_row = lambda t: {"tag": t, "count": 0, "amount": 0.0, "profit": 0.0}
    by_tag = {t: new_row(t) for t in sorted(set(_tag_id_map) | set(cost)) if t.strip().lower() not in SYSTEM_TAGS}
    items, no_cost = [], 0
    for item_id, title, tags, amount, amount_usd, ts in rows:
        tag, v = pick_tag(tags), value(amount, amount_usd)
        p = sale_profit(tag, v)
        b = by_tag.setdefault(tag, new_row(tag))
        b["count"] += 1
        b["amount"] += v
        b["profit"] += p or 0
        no_cost += p is None
        items.append({"item_id": item_id, "title": title, "tag": tag, "amount": round(v, 2),
                      "profit": None if p is None else round(p, 2),
                      "time": datetime.fromtimestamp(ts, _KYIV_TZ).strftime("%H:%M")})
    for b in by_tag.values():
        b["cost"] = cost.get(b["tag"])
        b["amount"] = round(b["amount"], 2)
        b["profit"] = round(b["profit"], 2) if usd_ok and b["tag"] in cost else None

    history: dict[str, dict] = {}
    for d, tags, amount, amount_usd in hist_rows:
        h = history.setdefault(d, {"day": d, "count": 0, "amount": 0.0, "profit": 0.0, "no_cost": 0})
        v = value(amount, amount_usd)
        p = sale_profit(pick_tag(tags), v)
        h["count"] += 1
        h["amount"] += v
        h["profit"] += p or 0
        h["no_cost"] += p is None
    for h in history.values():
        h["amount"], h["profit"] = round(h["amount"], 2), round(h["profit"], 2) if usd_ok else None

    tag_rows = sorted(by_tag.values(), key=lambda b: (-b["count"], b["tag"]))
    return {
        "date": day, "today": today,
        "yesterday": (now_kyiv - timedelta(days=1)).strftime("%Y-%m-%d"),
        "count": len(rows),
        "amount": round(sum(b["amount"] for b in tag_rows), 2),
        "profit": round(sum(b["profit"] or 0 for b in tag_rows), 2) if usd_ok else None,
        "no_cost": no_cost,
        "by_tag": tag_rows,
        "items": items,
        "history": sorted(history.values(), key=lambda h: h["day"], reverse=True),
        "currency": "$" if usd_ok else "₽",
        "rate": round(lolz_rate or ext_rate, 2),
        "rate_source": "LOLZ" if lolz_rate else "",
        "last_sync": _sales_state["last_sync"],
        "error": _sales_state["error"],
    }

@app.post("/api/bump-now/{market_name}")
def bump_now(market_name: str):
    engine = sched_mgr._engines.get(market_name)
    if not engine:
        raise HTTPException(404, "Market not found or inactive")
    threading.Thread(target=engine.bump_tick, kwargs={"manual": True}, daemon=True).start()
    return {"ok": True}

@app.post("/api/dry-run/{market_name}")
def dry_run(market_name: str):
    engine = sched_mgr._engines.get(market_name)
    if not engine:
        raise HTTPException(404, "Market not found or inactive")
    threading.Thread(target=engine.dry_run_tick, daemon=True).start()
    return {"ok": True}

@app.get("/api/market-listings/{market_name}")
def market_listings(market_name: str):
    cfg   = load_config()
    token = cfg.get("token", "")
    if not token:
        raise HTTPException(400, "No token")
    mkt = next((m for m in cfg.get("markets", []) if m["name"] == market_name), None)
    if not mkt:
        raise HTTPException(404, "Market not found")
    try:
        listings = fetch_listings(mkt["url"], token, mkt.get("count", 10))
        return listings
    except Exception as e:
        raise HTTPException(500, str(e))

@app.get("/api/download-zip")
def download_zip():
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for f in BASE_DIR.rglob("*"):
            if f.is_file() and f.name not in ("lolsoft_stats.db",) \
                    and "__pycache__" not in str(f) \
                    and ".pyc" not in f.name:
                zf.write(f, f.relative_to(BASE_DIR.parent))
    buf.seek(0)
    return StreamingResponse(
        buf,
        media_type="application/zip",
        headers={"Content-Disposition": "attachment; filename=lolsoft_web.zip"}
    )

# ─── WebSocket ────────────────────────────────────────────────────────────────

@app.websocket("/ws/logs")
async def ws_logs(ws: WebSocket):
    await broadcaster.connect(ws)
    try:
        while True:
            await ws.receive_text()
    except WebSocketDisconnect:
        pass
    finally:
        await broadcaster.disconnect(ws)

# ─── Static files ─────────────────────────────────────────────────────────────

app.mount("/", StaticFiles(directory=str(STATIC_DIR), html=True), name="static")
