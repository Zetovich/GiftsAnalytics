#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
telethon_worker.py — CLI-воркер для server.js.

Подключается к Telegram через готовую авторизованную сессию `session.session`,
получает пользователя и его сохранённые (звёздные) подарки через
payments.getSavedStarGifts и печатает ОДНУ строку JSON в stdout.

Использование:
    python3 telethon_worker.py profile --query="@username|123456" [--hidden] [--mock]

Флаг --hidden  -> метод вызывается БЕЗ exclude_unsaved/exclude_saved
                  (оба флага в False), т.е. запрашиваются и СКРЫТЫЕ подарки
                  (не закреплённые на профиле). Отделяются по флагу `unsaved`
                  у каждого savedStarGift.

Ответы воркера (stdout):
    {"ok": true,  "user": {...}, "counts": {...}, "gifts": {"saved": [...], "hidden": [...] | null}}
    {"ok": false, "error": "code", "message": "текст"}

Коды ошибок: no_credentials | no_session | session_not_authorized | not_found |
             bad_query | old_telethon | worker_error | timeout

Зависимости:            pip install -U telethon
Переменные окружения:   TG_API_ID, TG_API_HASH  (или файл config.json в корне)
"""

import argparse
import asyncio
import json
import os
import re
import sys
import time
from datetime import datetime, timezone

ROOT = os.path.dirname(os.path.abspath(__file__))
CACHE_DIR = os.path.join(ROOT, "cache")
AVATAR_DIR = os.path.join(CACHE_DIR, "avatars")
GIFT_DIR = os.path.join(CACHE_DIR, "gifts")

# Библиотеки лежат прямо в проекте (vendor/ — распаковывается сервером
# из vendor.zip при запуске), поэтому pip install на хостинге не нужен.
_VENDOR = os.path.join(ROOT, "vendor")
if os.path.isdir(_VENDOR) and _VENDOR not in sys.path:
    sys.path.insert(0, _VENDOR)

PAGE_LIMIT = 50          # подарков на один вызов getSavedStarGifts
MAX_GIFTS = 200          # общий лимит на профиль (страниц пагинации не более 4)
MAX_SENDER_AVATARS = 40  # сколько аватарок отправителей качаем за один запуск
TIME_BUDGET = 50.0       # мягкий бюджет времени (Node убивает процесс позже)

# Telegram отдаёт скрытые (unsaved) подарки только для собственного аккаунта —
# для чужих профилей сервер вернёт только закреплённые, это ограничение API.
EXCLUDE_HOSTED = False   # hosted-коллекции не трогаем


class WorkerError(Exception):
    """Ошибка с машиночитаемым кодом для JSON-ответа."""

    def __init__(self, code, message):
        super().__init__(message)
        self.code = code
        self.message = message


def log(*args):
    print(*args, file=sys.stderr, flush=True)


def emit(payload):
    sys.stdout.write(json.dumps(payload, ensure_ascii=False, default=str) + "\n")
    sys.stdout.flush()


# --------------------------------------------------------------------------
# Вспомогательные функции
# --------------------------------------------------------------------------

def read_config():
    """config.json из корня проекта (если есть)."""
    cfg_path = os.path.join(ROOT, "config.json")
    if os.path.exists(cfg_path):
        try:
            with open(cfg_path, encoding="utf-8") as fh:
                return json.load(fh)
        except Exception as exc:
            log("config.json parse error:", exc)
    return {}


def credentials():
    """api_id / api_hash из окружения или config.json."""
    api_id = os.getenv("TG_API_ID")
    api_hash = os.getenv("TG_API_HASH")
    if not api_id or not api_hash:
        cfg = read_config()
        api_id = api_id or cfg.get("api_id")
        api_hash = api_hash or cfg.get("api_hash")
    return api_id, api_hash


def sniff_ext(data):
    """Определяем расширение по магическим байтам."""
    if not data:
        return None
    if data[:3] == b"\xff\xd8\xff":
        return ".jpg"
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return ".png"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return ".webp"
    if data[:4] == b"\x1a\x45\xdf\xa3":
        return ".webm"
    return ".bin"


def status_text(st):
    name = type(st).__name__ if st is not None else ""
    if name == "UserStatusOnline":
        return "онлайн"
    if name == "UserStatusRecently":
        return "был(а) недавно"
    if name == "UserStatusOffline":
        was = getattr(st, "was_online", None)
        if was:
            return "был(а) " + was.strftime("%d.%m.%y")
        return None
    if name == "UserStatusLastWeek":
        return "заходил(а) на этой неделе"
    if name == "UserStatusLastMonth":
        return "заходил(а) в этом месяце"
    return None


def user_json(u):
    first = (getattr(u, "first_name", None) or "").strip()
    last = (getattr(u, "last_name", None) or "").strip()
    name = (first + " " + last).strip() or "Без имени"
    return {
        "id": u.id,
        "first_name": first or None,
        "last_name": last or None,
        "name": name,
        "username": getattr(u, "username", None),
        "is_premium": bool(getattr(u, "premium", None)),
        "last_seen": status_text(getattr(u, "status", None)),
        "photo": None,  # заполняется после скачивания аватарки
    }


def cached_avatar(peer_id):
    for ext in (".jpg", ".webp", ".png"):
        path = os.path.join(AVATAR_DIR, "u%d%s" % (peer_id, ext))
        if os.path.exists(path):
            return "/cache/avatars/u%d%s" % (peer_id, ext)
    return None


async def download_avatar(client, entity, peer_id):
    os.makedirs(AVATAR_DIR, exist_ok=True)
    try:
        data = await client.download_profile_photo(entity, file=bytes, download_big=True)
    except Exception as exc:
        log("avatar %s: %r" % (peer_id, exc))
        return None
    if not data:
        return None
    ext = sniff_ext(data) or ".jpg"
    path = os.path.join(AVATAR_DIR, "u%d%s" % (peer_id, ext))
    with open(path, "wb") as fh:
        fh.write(data)
    return "/cache/avatars/u%d%s" % (peer_id, ext)


def sticker_alt(doc):
    """Emoji-альт стикера (DocumentAttributeSticker.alt)."""
    for a in getattr(doc, "attributes", None) or []:
        alt = getattr(a, "alt", None)
        if alt:
            return alt
    return None


def sender_json(sg, users_map):
    from telethon.tl.types import PeerUser
    fid = getattr(sg, "from_id", None)
    uid = getattr(fid, "user_id", None) if fid is not None else None
    if uid is not None and uid in users_map:
        info = user_json(users_map[uid])
        return {"id": uid, "name": info["name"], "username": info["username"], "avatar": None}
    return {"id": None, "name": "Скрытый отправитель", "username": None, "avatar": None}


def gift_json(sg, users_map, owner=None):
    g = getattr(sg, "gift", None)
    if g is None:
        return None
    unique = type(g).__name__ == "StarGiftUnique"
    msg = getattr(sg, "message", None)
    text = (getattr(msg, "message", None) or "").strip() or None

    out = {
        # стабильный ключ инстанса подарка (msg_id для юзеров / saved_id для каналов)
        "key": str(getattr(sg, "msg_id", None) or getattr(sg, "saved_id", None) or getattr(g, "id", 0)),
        "gift_id": str(getattr(g, "id", 0)),
        "kind": "unique" if unique else "regular",
        "hidden": bool(getattr(sg, "unsaved", None)),
        "date": _unix(getattr(sg, "date", None)),
        "text": text,
        "from": sender_json(sg, users_map),
        # владелец = пользователь, чей профиль читаем (даже если подарок скрыт)
        "owner": owner,
        "img": None,
        "emoji": None,
        "name": None,
        "num": None,
        "slug": None,
        "stars": None,
        "convert_stars": None,
    }
    if not unique:
        out["can_upgrade"] = bool(getattr(sg, "can_upgrade", None))

    if unique:
        # цена: сначала цена перепродажи в звёздах, затем value_amount (XTR)
        stars = None
        for amt in getattr(g, "resell_amount", None) or []:
            if type(amt).__name__ == "StarsAmount":
                a = getattr(amt, "amount", 0)
                if a and a > 0:
                    stars = int(a)
                    break
        if stars is None and getattr(g, "value_currency", None) == "XTR":
            stars = getattr(g, "value_amount", None)
        out["name"] = getattr(g, "title", None) or "Collectible"
        out["num"] = getattr(g, "num", None)
        out["slug"] = getattr(g, "slug", None)
        out["stars"] = stars
        # картинка коллекционного подарка — документ из атрибута "модель"
        for attr in getattr(g, "attributes", None) or []:
            if type(attr).__name__ == "StarGiftAttributeModel":
                out["_doc"] = getattr(attr, "document", None)
                out["model_doc"] = getattr(out["_doc"], "id", None)
                break
    else:
        convert = getattr(sg, "convert_stars", None)
        out["name"] = getattr(g, "title", None) or "Подарок"
        out["stars"] = int(getattr(g, "stars", 0) or 0)
        out["convert_stars"] = int(convert) if convert else None
        out["_doc"] = getattr(g, "sticker", None)
        out["emoji"] = sticker_alt(out["_doc"]) or "🎁"
    return out


async def save_gift_image(client, doc, base_name):
    """Скачивает картинку подарка в cache/gifts/<gift_id>.<ext> (с кэшем на диске)."""
    os.makedirs(GIFT_DIR, exist_ok=True)
    for ext in (".webp", ".jpg", ".png", ".webm", ".bin"):
        path = os.path.join(GIFT_DIR, base_name + ext)
        if os.path.exists(path):
            return "/cache/gifts/" + base_name + ext

    mime = getattr(doc, "mime_type", "") or ""
    data = None
    if mime in ("video/webm", "application/x-tgsticker"):
        # видео-стикеры и tgs: берём кадр-превью из thumbnails
        thumbs = getattr(doc, "thumbs", None) or []
        for idx in (len(thumbs) - 1, 0):
            if idx >= 0:
                try:
                    data = await client.download_media(doc, file=bytes, thumb=idx)
                except Exception as exc:
                    log("thumb %s: %r" % (base_name, exc))
                    data = None
                if data:
                    break
    if data is None:
        try:
            data = await client.download_media(doc, file=bytes)
        except Exception as exc:
            log("media %s: %r" % (base_name, exc))
            return None
    if not data:
        return None
    ext = sniff_ext(data) or ".bin"
    path = os.path.join(GIFT_DIR, base_name + ext)
    with open(path, "wb") as fh:
        fh.write(data)
    return "/cache/gifts/" + base_name + ext


# --------------------------------------------------------------------------
# Основная логика
# --------------------------------------------------------------------------

async def resolve_user(client, query):
    from telethon.tl.types import User

    q = (query or "").strip()
    m = re.match(r"^(?:https?://)?(?:www\.)?t\.me/(\w{3,64})$", q, re.I)
    if m:
        q = "@" + m.group(1)

    # чисто числовой запрос = telegram id
    if re.fullmatch(r"\d{4,20}", q):
        try:
            res = await client.get_users(int(q))
        except Exception:
            raise WorkerError("not_found", "Пользователь с ID %s не найден или недоступен" % q)
        return res[0] if isinstance(res, list) else res

    uname = q.lstrip("@").strip()
    if not uname:
        raise WorkerError("bad_query", "Пустой запрос")
    try:
        entity = await client.get_entity(uname)
    except Exception:
        raise WorkerError("not_found", "Пользователь @%s не найден" % uname)
    if not isinstance(entity, User):
        raise WorkerError("not_found", "@%s — это %s, а не пользователь" % (uname, type(entity).__name__))
    return entity


def gift_key(sg):
    return (
        getattr(sg, "msg_id", None),
        getattr(sg, "saved_id", None),
        getattr(getattr(sg, "gift", None), "id", None),
    )


async def cmd_profile(query, include_hidden):
    api_id, api_hash = credentials()
    if not api_id or not api_hash:
        raise WorkerError(
            "no_credentials",
            "Не заданы TG_API_ID / TG_API_HASH (переменные окружения или config.json)",
        )

    session_name = os.getenv("TG_SESSION", "session")
    session_path = os.path.join(ROOT, session_name + ".session")
    session_string = (os.getenv("TG_SESSION_STRING") or "").strip()
    if not session_string:
        session_string = (read_config().get("session_string") or "").strip()
    if not os.path.exists(session_path) and not session_string:
        raise WorkerError(
            "no_session",
            "Файл %s не найден в корне проекта (или задайте переменную TG_SESSION_STRING)"
            % os.path.basename(session_path),
        )

    try:
        from telethon import TelegramClient
        from telethon.tl.functions.payments import GetSavedStarGiftsRequest
        from telethon.tl.types import InputUser
    except ImportError:
        raise WorkerError("old_telethon", "Установите свежий Telethon: pip install -U telethon")

    deadline = time.monotonic() + TIME_BUDGET
    if not os.path.exists(session_path) and session_string:
        # сессия передана переменной окружения TG_SESSION_STRING (удобно для Render)
        from telethon.sessions import StringSession

        client = TelegramClient(StringSession(session_string), int(api_id), api_hash)
    else:
        client = TelegramClient(session_path, int(api_id), api_hash)
    await client.connect()
    try:
        if not await client.is_user_authorized():
            raise WorkerError("session_not_authorized", "Сессия не авторизована")

        user = await resolve_user(client, query)
        users_map = {user.id: user}
        uj = user_json(user)
        uj["photo"] = cached_avatar(user.id)
        if not uj["photo"] and time.monotonic() < deadline:
            uj["photo"] = await download_avatar(client, user, user.id)

        async def fetch_batch(exclude_unsaved, exclude_saved):
            """Пагинация payments.getSavedStarGifts."""
            items = []
            offset = ""
            while len(items) < MAX_GIFTS and time.monotonic() < deadline:
                kwargs = {
                    "peer": InputUser(
                        user_id=user.id,
                        access_hash=getattr(user, "access_hash", 0) or 0,
                    ),
                    "offset": offset,
                    "limit": PAGE_LIMIT,
                }
                if exclude_unsaved:
                    kwargs["exclude_unsaved"] = True   # исключить НЕ закреплённые
                if exclude_saved:
                    kwargs["exclude_saved"] = True     # исключить закреплённые
                try:
                    res = await client(GetSavedStarGiftsRequest(**kwargs))
                except TypeError as exc:
                    raise WorkerError("old_telethon", "Telethon не знает getSavedStarGifts: %s" % exc)
                for u in getattr(res, "users", None) or []:
                    users_map.setdefault(u.id, u)
                batch = list(getattr(res, "gifts", None) or [])
                seen = {gift_key(x) for x in items}
                items.extend(x for x in batch if gift_key(x) not in seen)
                nxt = getattr(res, "next_offset", None)
                if not nxt:
                    break
                offset = nxt
            return items

        saved_j, hidden_j = [], []
        if include_hidden:
            # ТУМБЛЕР «СКРЫТЫЕ» ВКЛЮЧЁН: вызов БЕЗ exclude-флагов (оба False) —
            # приходят и закреплённые, и скрытые. Разделяем по флагу `unsaved`.
            for sg in await fetch_batch(exclude_unsaved=False, exclude_saved=False):
                gj = gift_json(sg, users_map, owner=uj)
                if gj:
                    (hidden_j if gj["hidden"] else saved_j).append(gj)
        else:
            # обычный просмотр: только закреплённые на профиле
            for sg in await fetch_batch(exclude_unsaved=True, exclude_saved=False):
                gj = gift_json(sg, users_map, owner=uj)
                if gj:
                    saved_j.append(gj)

        # ---- параллельная загрузка картинок подарков и аватарок отправителей ----
        sem = asyncio.Semaphore(4)

        async def guarded(fn):
            if time.monotonic() >= deadline:
                return
            try:
                async with sem:
                    await fn()
            except Exception as exc:
                log("download failed: %r" % exc)

        async def load_gift_image(gj):
            doc = gj.pop("_doc", None)
            if doc is None:
                return
            url = await save_gift_image(client, doc, gj["gift_id"])
            if url:
                gj["img"] = url

        async def load_sender_avatar(gj):
            frm = gj.get("from") or {}
            uid = frm.get("id")
            if not uid or uid not in users_map:
                return
            url = cached_avatar(uid) or await download_avatar(client, users_map[uid], uid)
            if url:
                frm["avatar"] = url

        tasks = []
        avatar_done = set()
        for gj in saved_j + hidden_j:
            tasks.append(guarded(lambda g=gj: load_gift_image(g)))
            uid = (gj.get("from") or {}).get("id")
            if uid and uid not in avatar_done and len(avatar_done) < MAX_SENDER_AVATARS:
                avatar_done.add(uid)
                tasks.append(guarded(lambda g=gj: load_sender_avatar(g)))
        if tasks:
            await asyncio.gather(*tasks)

        saved_j.sort(key=lambda g: g["date"] or 0, reverse=True)
        hidden_j.sort(key=lambda g: g["date"] or 0, reverse=True)
        return {
            "ok": True,
            "user": uj,
            "counts": {"saved": len(saved_j), "hidden": len(hidden_j)},
            "gifts": {"saved": saved_j, "hidden": hidden_j if include_hidden else None},
        }
    finally:
        try:
            await client.disconnect()
        except Exception:
            pass


# --------------------------------------------------------------------------
# Демо-данные (режим --mock) — позволяют разрабатывать фронт без Telethon
# --------------------------------------------------------------------------

def mock_profile(query, include_hidden):
    def ts(y, m, d, hh=12):
        return int(datetime(y, m, d, hh, tzinfo=timezone.utc).timestamp())

    vasya = {"id": 4213301, "name": "Vasya", "username": "vasyamain", "avatar": None}
    clown = {"id": 9901, "name": "#cl0wn:]#", "username": None, "avatar": None}
    anon = {"id": None, "name": "Скрытый отправитель", "username": None, "avatar": None}

    def gift(idx, kind, name, stars, emoji, frm, date, text=None,
             hidden=False, num=None, slug=None, convert=None, can_upgrade=False):
        return {
            "key": "mock-%d" % idx,
            "gift_id": "mock-%d" % idx,
            "kind": kind,
            "name": name,
            "stars": stars,
            "emoji": emoji,
            "from": frm,
            "date": ts(*date),
            "text": text,
            "hidden": hidden,
            "num": num,
            "slug": slug,
            "convert_stars": convert,
            "can_upgrade": can_upgrade,
            "img": None,
        }

    saved = [
        gift(1, "regular", "Gift", 25, "🎁", clown, (2026, 11, 21), "ты очень нишевый бро🤫", convert=21, can_upgrade=True),
        gift(2, "regular", "Heart", 15, "💝", vasya, (2026, 11, 24), can_upgrade=True),
        gift(3, "regular", "Heart", 15, "💝", vasya, (2026, 11, 25), can_upgrade=True),
        gift(4, "regular", "Heart", 15, "💝", anon, (2026, 11, 26)),
        gift(5, "regular", "Teddy Bear", 15, "🧸", vasya, (2026, 11, 27), can_upgrade=True),
        gift(6, "regular", "Teddy Bear", 15, "🧸", anon, (2026, 11, 28)),
        gift(7, "regular", "Rose", 25, "🌹", vasya, (2026, 11, 29)),
        gift(8, "regular", "Rose", 25, "🌹", clown, (2026, 11, 30), can_upgrade=True),
        gift(9, "unique", "Plush Pepe", 7048, "🐸", vasya, (2026, 12, 1), num=88, slug="plush-pepe-88"),
    ]
    hidden = [
        gift(10, "regular", "Heart", 15, "💝", anon, (2026, 11, 22), hidden=True),
        gift(11, "regular", "Gift", 25, "🎁", vasya, (2026, 11, 23), hidden=True, convert=21),
    ]
    user = {
        "id": 6668784806,
        "first_name": "5минутдосмерти",
        "last_name": None,
        "name": "5минутдосмерти",
        "username": "vk_only",
        "is_premium": True,
        "photo": None,
        "last_seen": "был(а) 01.12.26",
    }
    uj = {"id": user["id"], "name": user["name"], "username": user["username"], "avatar": None}
    # владелец всех подарков профиля = сам профиль (и для скрытых тоже)
    for gj in saved + hidden:
        gj["owner"] = dict(uj)
    return {
        "ok": True,
        "mock": True,
        "user": user,
        "counts": {"saved": len(saved), "hidden": len(hidden)},
        "gifts": {"saved": saved, "hidden": hidden if include_hidden else None},
    }


# --------------------------------------------------------------------------
# Каталог коллекций / поиск NFT / страница коллекционного подарка
# --------------------------------------------------------------------------

def _rarity(attr):
    """rarity из TL: permille-объект -> проценты, именной класс -> метка."""
    r = getattr(attr, "rarity", None)
    name = type(r).__name__
    if name == "StarGiftAttributeRarity":
        return {"percent": round(int(getattr(r, "permille", 0) or 0) / 10, 1)}
    label = {
        "StarGiftAttributeRarityUncommon": "необычный",
        "StarGiftAttributeRarityRare": "редкий",
        "StarGiftAttributeRarityEpic": "эпический",
        "StarGiftAttributeRarityLegendary": "легендарный",
    }.get(name)
    return {"label": label} if label else {}


def _peer_brief(peer, users_map, chats_map):
    pid = getattr(peer, "user_id", None) or getattr(peer, "channel_id", None) or getattr(peer, "chat_id", None)
    if not pid:
        return None
    ent = users_map.get(pid) or chats_map.get(pid)
    if ent is not None:
        uj = user_json(ent)
        return {"id": pid, "name": uj["name"], "username": uj["username"], "avatar": None}
    return {"id": pid, "name": None, "username": None, "avatar": None}


def unique_full_json(g, users_map, chats_map):
    """Полный JSON StarGiftUnique: атрибуты, владелец, цены, документ картинки."""
    models, patterns, backdrops, original = [], [], [], None
    img_doc = None
    for attr in getattr(g, "attributes", None) or []:
        tn = type(attr).__name__
        if tn == "StarGiftAttributeModel":
            doc = getattr(attr, "document", None)
            if img_doc is None:
                img_doc = doc
            models.append({"name": getattr(attr, "name", None),
                           "emoji": sticker_alt(doc),
                           "doc_id": getattr(doc, "id", None), **_rarity(attr)})
        elif tn == "StarGiftAttributePattern":
            doc = getattr(attr, "document", None)
            patterns.append({"name": getattr(attr, "name", None),
                             "emoji": sticker_alt(doc),
                             "doc_id": getattr(doc, "id", None), **_rarity(attr)})
        elif tn == "StarGiftAttributeBackdrop":
            backdrops.append({"name": getattr(attr, "name", None),
                              "backdrop_id": getattr(attr, "backdrop_id", None),
                              "center_color": getattr(attr, "center_color", None),
                              "edge_color": getattr(attr, "edge_color", None),
                              "pattern_color": getattr(attr, "pattern_color", None),
                              **_rarity(attr)})
        elif tn == "StarGiftAttributeOriginalDetails":
            msg = getattr(attr, "message", None)
            original = {
                "date": _unix(getattr(attr, "date", None)),
                "to": _peer_brief(getattr(attr, "recipient_id", None), users_map, chats_map),
                "from": _peer_brief(getattr(attr, "sender_id", None), users_map, chats_map),
                "text": (getattr(msg, "message", None) or "").strip() or None,
            }

    owner = _peer_brief(getattr(g, "owner_id", None), users_map, chats_map)
    if owner is None and getattr(g, "owner_name", None):
        owner = {"id": None, "name": g.owner_name, "username": None, "avatar": None}
    elif owner and not owner.get("name") and getattr(g, "owner_name", None):
        owner["name"] = g.owner_name

    stars, ton = None, None
    for amt in getattr(g, "resell_amount", None) or []:
        tn = type(amt).__name__
        if tn == "StarsAmount" and (getattr(amt, "amount", 0) or 0) > 0 and stars is None:
            stars = int(amt.amount)
        elif tn == "StarsTonAmount" and (getattr(amt, "amount", 0) or 0) > 0:
            ton = round(int(amt.amount) / 1e9, 3)

    return {
        "token_id": str(getattr(g, "id", 0)),
        "gift_id": str(getattr(g, "gift_id", 0)),
        "title": getattr(g, "title", None) or "Collectible",
        "num": getattr(g, "num", None),
        "slug": getattr(g, "slug", None),
        "issued": getattr(g, "availability_issued", None),
        "total": getattr(g, "availability_total", None),
        "model": models,
        "pattern": patterns,
        "backdrop": backdrops,
        "original": original,
        "owner": owner,
        "stars": stars,
        "ton": ton,
        "img": None,
        "_doc": img_doc,
    }


def _strip_docs(items):
    for it in items:
        it.pop("_doc", None)
    return items


async def _load_images_async(client, items, prefix):
    """Качает превью параллельными батчами: таймаут на каждый файл и общий
    дедлайн. Один документ = одна загрузка (файл кэшируется по doc_id),
    результат присваивается всем элементам с этим документом."""
    async def one(doc, base):
        try:
            return await asyncio.wait_for(save_gift_image(client, doc, base), timeout=20)
        except Exception as exc:
            log("img %s: %r" % (base, exc))
            return None

    todo = {}
    for it in items:
        doc = it.pop("_doc", None)
        if doc is None or it.get("img"):
            continue
        did = getattr(doc, "id", None)
        base = ("m" + str(did)) if did else (prefix + str(it.get("slug") or it.get("token_id") or it.get("gift_id") or "x")[:40])
        entry = todo.setdefault(base, (doc, []))
        entry[1].append(it)

    deadline = time.monotonic() + 40
    entries = list(todo.items())
    BATCH = 8
    for i in range(0, len(entries), BATCH):
        if time.monotonic() > deadline:
            break
        chunk = entries[i:i + BATCH]
        res = await asyncio.gather(*(one(doc, base) for base, (doc, _) in chunk))
        for (base, (_, targets)), url in zip(chunk, res):
            if url:
                for it in targets:
                    it["img"] = url
    return items


async def _connect_for_catalog():
    api_id, api_hash = credentials()
    if not api_id or not api_hash:
        raise WorkerError("no_credentials", "Не заданы api_id/api_hash (config.json)")
    session_name = os.getenv("TG_SESSION", "session")
    session_path = os.path.join(ROOT, session_name + ".session")
    session_string = (os.getenv("TG_SESSION_STRING") or "").strip() or (read_config().get("session_string") or "").strip()
    if not os.path.exists(session_path) and not session_string:
        raise WorkerError("no_session", "Нет session.session в корне и TG_SESSION_STRING")
    from telethon import TelegramClient
    if os.path.exists(session_path):
        client = TelegramClient(session_path, int(api_id), api_hash)
    else:
        from telethon.sessions import StringSession
        client = TelegramClient(StringSession(session_string), int(api_id), api_hash)
    await client.connect()
    if not await client.is_user_authorized():
        await client.disconnect()
        raise WorkerError("session_not_authorized", "Сессия не авторизована")
    return client


async def cmd_collections():
    from telethon.tl.functions.payments import GetStarGiftsRequest
    from telethon.tl.types import StarGiftUnique

    client = await _connect_for_catalog()
    resp = await client(GetStarGiftsRequest(hash=0))
    out = []
    for g in getattr(resp, "gifts", None) or []:
        if type(g).__name__ != "StarGiftUnique":
            continue
        total = getattr(g, "availability_total", None) or 0
        slug = getattr(g, "slug", None)
        if not slug or not total:
            continue  # примеры-превью апгрейда из каталога — не коллекции перепродажи
        coll_id = int(getattr(g, "gift_id", 0) or getattr(g, "id", 0) or 0)
        c = {
            "gift_id": str(coll_id),
            "title": getattr(g, "title", None) or slug,
            "slug": slug,
            "issued": getattr(g, "availability_issued", None),
            "total": total,
            "model": [], "pattern": [], "backdrop": [],
            "img": None, "_doc": None,
        }
        for attr in getattr(g, "attributes", None) or []:
            tn = type(attr).__name__
            if tn == "StarGiftAttributeModel":
                doc = getattr(attr, "document", None)
                if c["_doc"] is None:
                    c["_doc"] = doc
                c["model"].append({"name": getattr(attr, "name", None),
                                   "emoji": sticker_alt(doc),
                                   "doc_id": getattr(doc, "id", None), **_rarity(attr)})
            elif tn == "StarGiftAttributePattern":
                doc = getattr(attr, "document", None)
                c["pattern"].append({"name": getattr(attr, "name", None),
                                     "emoji": sticker_alt(doc),
                                     "doc_id": getattr(doc, "id", None), **_rarity(attr)})
            elif tn == "StarGiftAttributeBackdrop":
                c["backdrop"].append({"name": getattr(attr, "name", None),
                                      "backdrop_id": getattr(attr, "backdrop_id", None),
                                      "center_color": getattr(attr, "center_color", None), **_rarity(attr)})
        out.append(c)
    out.sort(key=lambda c: (c["title"] or "").lower())
    # картинки коллекций нигде не показываются (фильтры = селекты) — раньше
    # скачивание ~130 превью без таймаута валило весь запрос по 60-сек таймауту
    for c in out:
        c.pop("_doc", None)
    await client.disconnect()
    return {"ok": True, "collections": out}


async def cmd_nft(gift_id, model=None, pattern=None, backdrop=None,
                  num=None, limit=30, offset=""):
    from telethon.tl.functions.payments import GetResaleStarGiftsRequest
    from telethon.tl.types import (StarGiftAttributeIdModel, StarGiftAttributeIdPattern,
                                   StarGiftAttributeIdBackdrop)

    client = await _connect_for_catalog()
    attrs = []
    if model:
        attrs.append(StarGiftAttributeIdModel(document_id=int(model)))
    if pattern:
        attrs.append(StarGiftAttributeIdPattern(document_id=int(pattern)))
    if backdrop:
        attrs.append(StarGiftAttributeIdBackdrop(backdrop_id=int(backdrop)))

    rng = None
    if num:
        m = re.fullmatch(r"\s*(\d+)(?:\s*-\s*(\d+))?\s*", str(num))
        if not m:
            raise WorkerError("bad_query", "Номер: 1 или 1-5")
        rng = (int(m.group(1)), int(m.group(2) or m.group(1)))

    users_map, chats_map = {}, {}
    total = 0

    async def query_one(gid, next_off, per=50):
        resp = await client(GetResaleStarGiftsRequest(
            gift_id=int(gid), offset=next_off or "", limit=per,
            sort_by_num=True, attributes=attrs or None,
        ))
        users_map.update({u.id: u for u in getattr(resp, "users", None) or []})
        chats_map.update({c.id: c for c in getattr(resp, "chats", None) or []})
        return resp

    items, next_off, pages = [], (offset or ""), 0

    if gift_id:
        # --- поиск внутри одной коллекции ---
        deadline = time.monotonic() + min(TIME_BUDGET, 25)
        while pages < 6 and time.monotonic() < deadline:
            resp = await query_one(gift_id, next_off)
            total = int(getattr(resp, "count", 0) or 0)
            for g in getattr(resp, "gifts", None) or []:
                item = unique_full_json(g, users_map, chats_map)
                if rng and not (rng[0] <= (item.get("num") or 0) <= rng[1]):
                    continue
                items.append(item)
                if len(items) >= limit:
                    break
            next_off = getattr(resp, "next_offset", None) or ""
            pages += 1
            if len(items) >= limit or not next_off:
                break
    else:
        # --- поиск по ВСЕМ коллекциям Telegram ---
        catalog = await _get_catalog(client)
        # если выбран атрибут — ищем только коллекции, где он встречается
        targets = catalog
        if model:
            targets = [c for c in catalog if int(model) in c["models"]]
        if pattern:
            targets = [c for c in targets if int(pattern) in c["patterns"]]
        if backdrop:
            targets = [c for c in targets if int(backdrop) in c["backdrops"]]

        deadline = time.monotonic() + min(TIME_BUDGET, 25)
        batch = 6  # параллельные запросы
        for i in range(0, len(targets), batch):
            if time.monotonic() > deadline or len(items) >= limit:
                break
            chunk = targets[i:i + batch]
            results = await asyncio.gather(
                *[query_one(c["gift_id"], "", per=max(limit, 20)) for c in chunk],
                return_exceptions=True,
            )
            for c, resp in zip(chunk, results):
                if isinstance(resp, Exception):
                    log("resale %s: %r" % (c["title"], resp))
                    continue
                total += int(getattr(resp, "count", 0) or 0)
                for g in getattr(resp, "gifts", None) or []:
                    item = unique_full_json(g, users_map, chats_map)
                    if rng and not (rng[0] <= (item.get("num") or 0) <= rng[1]):
                        continue
                    item["collection"] = c["title"]
                    items.append(item)

        items = items[:limit]
        items.sort(key=lambda x: (x.get("ton") if x.get("ton") is not None else 1e9, x.get("num") or 0))

    await _load_images_async(client, items, "n")
    await client.disconnect()
    return {"ok": True, "count": total or len(items), "items": items,
            "next_offset": next_off if gift_id else ""}


# кэш каталога в памяти процесса
_CATALOG = None
_DOCS = {}


async def _get_catalog(client):
    """Каталог всех NFT-коллекций Telegram (кэшируется)."""
    global _CATALOG, _DOCS
    if _CATALOG is not None:
        return _CATALOG
    from telethon.tl.functions.payments import GetStarGiftsRequest
    from telethon.tl.types import StarGiftUnique

    resp = await client(GetStarGiftsRequest(hash=0))
    out = []
    for g in getattr(resp, "gifts", None) or []:
        if type(g).__name__ != "StarGiftUnique":
            continue
        if not getattr(g, "slug", None) or not (getattr(g, "availability_total", None) or 0):
            continue  # превью-примеры апгрейда — не коллекции перепродажи
        c = {
            "gift_id": str(int(getattr(g, "gift_id", 0) or getattr(g, "id", 0) or 0)),
            "title": getattr(g, "title", None) or g.slug,
            "slug": g.slug,
            "models": set(), "patterns": set(), "backdrops": set(),
        }
        for attr in getattr(g, "attributes", None) or []:
            tn = type(attr).__name__
            if tn == "StarGiftAttributeModel":
                doc = getattr(attr, "document", None)
                did = int(getattr(doc, "id", 0) or 0)
                if did:
                    c["models"].add(did)
                    _DOCS[did] = doc  # для ленивой догрузки картинок (/api/img)
            elif tn == "StarGiftAttributePattern":
                c["patterns"].add(int(getattr(getattr(attr, "document", None), "id", 0) or 0))
            elif tn == "StarGiftAttributeBackdrop":
                c["backdrops"].add(int(getattr(attr, "backdrop_id", 0) or 0))
        c["models"].discard(0)
        c["patterns"].discard(0)
        c["backdrops"].discard(0)
        out.append(c)
    out.sort(key=lambda c: c["title"].lower())
    _CATALOG = out
    return out


async def cmd_img(doc_id):
    """URL картинки модели по doc_id — ленивая догрузка для плиток и шапки."""
    client = await _connect_for_catalog()
    await _get_catalog(client)
    doc = _DOCS.get(int(doc_id))
    if doc is None:
        await client.disconnect()
        raise WorkerError("not_found", "Документ %s не найден в каталоге Telegram" % doc_id)
    try:
        url = await asyncio.wait_for(
            save_gift_image(client, doc, "m" + str(doc_id)), timeout=25)
    finally:
        await client.disconnect()
    if not url:
        raise WorkerError("img_failed", "Не удалось скачать картинку")
    return {"ok": True, "url": url}


def _unix(v):
    """Telethon отдаёт поля-даты как datetime -> json default=str даёт строку,
    из-за неё фронт показывал NaN. Приводим всё к unix-секундам."""
    if v is None:
        return None
    if isinstance(v, datetime):
        return int(v.timestamp())
    try:
        return int(v)
    except (TypeError, ValueError):
        return None


def _nano_ton(v, currency=None):
    if v is None:
        return None
    v = int(v)
    # нанотоны бывают только у TON; у других валют (например RUB) — обычные целые
    if (currency is None or currency == "TON") and v >= 10_000_000:
        return round(v / 1e9, 3)
    return v


async def cmd_nft_info(slug):
    from telethon.tl.functions.payments import (GetUniqueStarGiftRequest,
                                                GetUniqueStarGiftValueInfoRequest)
    client = await _connect_for_catalog()
    resp = await client(GetUniqueStarGiftRequest(slug=str(slug)))
    users_map = {u.id: u for u in getattr(resp, "users", None) or []}
    chats_map = {c.id: c for c in getattr(resp, "chats", None) or []}
    g = getattr(resp, "gift", None)
    if g is None:
        raise WorkerError("not_found", "Подарок не найден: %s" % slug)
    data = unique_full_json(g, users_map, chats_map)
    await _load_images_async(client, [data], "n")

    try:
        vi = await client(GetUniqueStarGiftValueInfoRequest(slug=str(slug)))
        cur = getattr(vi, "currency", None)
        data["value"] = {
            "currency": cur,
            "value": _nano_ton(getattr(vi, "value", None), cur),
            "floor": _nano_ton(getattr(vi, "floor_price", None), cur),
            "average": _nano_ton(getattr(vi, "average_price", None), cur),
            "listed": getattr(vi, "listed_count", None),
            # история из Telegram/Fragment: первичная продажа, последняя продажа,
            # текущее предложение на Fragment
            "initial_sale": {
                "date": _unix(getattr(vi, "initial_sale_date", None)),
                "stars": getattr(vi, "initial_sale_stars", None),
                "ton": _nano_ton(getattr(vi, "initial_sale_price", None), cur),
            },
            "last_sale": {
                "date": _unix(getattr(vi, "last_sale_date", None)),
                "ton": _nano_ton(getattr(vi, "last_sale_price", None), cur),
                "on_fragment": bool(getattr(vi, "last_sale_on_fragment", None)),
            },
            "fragment": {
                "listed": getattr(vi, "fragment_listed_count", None),
                "url": getattr(vi, "fragment_listed_url", None),
            },
        }
    except Exception as exc:
        log("value info: %r" % exc)
        data["value"] = None

    await client.disconnect()
    return {"ok": True, "gift": data[0] if isinstance(data, list) else data}


# --------------------------------------------------------------------------
# MOCK: каталог / поиск NFT / страница подарка
# --------------------------------------------------------------------------

def mock_collections():
    def coll(gid, title, slug, emoji, issued, total, color):
        return {
            "gift_id": str(gid), "title": title, "slug": slug,
            "issued": issued, "total": total,
            "model": [{"name": "Friend In Me", "emoji": emoji, "doc_id": 5300 + gid, "percent": 2.5}],
            "pattern": [{"name": "Shako", "emoji": "🎩", "doc_id": 6400 + gid, "percent": 0.5}],
            "backdrop": [{"name": "Turquoise", "backdrop_id": 700 + gid,
                          "center_color": color, "percent": 1.2}],
            "img": None,
        }

    return {"ok": True, "mock": True, "collections": [
        coll(530001, "Fresh Socks", "fresh-socks", "🧦", 166314, 200509, 0x2FA88F),
        coll(530002, "Plush Pepe", "plush-pepe", "🐸", 8888, 9999, 0x4F8A3D),
        coll(530003, "Crystal Ball", "crystal-ball", "🔮", 152300, 300000, 0x5F6FBF),
    ]}


def mock_nft(gift_id, num=None, limit=30):
    n0, n1 = 1, 1 << 30
    if num:
        m = re.fullmatch(r"\s*(\d+)(?:\s*-\s*(\d+))?\s*", str(num))
        if m:
            n0, n1 = int(m.group(1)), int(m.group(2) or m.group(1))
    titles = {"530001": ("Fresh Socks", "🧦", 0x2FA88F),
              "530002": ("Plush Pepe", "🐸", 0x4F8A3D),
              "530003": ("Crystal Ball", "🔮", 0x5F6FBF)}
    owners = [
        {"id": 6668784806, "name": "sadly", "username": "vk_only", "avatar": None},
        {"id": 4213301, "name": "Vasya", "username": "vasyamain", "avatar": None},
        {"id": None, "name": "hidden_owner", "username": None, "avatar": None},
        {"id": 9901, "name": "#cl0wn:]#", "username": None, "avatar": None},
    ]
    # без коллекции — ищем по всем (смешиваем коллекции и владельцев)
    keys = [str(gift_id)] if gift_id else list(titles.keys())
    items = []
    n = max(n0, 63390)
    idx = 0
    while len(items) < min(limit, 12) and n <= min(n1, n + 400):
        gid = keys[idx % len(keys)]
        title, emoji, color = titles.get(gid, ("Fresh Socks", "🧦", 0x2FA88F))
        items.append({
            "token_id": str(5902273761880500000 + n),
            "gift_id": gid,
            "title": title,
            "num": n,
            "slug": "%s-%d" % (title.lower().replace(" ", "-"), n),
            "collection": None if gift_id else title,
            "issued": 166314, "total": 200509,
            "model": [{"name": "Friend In Me", "emoji": emoji, "doc_id": 5300, "percent": 2.5}],
            "pattern": [{"name": "Shako", "emoji": "🎩", "doc_id": 6400, "percent": 0.5}],
            "backdrop": [{"name": "Turquoise", "backdrop_id": 700,
                          "center_color": color, "edge_color": 0x24614E,
                          "pattern_color": 0x1E5B4A, "percent": 1.2}],
            "original": None,
            "owner": owners[idx % len(owners)],
            "stars": 51, "ton": round(5 + (n % 30) / 10, 2),
            "img": None,
        })
        n += max(1, (n1 - n0) // 12)
        idx += 1
    items.sort(key=lambda x: (x.get("ton"), x.get("num") or 0)) if not gift_id else None
    return {"ok": True, "mock": True, "count": 166314, "items": items, "next_offset": ""}


def mock_nft_info(slug):
    base = mock_nft(530001, num=63396, limit=1)["items"][0]
    base["slug"] = slug
    base["value"] = {
        "currency": "TON", "value": 6.19, "floor": 5.44, "average": 6.02,
        "listed": 1221,
        "initial_sale": {"date": 1740873600, "stars": 25, "ton": 0.04},
        "last_sale": {"date": 1791664800, "ton": 5.92, "on_fragment": True},
        "fragment": {"listed": 1, "url": "https://fragment.com/ugift/" + slug},
    }
    base["original"] = {
        "date": 1740873600,
        "to": {"id": 6668784806, "name": "sadly", "username": "vk_only", "avatar": None},
        "from": None, "text": None,
    }
    return {"ok": True, "mock": True, "gift": base}


# --------------------------------------------------------------------------

def main():
    try:
        sys.stdout.reconfigure(encoding="utf-8")
        sys.stderr.reconfigure(encoding="utf-8")
    except Exception:
        pass

    ap = argparse.ArgumentParser(description="Telethon worker: профиль + подарки + NFT")
    ap.add_argument("command", choices=["profile", "collections", "nft", "nft-info", "img"], help="что сделать")
    ap.add_argument("--query", help="@username, telegram id или ссылка t.me (для profile)")
    ap.add_argument("--hidden", action="store_true", help="запросить и скрытые (unsaved) подарки")
    ap.add_argument("--gift_id", help="id коллекции (для nft)")
    ap.add_argument("--model", help="document_id модели (фильтр)")
    ap.add_argument("--pattern", help="document_id узора (фильтр)")
    ap.add_argument("--backdrop", help="backdrop_id фона (фильтр)")
    ap.add_argument("--num", help="номер экземпляра: 1 или 1-5")
    ap.add_argument("--limit", type=int, default=30)
    ap.add_argument("--offset", default="")
    ap.add_argument("--slug", help="slug подарка (для nft-info)")
    ap.add_argument("--doc", help="document_id модели (для img)")
    ap.add_argument("--mock", action="store_true", help="демо-данные без подключения к Telegram")
    args = ap.parse_args()

    try:
        if args.command == "profile":
            if not args.query:
                raise WorkerError("bad_query", "Для profile нужен --query")
            payload = mock_profile(args.query, args.hidden) if args.mock else asyncio.run(cmd_profile(args.query, args.hidden))
        elif args.command == "collections":
            payload = mock_collections() if args.mock else asyncio.run(cmd_collections())
        elif args.command == "nft":
            payload = (mock_nft(args.gift_id, num=args.num, limit=args.limit) if args.mock
                       else asyncio.run(cmd_nft(args.gift_id, model=args.model, pattern=args.pattern,
                                                backdrop=args.backdrop, num=args.num,
                                                limit=args.limit, offset=args.offset)))
        elif args.command == "nft-info":
            if not args.slug:
                raise WorkerError("bad_query", "Для nft-info нужен --slug")
            payload = mock_nft_info(args.slug) if args.mock else asyncio.run(cmd_nft_info(args.slug))
        else:  # img
            if not args.doc:
                raise WorkerError("bad_query", "Для img нужен --doc")
            payload = {"ok": True, "url": None} if args.mock else asyncio.run(cmd_img(args.doc))
        emit(payload)
    except WorkerError as exc:
        emit({"ok": False, "error": exc.code, "message": exc.message})
    except Exception as exc:
        log("worker crashed: %r" % exc)
        emit({"ok": False, "error": "worker_error", "message": str(exc) or type(exc).__name__})


if __name__ == "__main__":
    main()
