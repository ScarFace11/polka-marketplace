"""Отправка сообщений в Telegram через Bot API и локальные настройки бота."""
from __future__ import annotations

import json
import os
import re
import threading
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime
from pathlib import Path

CONFIG_FILE = "telegram.json"
CACHE_FILE = "telegram_cache.json"
_CACHE_LOCK = threading.RLock()
TOKEN_RE = re.compile(r"^\d+:[A-Za-z0-9_-]{20,}$")
CHAT_RE = re.compile(r"^(-?\d+|@[A-Za-z0-9_]{5,32})$")
TIME_RE = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")
DEFAULT_DAILY_TIME = "09:00"
API_TIMEOUT = 10


class TelegramError(RuntimeError):
    """Telegram недоступен или отклонил запрос."""


def _as_bool(value) -> bool:
    return value is True or str(value).strip().lower() in {"1", "true", "on", "yes"}


def load_config(data_dir) -> dict:
    cfg = {
        "bot_token": "",
        "chat_id": "",
        "daily_enabled": False,
        "daily_time": DEFAULT_DAILY_TIME,
        "last_daily_date": "",
    }
    path = Path(data_dir) / CONFIG_FILE
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raw = {}
    if isinstance(raw, dict):
        cfg["bot_token"] = str(raw.get("bot_token") or "").strip()
        cfg["chat_id"] = str(raw.get("chat_id") or "").strip()
        cfg["daily_enabled"] = _as_bool(raw.get("daily_enabled", False))
        daily_time = str(raw.get("daily_time") or DEFAULT_DAILY_TIME).strip()
        if TIME_RE.fullmatch(daily_time):
            cfg["daily_time"] = daily_time
        cfg["last_daily_date"] = str(raw.get("last_daily_date") or "").strip()
    if not cfg["bot_token"]:
        cfg["bot_token"] = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    if not cfg["chat_id"]:
        cfg["chat_id"] = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
    return cfg


def save_config(
    data_dir,
    bot_token: str,
    chat_id: str,
    daily_enabled: bool = False,
    daily_time: str = DEFAULT_DAILY_TIME,
    last_daily_date: str = "",
) -> None:
    path = Path(data_dir) / CONFIG_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".json.tmp")
    if not TIME_RE.fullmatch(daily_time or ""):
        daily_time = DEFAULT_DAILY_TIME
    payload = {
        "bot_token": bot_token,
        "chat_id": chat_id,
        "daily_enabled": bool(daily_enabled),
        "daily_time": daily_time,
        "last_daily_date": last_daily_date,
    }
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)
    try:
        path.chmod(0o600)
    except OSError:
        pass


def mark_daily_sent(data_dir, day: str) -> None:
    cfg = load_config(data_dir)
    save_config(
        data_dir, cfg["bot_token"], cfg["chat_id"],
        cfg["daily_enabled"], cfg["daily_time"], day,
    )


def load_cache(data_dir) -> dict:
    """Последние успешные сводки и товары — запасной ответ, если CSV недоступен."""
    path = Path(data_dir) / CACHE_FILE
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raw = {}
    if not isinstance(raw, dict):
        raw = {}
    summary_raw = raw.get("summary")
    summary = None
    if isinstance(summary_raw, dict) and str(summary_raw.get("text") or "").strip():
        summary = {
            "text": str(summary_raw.get("text") or ""),
            "saved_at": str(summary_raw.get("saved_at") or "").strip(),
        }
    products = {}
    products_raw = raw.get("products")
    if isinstance(products_raw, dict):
        for pid, entry in products_raw.items():
            if isinstance(entry, dict) and str(entry.get("text") or "").strip():
                products[str(pid)] = {
                    "name": str(entry.get("name") or "").strip(),
                    "marketplace": str(entry.get("marketplace") or "").strip(),
                    "text": str(entry.get("text") or ""),
                    "saved_at": str(entry.get("saved_at") or "").strip(),
                }
    catalog = None
    catalog_raw = raw.get("catalog")
    if isinstance(catalog_raw, dict) and isinstance(catalog_raw.get("items"), list):
        items = []
        for item in catalog_raw["items"]:
            if isinstance(item, dict) and isinstance(item.get("id"), int):
                items.append({
                    "id": item["id"],
                    "name": str(item.get("name") or "").strip(),
                    "marketplace": str(item.get("marketplace") or "").strip(),
                })
        if items:
            catalog = {"items": items, "saved_at": str(catalog_raw.get("saved_at") or "").strip()}
    return {"summary": summary, "products": products, "catalog": catalog}


def save_cache(data_dir, cache: dict) -> None:
    path = Path(data_dir) / CACHE_FILE
    try:
        with _CACHE_LOCK:
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(cache, ensure_ascii=False, indent=2), encoding="utf-8")
            os.replace(tmp, path)
    except OSError:
        # Кэш — необязательная страховка: из-за него не должны ломаться сводки.
        pass


def cache_summary(data_dir, text: str, saved_at: str | None = None) -> None:
    with _CACHE_LOCK:
        cache = load_cache(data_dir)
        cache["summary"] = {
            "text": text[:4000],
            "saved_at": saved_at or datetime.now().isoformat(timespec="seconds"),
        }
        save_cache(data_dir, cache)


def cache_catalog(data_dir, products: list[dict], saved_at: str | None = None) -> None:
    with _CACHE_LOCK:
        cache = load_cache(data_dir)
        cache["catalog"] = {
            "items": [
                {"id": p["id"], "name": p["name"], "marketplace": p["marketplace"]}
                for p in products
            ],
            "saved_at": saved_at or datetime.now().isoformat(timespec="seconds"),
        }
        save_cache(data_dir, cache)


def cache_product(
    data_dir, pid: int, name: str, marketplace: str, text: str, saved_at: str | None = None,
) -> None:
    with _CACHE_LOCK:
        cache = load_cache(data_dir)
        cache["products"][str(pid)] = {
            "name": name,
            "marketplace": marketplace,
            "text": text[:4000],
            "saved_at": saved_at or datetime.now().isoformat(timespec="seconds"),
        }
        save_cache(data_dir, cache)


def format_cache_time(saved_at: str) -> str:
    try:
        return datetime.fromisoformat(saved_at).strftime("%d.%m.%Y %H:%M")
    except (TypeError, ValueError):
        return saved_at or "неизвестно"


def validate(token: str, chat_id: str, daily_enabled: bool = False, daily_time: str = DEFAULT_DAILY_TIME) -> list[str]:
    errors: list[str] = []
    if not token:
        errors.append("Укажите токен бота от @BotFather.")
    elif not TOKEN_RE.fullmatch(token):
        errors.append("Токен бота выглядит неверно: ожидается вид 123456789:AA… .")
    if not chat_id:
        errors.append("Укажите chat_id получателя.")
    elif not CHAT_RE.fullmatch(chat_id):
        errors.append("chat_id — числовой ID (например 123456789 или -100…) либо @имя_канала.")
    if daily_time and not TIME_RE.fullmatch(daily_time):
        errors.append("Время ежедневной отправки укажите в формате ЧЧ:ММ, например 09:30.")
    if daily_enabled and (not token or not chat_id):
        errors.append("Чтобы включить ежедневную отправку, укажите токен бота и chat_id.")
    return errors


def is_configured(cfg: dict) -> bool:
    return bool(cfg.get("bot_token") and cfg.get("chat_id"))


def due_daily(cfg: dict, now: datetime | None = None) -> bool:
    """Пора ли отправлять ежедневную сводку по локальному времени компьютера."""
    now = now or datetime.now()
    if not is_configured(cfg) or not cfg.get("daily_enabled"):
        return False
    daily_time = str(cfg.get("daily_time") or "")
    if not TIME_RE.fullmatch(daily_time):
        return False
    if now.strftime("%H:%M") < daily_time:
        return False
    return cfg.get("last_daily_date") != now.date().isoformat()


def _friendly(description: str, code: int) -> str:
    low = (description or "").lower()
    if code == 401 or "unauthorized" in low:
        return "Токен бота неверный или отозван — проверьте его в @BotFather."
    if "chat not found" in low:
        return "Чат не найден: проверьте chat_id и напишите боту /start."
    if "bot was blocked" in low:
        return "Бот заблокирован получателем — разблокируйте его в Telegram."
    if "terminated by other" in low:
        return "Тот же токен бота уже используется другим запущенным экземпляром."
    if description:
        return f"Telegram отклонил запрос: {description}"
    return f"Telegram отклонил запрос (код {code})."


def _call(token: str, method: str, payload: dict | None = None, query: dict | None = None, timeout: int = API_TIMEOUT):
    url = f"https://api.telegram.org/bot{token}/{method}"
    if payload is not None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(url, data=body, headers={"Content-Type": "application/json"}, method="POST")
    else:
        if query:
            url += "?" + urllib.parse.urlencode(query)
        req = urllib.request.Request(url, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read()
    except urllib.error.HTTPError as exc:
        try:
            description = json.loads(exc.read()).get("description", "")
        except (ValueError, OSError):
            description = ""
        raise TelegramError(_friendly(str(description), exc.code)) from exc
    except (urllib.error.URLError, OSError) as exc:
        raise TelegramError(f"Нет связи с Telegram: {exc}") from exc
    try:
        data = json.loads(raw)
    except ValueError as exc:
        raise TelegramError("Telegram вернул неожиданный ответ.") from exc
    if not data.get("ok"):
        raise TelegramError(_friendly(str(data.get("description", "")), 400))
    return data.get("result")


def send_message(token: str, chat_id: str, text: str, reply_markup: dict | None = None):
    payload = {
        "chat_id": chat_id,
        "text": text[:4096],
        "disable_web_page_preview": True,
    }
    if reply_markup is not None:
        payload["reply_markup"] = reply_markup
    return _call(token, "sendMessage", payload)


def edit_message_text(
    token: str, chat_id: str, message_id: int, text: str, reply_markup: dict | None = None,
):
    payload = {
        "chat_id": chat_id,
        "message_id": int(message_id),
        "text": text[:4096],
        "disable_web_page_preview": True,
    }
    if reply_markup is not None:
        payload["reply_markup"] = reply_markup
    return _call(token, "editMessageText", payload)


def get_updates(token: str, offset: int | None = None, timeout: int = 20) -> list[dict]:
    query = {
        "timeout": int(timeout),
        "allowed_updates": json.dumps(["message", "callback_query"]),
    }
    if offset is not None:
        query["offset"] = int(offset)
    result = _call(token, "getUpdates", query=query, timeout=int(timeout) + API_TIMEOUT)
    return result if isinstance(result, list) else []


def answer_callback_query(token: str, callback_query_id: str, text: str = "") -> None:
    payload = {"callback_query_id": callback_query_id}
    if text:
        payload["text"] = text[:200]
    _call(token, "answerCallbackQuery", payload)
