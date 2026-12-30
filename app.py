"""Веб-приложение: учёт товаров маркетплейса, прибыль, риски и подсказки."""
from __future__ import annotations

import hashlib
import html
import mimetypes
import os
import sys
import threading
import time
from datetime import date, datetime
from decimal import Decimal, ROUND_HALF_UP
from pathlib import Path

from flask import (
    Flask, Response, abort, flash, jsonify, redirect, render_template,
    request, send_from_directory, url_for,
)

import metrics as calc
import storage
import telegram
from storage import StorageError

UPLOADS_DIR = "uploads"
# В Python 3.10 на Windows MIME для .webp не зарегистрирован — send_from_directory отдал бы octet-stream.
mimetypes.add_type("image/webp", ".webp")
ALLOWED_PHOTO_EXT = {".jpg", ".jpeg", ".png", ".webp", ".gif"}
MAX_PHOTO_BYTES = 5 * 1024 * 1024
PLACEHOLDER_PALETTE = [
    ("#d9e8dd", "#12523a"),
    ("#e6e0f0", "#4b3a75"),
    ("#f3e3cf", "#7a4a12"),
    ("#d9e4f0", "#1f4a73"),
    ("#f0dde2", "#7a3145"),
]


def _format_number(value, places: int) -> str:
    d = Decimal(value).quantize(Decimal(1).scaleb(-places), rounding=ROUND_HALF_UP)
    sign = "−" if d < 0 else ""
    whole, _, frac = f"{abs(d):f}".partition(".")
    groups = []
    while len(whole) > 3:
        groups.insert(0, whole[-3:])
        whole = whole[:-3]
    groups.insert(0, whole)
    out = sign + "\u00a0".join(groups)
    if places:
        out += "," + frac
    return out


def _fmt_money(value, places: int = 2) -> str:
    return _format_number(value, places) + " ₽"


def _fmt_pct(value) -> str:
    return "—" if value is None else _format_number(value, 1) + "%"


def placeholder_svg(name: str, seed: str = "") -> str:
    initials = "".join(word[0].upper() for word in name.split()[:2]) or "?"
    digest = hashlib.md5((seed or name or "?").encode("utf-8")).hexdigest()
    bg, fg = PLACEHOLDER_PALETTE[int(digest, 16) % len(PLACEHOLDER_PALETTE)]
    return (
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 160 160" role="img">'
        f'<rect width="160" height="160" fill="{bg}"/>'
        f'<circle cx="132" cy="26" r="44" fill="{fg}" opacity="0.08"/>'
        f'<text x="80" y="98" text-anchor="middle" font-family="Georgia, serif" '
        f'font-size="54" font-weight="700" fill="{fg}">{html.escape(initials)}</text>'
        "</svg>"
    )


def _photo_error(file_storage) -> str | None:
    if not file_storage or not file_storage.filename:
        return None
    ext = Path(file_storage.filename).suffix.lower()
    if ext not in ALLOWED_PHOTO_EXT:
        return "Фото: подходят только JPG, PNG, WEBP или GIF."
    file_storage.stream.seek(0, os.SEEK_END)
    size = file_storage.stream.tell()
    file_storage.stream.seek(0)
    if size > MAX_PHOTO_BYTES:
        return "Фото: файл больше 5 МБ."
    return None


def _save_photo(data_dir: str, pid: int, file_storage) -> str:
    # shortcut: проверяются расширение и размер, содержимое файла — нет; для публичного доступа добавить проверку сигнатур
    uploads = Path(data_dir) / UPLOADS_DIR
    uploads.mkdir(parents=True, exist_ok=True)
    ext = Path(file_storage.filename).suffix.lower()
    filename = f"product-{pid}-{time.time_ns()}{ext}"
    file_storage.save(uploads / filename)
    return filename


def _delete_photo(data_dir: str, filename: str) -> None:
    if not filename or Path(filename).name != filename:
        return
    try:
        (Path(data_dir) / UPLOADS_DIR / filename).unlink()
    except OSError:
        # файл может быть занят браузером/антивирусом на Windows — не роняем сохранение товара
        pass


def _dashboard(data_dir: str) -> dict:
    products = storage.read_products(data_dir)
    history = storage.read_history(data_dir)
    today = date.today()
    by_product: dict[int, list[dict]] = {}
    monthly: dict[str, dict] = {}
    for h in history:
        by_product.setdefault(h["product_id"], []).append(h)
        entry = monthly.setdefault(h["month"], {"revenue": Decimal(0), "units": 0})
        entry["revenue"] += h["revenue"]
        entry["units"] += h["sold_qty"]
    for items in by_product.values():
        items.sort(key=lambda h: h["month"])

    rows = []
    totals = {"revenue": Decimal(0), "profit": Decimal(0), "ad_spend": Decimal(0)}
    risky = 0
    has_danger = False
    for p in products:
        items = by_product.get(p["id"], [])
        m = calc.calculate(p, today, items)
        adv = calc.advice(p, m, items)
        risks = [a for a in adv if a["level"] != "ok"]
        rows.append({"p": p, "m": m, "advice": adv, "risks": risks})
        totals["revenue"] += m["revenue"]
        totals["profit"] += m["profit"]
        totals["ad_spend"] += p["ad_spend"]
        if risks:
            risky += 1
            if any(a["level"] == "danger" for a in risks):
                has_danger = True
    months = [(month, monthly[month]) for month in sorted(monthly)]
    prev_revenue = None
    for _, info in months:
        info["change_pct"] = (
            (info["revenue"] - prev_revenue) / prev_revenue * Decimal(100)
            if prev_revenue else None
        )
        prev_revenue = info["revenue"]
    return {
        "rows": rows,
        "totals": totals,
        "risky": risky,
        "has_danger": has_danger,
        "months": months,
        "count": len(products),
    }


def _telegram_status(product: dict) -> str:
    parts = []
    if not product.get("active", True):
        parts.append("не в продаже")
    stock = product.get("stock_qty")
    if stock is not None and int(stock) <= 0:
        parts.append("нет в наличии")
    return ", ".join(parts)


def _has_danger(risks: list[dict]) -> bool:
    return any(a.get("level") == "danger" for a in risks)


def _telegram_report(data: dict) -> str:
    danger = warn = normal = 0
    for r in data["rows"]:
        if not r["risks"]:
            normal += 1
        elif _has_danger(r["risks"]):
            danger += 1
        else:
            warn += 1
    lines = [
        "Полка — сводка по товарам",
        f"Товаров: {data['count']} · с рисками: {danger + warn}",
        f"Выручка: {_fmt_money(data['totals']['revenue'], 0)}",
        f"Прибыль: {_fmt_money(data['totals']['profit'], 0)}",
        f"Реклама: {_fmt_money(data['totals']['ad_spend'], 0)}",
        "",
        f"🔴 Риски: {danger}",
        f"🟡 Рекомендации: {warn}",
        f"🟢 Нормальные: {normal}",
    ]
    status_rows = [r for r in data["rows"] if _telegram_status(r["p"])]
    if status_rows:
        lines += ["", "Статусы товаров:"]
        for r in status_rows:
            p = r["p"]
            lines.append(f"• {p['name']} ({p['marketplace']}) — {_telegram_status(p)}")
    return _truncate_telegram("\n".join(lines))


def _truncate_telegram(text: str) -> str:
    return text if len(text) <= 4000 else text[:4000].rstrip() + "\n… Сводка обрезана."


TELEGRAM_PRODUCTS_PER_PAGE = 5


def _menu_keyboard() -> dict:
    return {"inline_keyboard": [
        [{"text": "📊 Общая сводка", "callback_data": "report"}],
        [
            {"text": "📦 Выбрать товар", "callback_data": "products"},
            {"text": "⚠️ Проблемные", "callback_data": "problems"},
        ],
    ]}


def _product_keyboard(
    back_action: str = "products", page: int = 1, nav: list[dict] | None = None,
) -> dict:
    rows = []
    if nav:
        rows.append(nav)
    if back_action == "problems":
        rows.append([{"text": "⬅️ К проблемным", "callback_data": f"problems:{page}"}])
    else:
        rows.append([{"text": "⬅️ К списку товаров", "callback_data": "products"}])
    rows.append([{"text": "📊 Общая сводка", "callback_data": "report"}])
    return {"inline_keyboard": rows}


def _action_page(action: str) -> int:
    try:
        return max(int(action.split(":", 1)[1]), 1)
    except (IndexError, ValueError):
        return 1


def _products_keyboard(
    products: list[dict], action: str = "products", page: int = 1,
    markers: dict[int, str] | None = None,
) -> tuple[dict, int, int]:
    pages = max(1, (len(products) + TELEGRAM_PRODUCTS_PER_PAGE - 1) // TELEGRAM_PRODUCTS_PER_PAGE)
    page = min(max(page, 1), pages)
    start = (page - 1) * TELEGRAM_PRODUCTS_PER_PAGE
    rows = []
    for p in products[start:start + TELEGRAM_PRODUCTS_PER_PAGE]:
        marker = (markers or {}).get(p["id"], "")
        title = f"{marker}{p['name'][:40]} · {p['marketplace']}"[:60]
        data = f"p:{p['id']}:problems:{page}" if action == "problems" else f"p:{p['id']}"
        rows.append([{"text": title, "callback_data": data}])
    nav = []
    if page > 1:
        nav.append({"text": "⬅️ Назад", "callback_data": f"{action}:{page - 1}"})
    if page < pages:
        nav.append({"text": "Вперёд ➡️", "callback_data": f"{action}:{page + 1}"})
    if nav:
        rows.append(nav)
    rows.append([{"text": "🏠 В меню", "callback_data": "menu"}])
    return {"inline_keyboard": rows}, page, pages


def _problem_products(data_dir: str) -> tuple[list[dict], dict[int, str]]:
    risky = [r for r in _dashboard(data_dir)["rows"] if r["risks"]]
    risky.sort(key=lambda r: (not _has_danger(r["risks"]), -len(r["risks"])))
    markers = {
        r["p"]["id"]: ("🔴 " if _has_danger(r["risks"]) else "🟡 ")
        for r in risky
    }
    return [r["p"] for r in risky], markers


def _product_action_context(action: str) -> tuple[int | None, str, int]:
    parts = action.split(":")
    try:
        pid = int(parts[1])
    except (IndexError, ValueError):
        pid = None
    if len(parts) > 3 and parts[2] == "problems":
        return pid, "problems", _action_page(f"x:{parts[3]}")
    return pid, "", 1


def _problem_product_keyboard(products: list[dict], pid: int, page: int) -> dict:
    index = next((i for i, p in enumerate(products) if p["id"] == pid), None)
    nav: list[dict] = []
    if index is not None:
        if index > 0:
            prev = products[index - 1]
            prev_page = (index - 1) // TELEGRAM_PRODUCTS_PER_PAGE + 1
            nav.append({
                "text": "⬅️ Предыдущий",
                "callback_data": f"p:{prev['id']}:problems:{prev_page}",
            })
        if index + 1 < len(products):
            nxt = products[index + 1]
            next_page = (index + 1) // TELEGRAM_PRODUCTS_PER_PAGE + 1
            nav.append({
                "text": "Следующий ➡️",
                "callback_data": f"p:{nxt['id']}:problems:{next_page}",
            })
    return _product_keyboard("problems", page, nav)


def _telegram_product_report(product: dict, history: list[dict], today: date | None = None) -> str:
    m = calc.calculate(product, today, history)
    status = _telegram_status(product) or "в продаже"
    daily = "—" if m["daily_sales"] is None else f"{_format_number(m['daily_sales'], 2)} шт./день"
    if m["stock_days"] is None:
        stock_days = "—"
    elif m["stock_days"] < 1:
        stock_days = "меньше дня"
    else:
        stock_days = f"{_format_number(m['stock_days'], 0)} дн."
    lines = [
        f"Полка — товар: {product['name']}",
        f"{product['marketplace']} · {status}",
        "",
        f"Цена: {_fmt_money(product['price'], 0)} · после комиссии: {_fmt_money(product['price_after_commission'], 0)}",
        f"Продано: {product['sold_qty']} шт. · остаток: {product['stock_qty']} шт.",
        f"Выручка: {_fmt_money(m['revenue'], 0)}",
        f"Прибыль: {_fmt_money(m['profit'], 0)} · маржа: {_fmt_pct(m['margin'])}",
        f"Реклама: {_fmt_money(m['ad'], 0)} · ДРР: {_fmt_pct(m['ad_share'])}",
        f"Спрос: {daily} · хватит запаса: {stock_days}",
        "",
        "Риски и что улучшить:",
    ]
    for a in calc.advice(product, m, history):
        lines.append(f"• {a['text']}")
    return _truncate_telegram("\n".join(lines))


def _remember_summary(data_dir: str) -> tuple[dict, str]:
    data = _dashboard(data_dir)
    text = _telegram_report(data)
    telegram.cache_summary(data_dir, text)
    telegram.cache_catalog(data_dir, [r["p"] for r in data["rows"]])
    return data, text


def _fresh_summary(data_dir: str) -> str:
    return _remember_summary(data_dir)[1]


def _remember_product(data_dir: str, product: dict, history: list[dict]) -> None:
    text = _telegram_product_report(product, history)
    telegram.cache_product(
        data_dir, product["id"], product["name"], product["marketplace"], text,
    )


def _cached_entry_text(entry: dict) -> str:
    return (
        f"⚠️ Сервер не отвечает. Данные из кэша, актуально на "
        f"{telegram.format_cache_time(entry.get('saved_at') or '')}.\n\n{entry['text']}"
    )


def _menu_text() -> str:
    return (
        "Полка — сводка по товарам.\n\n"
        "Кнопками ниже можно открыть общую сводку, список товаров или проблемные товары. "
        "Команды: /summary — общая сводка, /products — список товаров, /problems — проблемные товары."
    )


def _cached_bot_response(action: str, data_dir: str) -> tuple[str, dict]:
    cache = telegram.load_cache(data_dir)
    if action.startswith("p:"):
        parsed_pid, context, page = _product_action_context(action)
        pid = str(parsed_pid) if parsed_pid is not None else ""
        kb = _product_keyboard("problems", page) if context == "problems" else _product_keyboard()
        entry = cache["products"].get(pid)
        if entry:
            return _cached_entry_text(entry), kb
        return (
            "⚠️ Сервер не отвечает. В кэше пока нет сводки по этому товару — "
            "откройте его, когда сервер снова заработает.",
            kb,
        )
    if action in {"/start", "/summary", "report"}:
        entry = cache["summary"]
        if entry:
            return _cached_entry_text(entry), _menu_keyboard()
        return (
            "⚠️ Сервер не отвечает, а сохранённой сводки в кэше ещё нет. Попробуйте позже.",
            _menu_keyboard(),
        )
    if action in {"/products", "products"} or action.startswith("products:"):
        page = _action_page(action)
        catalog = cache["catalog"]
        if catalog and catalog["items"]:
            kb, page, pages = _products_keyboard(catalog["items"], "products", page)
            return (
                f"⚠️ Сервер не отвечает. Список товаров из кэша, актуален на "
                f"{telegram.format_cache_time(catalog.get('saved_at') or '')}.\n"
                f"Страница {page} из {pages} — выберите товар, покажу сохранённую сводку:",
                kb,
            )
        if cache["products"]:
            items = sorted(
                (
                    {"id": int(pid), "name": e["name"], "marketplace": e["marketplace"]}
                    for pid, e in cache["products"].items() if pid.isdigit()
                ),
                key=lambda p: p["id"],
            )
            latest = max((e.get("saved_at") or "" for e in cache["products"].values()), default="")
            kb, page, pages = _products_keyboard(items, "products", page)
            return (
                f"⚠️ Сервер не отвечает. Список товаров из кэша, актуален на "
                f"{telegram.format_cache_time(latest)}.\nСтраница {page} из {pages} — выберите товар:",
                kb,
            )
        return (
            "⚠️ Сервер не отвечает, а сохранённого списка товаров в кэше ещё нет. Попробуйте позже.",
            _menu_keyboard(),
        )
    if action in {"/problems", "problems"} or action.startswith("problems:"):
        return (
            "⚠️ Сервер не отвечает. Список проблемных товаров недоступен, "
            "попробуйте, когда сервер снова заработает.",
            _menu_keyboard(),
        )
    if action in {"", "menu", "/menu", "/help"}:
        return _menu_text(), _menu_keyboard()
    return "Не понял команду. Откройте меню кнопкой ниже.", _menu_keyboard()


def _telegram_bot_response(action: str, data_dir: str) -> tuple[str, dict]:
    action = (action or "").strip()
    try:
        if action.startswith("p:"):
            pid, context, page = _product_action_context(action)
            product = next((p for p in storage.read_products(data_dir) if p["id"] == pid), None)
            if product is None:
                return "Товар не найден — возможно, он уже удалён.", _menu_keyboard()
            history = sorted(
                (h for h in storage.read_history(data_dir) if h["product_id"] == product["id"]),
                key=lambda h: h["month"],
            )
            text = _telegram_product_report(product, history)
            telegram.cache_product(
                data_dir, product["id"], product["name"], product["marketplace"], text,
            )
            if context == "problems":
                products, _ = _problem_products(data_dir)
                return text, _problem_product_keyboard(products, product["id"], page)
            return text, _product_keyboard()
        if action in {"/start", "/summary", "report"}:
            return _fresh_summary(data_dir), _menu_keyboard()
        if action in {"/products", "products"} or action.startswith("products:"):
            page = _action_page(action)
            products = storage.read_products(data_dir)
            if not products:
                return "Товаров пока нет — добавьте первый на сайте.", _menu_keyboard()
            telegram.cache_catalog(data_dir, products)
            kb, page, pages = _products_keyboard(products, "products", page)
            return f"Выберите товар — страница {page} из {pages} (всего {len(products)}):", kb
        if action in {"/problems", "problems"} or action.startswith("problems:"):
            page = _action_page(action)
            products, markers = _problem_products(data_dir)
            if not products:
                return "Проблемных товаров нет — все показатели в норме.", _menu_keyboard()
            kb, page, pages = _products_keyboard(products, "problems", page, markers)
            return f"Проблемные товары — страница {page} из {pages} (всего {len(products)}):", kb
        if action in {"", "menu", "/menu", "/help"}:
            return _menu_text(), _menu_keyboard()
        return "Не понял команду. Откройте меню кнопкой ниже.", _menu_keyboard()
    except Exception:
        # Данные не прочитались — отвечаем последним сохранённым снимком с датой.
        return _cached_bot_response(action, data_dir)


def _chat_allowed(chat: dict, chat_id: str) -> bool:
    if chat_id.startswith("@"):
        return str(chat.get("username") or "").lower() == chat_id[1:].lower()
    return str(chat.get("id")) == str(chat_id)


def _show_bot_message(
    token: str, chat_id: str, message_id, text: str, keyboard: dict,
    state: dict | None = None,
) -> None:
    """Правит текущее сообщение бота, а новое шлёт только если править нечего."""
    if isinstance(message_id, int):
        try:
            telegram.edit_message_text(token, chat_id, message_id, text, reply_markup=keyboard)
        except telegram.TelegramError as exc:
            if "message is not modified" in str(exc).lower():
                if state is not None:
                    state["panel_message_id"] = message_id
                return
            # Сообщение удалено или устарело — ниже отправим новое.
        else:
            if state is not None:
                state["panel_message_id"] = message_id
            return
    result = telegram.send_message(token, chat_id, text, reply_markup=keyboard)
    if state is not None and isinstance(result, dict) and isinstance(result.get("message_id"), int):
        state["panel_message_id"] = result["message_id"]


def _process_bot_update(update: dict, cfg: dict, data_dir: str, state: dict | None = None) -> None:
    token = cfg["bot_token"]
    if isinstance(update.get("callback_query"), dict):
        cq = update["callback_query"]
        message = cq.get("message") or {}
        chat = message.get("chat") or {}
        if not _chat_allowed(chat, cfg["chat_id"]):
            return
        try:
            telegram.answer_callback_query(token, str(cq.get("id") or ""))
        except telegram.TelegramError:
            pass
        text, keyboard = _telegram_bot_response(str(cq.get("data") or ""), data_dir)
        _show_bot_message(
            token, cfg["chat_id"], message.get("message_id"), text, keyboard, state,
        )
    elif isinstance(update.get("message"), dict):
        msg = update["message"]
        if not _chat_allowed(msg.get("chat") or {}, cfg["chat_id"]):
            return
        raw = str(msg.get("text") or "").strip()
        if not raw:
            return
        command = raw.split()[0].split("@")[0].lower()
        text, keyboard = _telegram_bot_response(command, data_dir)
        panel_id = state.get("panel_message_id") if state else None
        _show_bot_message(token, cfg["chat_id"], panel_id, text, keyboard, state)


def _telegram_worker(data_dir: str) -> None:
    offset = None
    token = None
    state: dict = {}
    while True:
        cfg = telegram.load_config(data_dir)
        if not telegram.is_configured(cfg):
            token, offset, state = None, None, {}
            time.sleep(5)
            continue
        if cfg["bot_token"] != token:
            token, offset, state = cfg["bot_token"], None, {}
        try:
            if telegram.due_daily(cfg):
                try:
                    daily_text = _fresh_summary(data_dir)
                except Exception:
                    daily_text = _cached_bot_response("report", data_dir)[0]
                result = telegram.send_message(
                    token, cfg["chat_id"], daily_text,
                    reply_markup=_menu_keyboard(),
                )
                if isinstance(result, dict) and isinstance(result.get("message_id"), int):
                    state["panel_message_id"] = result["message_id"]
                telegram.mark_daily_sent(data_dir, datetime.now().date().isoformat())
            updates = telegram.get_updates(token, offset, timeout=15)
            for update in updates:
                if isinstance(update, dict) and isinstance(update.get("update_id"), int):
                    offset = max(offset or 0, update["update_id"] + 1)
                _process_bot_update(update, cfg, data_dir, state)
        except Exception:
            # Фоновый поток не должен умирать из-за временной ошибки сети или чтения CSV.
            time.sleep(10)


def _preview_payload(
    product: dict, history: list[dict], today: date | None = None, creating: bool = False,
) -> dict:
    m = calc.calculate(product, today, history)
    return {
        "metrics": {
            "revenue": _fmt_money(m["revenue"]),
            "profit": _fmt_money(m["profit"]),
            "profit_neg": m["profit"] < 0,
            "margin": _fmt_pct(m["margin"]),
            "ad_share": _fmt_pct(m["ad_share"]),
            "commission": _fmt_money(m["commission"]),
            "cost_total": _fmt_money(m["cost"]),
            "logistics_total": _fmt_money(m["logistics"]),
            "ad_spend": _fmt_money(m["ad"]),
            "unit_profit": _fmt_money(m["unit_profit"]),
            "price_after_commission": _fmt_money(product["price_after_commission"]),
            "daily_sales": (
                "—" if m["daily_sales"] is None
                else f"{_format_number(m['daily_sales'], 2)} шт./день"
            ),
            "stock_days": (
                "—" if m["stock_days"] is None
                else "меньше дня" if m["stock_days"] < 1
                else f"{_format_number(m['stock_days'], 0)} дн."
            ),
            "avg_monthly_revenue": (
                "—" if m["avg_monthly_revenue"] is None
                else _fmt_money(m["avg_monthly_revenue"], 0)
            ),
            "break_even_price": (
                "—" if m["break_even_price"] is None
                else _fmt_money(m["break_even_price"], 0)
            ),
        },
        "advice": calc.advice(product, m, history),
        "hints": calc.field_hints(product, m),
        "recommendation": calc.recommendation(product, m, history, creating=creating),
    }


def create_app(data_dir=None) -> Flask:
    app = Flask(__name__)
    app.config["DATA_DIR"] = str(Path(data_dir) if data_dir else Path(__file__).resolve().parent)
    app.config["MAX_CONTENT_LENGTH"] = 8 * 1024 * 1024
    # Фоновый бот с длинным опросом запускаем только у рабочего приложения, не в тестах.
    app.config["TELEGRAM_WORKER"] = data_dir is None
    app.secret_key = "local-marketplace-manager"
    worker_state = {"started": False}

    def ensure_telegram_worker() -> None:
        if not app.config["TELEGRAM_WORKER"] or app.testing or worker_state["started"]:
            return
        worker_state["started"] = True
        threading.Thread(
            target=_telegram_worker, args=(data_dir(),), daemon=True, name="polka-telegram",
        ).start()

    @app.template_filter("money")
    def money(value):
        return "—" if value is None else _format_number(value, 2) + " ₽"

    @app.template_filter("money0")
    def money0(value):
        return "—" if value is None else _format_number(value, 0) + " ₽"

    @app.template_filter("pct")
    def pct(value):
        return "—" if value is None else _format_number(value, 1) + "%"

    @app.template_filter("signed_pct")
    def signed_pct(value):
        if value is None:
            return "—"
        return ("+" if value > 0 else "") + _format_number(value, 1) + "%"

    @app.template_filter("num0")
    def num0(value):
        return "—" if value is None else _format_number(value, 0)

    def data_dir() -> str:
        return app.config["DATA_DIR"]

    def product_history(pid: int) -> list[dict]:
        return sorted(
            (h for h in storage.read_history(data_dir()) if h["product_id"] == pid),
            key=lambda h: h["month"],
        )

    @app.errorhandler(StorageError)
    def storage_error(exc):
        if isinstance(exc, storage.StorageWriteError):
            heading = "Не удалось сохранить CSV"
            hint = "Закройте файл в другой программе (например, Excel) и повторите действие — данные в CSV не изменились."
        else:
            heading = "Не удалось прочитать CSV"
            hint = "Проверьте файл: разделитель «;», кодировка UTF-8, числа с запятой или точкой. После исправления обновите страницу."
        return render_template(
            "error.html",
            heading=heading,
            message=str(exc),
            hint=hint,
        ), 500

    @app.errorhandler(404)
    def not_found(_):
        return render_template(
            "error.html",
            heading="Страница не найдена",
            message="Такого товара нет — возможно, он уже удалён.",
            hint="Вернитесь к списку товаров и попробуйте снова.",
        ), 404

    @app.errorhandler(413)
    def too_large(_):
        return render_template(
            "error.html",
            heading="Файл слишком большой",
            message="Запрос превышает допустимый размер.",
            hint="Загрузите фото размером до 5 МБ.",
        ), 413

    def telegram_page(cfg: dict, errors: list[str] | None = None, status: int = 200):
        _, report = _remember_summary(data_dir())
        return render_template(
            "telegram.html",
            token_saved=bool(cfg["bot_token"]),
            chat_id=cfg["chat_id"],
            daily_enabled=cfg.get("daily_enabled", False),
            daily_time=cfg.get("daily_time", telegram.DEFAULT_DAILY_TIME),
            configured=telegram.is_configured(cfg),
            report=report,
            errors=errors or [],
        ), status

    @app.before_request
    def ensure_worker_before_request():
        ensure_telegram_worker()

    @app.get("/")
    def index():
        data, _ = _remember_summary(data_dir())
        per_page = 10
        pages = max(1, (data["count"] + per_page - 1) // per_page)
        page = min(max(request.args.get("page", 1, type=int) or 1, 1), pages)
        start = (page - 1) * per_page
        return render_template(
            "index.html", **data,
            page=page, pages=pages, page_rows=data["rows"][start:start + per_page],
        )

    @app.get("/telegram")
    def telegram_settings():
        return telegram_page(telegram.load_config(data_dir()))

    @app.post("/telegram")
    def telegram_save():
        existing = telegram.load_config(data_dir())
        token = (request.form.get("bot_token") or "").strip() or existing["bot_token"]
        chat_id = (request.form.get("chat_id") or "").strip()
        daily_enabled = request.form.get("daily_enabled") in {"1", "on", "true"}
        daily_time = (request.form.get("daily_time") or "").strip() or telegram.DEFAULT_DAILY_TIME
        errors = telegram.validate(token, chat_id, daily_enabled, daily_time)
        if errors:
            return telegram_page(
                {
                    "bot_token": existing["bot_token"], "chat_id": chat_id,
                    "daily_enabled": daily_enabled, "daily_time": daily_time,
                },
                errors, 400,
            )
        telegram.save_config(
            data_dir(), token, chat_id, daily_enabled, daily_time, existing["last_daily_date"],
        )
        if request.form.get("action") == "test":
            try:
                telegram.send_message(
                    token, chat_id, "Полка: тестовое сообщение — связь с Telegram работает.",
                    reply_markup=_menu_keyboard(),
                )
            except telegram.TelegramError as exc:
                flash(f"Настройки сохранены, но тест не отправлен: {exc}", "error")
            else:
                flash("Настройки сохранены, тестовое сообщение отправлено.", "ok")
        else:
            flash("Настройки Telegram сохранены.", "ok")
        return redirect(url_for("telegram_settings"))

    @app.post("/telegram/send")
    def telegram_send():
        cfg = telegram.load_config(data_dir())
        if not telegram.is_configured(cfg):
            flash("Сначала укажите токен бота и chat_id в настройках Telegram.", "error")
            return redirect(url_for("telegram_settings"))
        try:
            try:
                text = _fresh_summary(data_dir())
            except Exception:
                text = _cached_bot_response("report", data_dir())[0]
            telegram.send_message(
                cfg["bot_token"], cfg["chat_id"], text,
                reply_markup=_menu_keyboard(),
            )
        except telegram.TelegramError as exc:
            flash(f"Не удалось отправить сводку: {exc}", "error")
        else:
            flash("Сводка отправлена в Telegram.", "ok")
        return redirect(url_for("telegram_settings"))

    @app.route("/products/new", methods=["GET", "POST"])
    def product_new():
        if request.method == "POST":
            data, errors = storage.parse_product_form(request.form)
            photo = request.files.get("photo")
            photo_err = _photo_error(photo)
            if photo_err:
                errors.append(photo_err)
            if not errors:
                created = storage.add_product(data_dir(), data)
                if photo and photo.filename:
                    filename = _save_photo(data_dir(), created["id"], photo)
                    created = {**created, "photo": filename}
                    storage.update_product(data_dir(), created["id"], {**data, "photo": filename})
                _remember_product(data_dir(), created, [])
                flash("Товар добавлен в CSV." if data["active"] else "Товар добавлен в CSV и снят с продажи.", "ok")
                return redirect(url_for("index"))
            preview = _preview_payload(storage.preview_product(request.form), [], creating=True)
            return render_template(
                "form.html", mode="new", form=request.form, errors=errors,
                product=None, preview=preview, history=[],
                photo_url=url_for("placeholder_photo"), today=date.today().isoformat(),
            ), 400
        form = {
            "date_added": date.today().isoformat(),
            "commission_pct": "15",
            "sold_qty": "0",
            "stock_qty": "0",
            "active": True,
        }
        preview = _preview_payload(storage.preview_product(form), [], creating=True)
        return render_template(
            "form.html", mode="new", form=form, errors=[],
            product=None, preview=preview, history=[],
            photo_url=url_for("placeholder_photo"), today=date.today().isoformat(),
        )

    @app.route("/products/<int:pid>/edit", methods=["GET", "POST"])
    def product_edit(pid):
        products = storage.read_products(data_dir())
        product = next((p for p in products if p["id"] == pid), None)
        if product is None:
            abort(404)
        history = product_history(pid)
        years = sorted({h["month"][:4] for h in history}, reverse=True)
        this_year = str(date.today().year)
        requested_year = (request.args.get("year") or "").strip()
        selected_year = (
            requested_year if requested_year in years
            else this_year if this_year in years
            else years[0] if years else this_year
        )
        changes = calc.history_changes(history)
        history_rows = [
            {**h, "change_pct": changes[i]} for i, h in enumerate(history)
        ]
        page_history = [h for h in history_rows if h["month"][:4] == selected_year]
        status = 200
        errors: list[str] = []
        if not product.get("active", True) and request.method == "POST":
            flash("Товар снят с продажи — редактирование недоступно. Верните его в продажу.", "error")
            return redirect(url_for("product_edit", pid=pid))
        if request.method == "POST":
            data, errors = storage.parse_product_form(request.form)
            photo = request.files.get("photo")
            photo_err = _photo_error(photo)
            if photo_err:
                errors.append(photo_err)
            if not errors:
                data["photo"] = product["photo"]
                if photo and photo.filename:
                    new_name = _save_photo(data_dir(), pid, photo)
                    _delete_photo(data_dir(), product["photo"])
                    data["photo"] = new_name
                elif request.form.get("remove_photo"):
                    _delete_photo(data_dir(), product["photo"])
                    data["photo"] = ""
                storage.update_product(data_dir(), pid, data)
                _remember_product(data_dir(), {**product, **data, "id": pid}, history)
                flash(
                    "Изменения сохранены." if data["active"]
                    else "Товар снят с продажи — редактор заблокирован, статистика остаётся доступной.",
                    "ok",
                )
                if not data["active"]:
                    return redirect(url_for("product_edit", pid=pid))
                return redirect(url_for("index"))
            form = request.form
            preview_product = storage.preview_product(request.form)
            status = 400
        else:
            form = storage.product_to_form(product)
            preview_product = product
            _remember_product(data_dir(), product, history)
        preview = _preview_payload(preview_product, history)
        return render_template(
            "form.html", mode="edit", form=form, errors=errors, product=product,
            preview=preview, history=page_history, years=years, selected_year=selected_year,
            today=date.today().isoformat(),
            photo_url=url_for("product_photo", pid=pid, v=product["photo"]),
        ), status

    @app.post("/products/<int:pid>/telegram")
    def product_telegram_send(pid):
        product = next((p for p in storage.read_products(data_dir()) if p["id"] == pid), None)
        if product is None:
            abort(404)
        cfg = telegram.load_config(data_dir())
        if not telegram.is_configured(cfg):
            flash("Сначала укажите токен бота и chat_id в настройках Telegram.", "error")
            return redirect(url_for("product_edit", pid=pid))
        text = _telegram_product_report(product, product_history(pid))
        telegram.cache_product(
            data_dir(), product["id"], product["name"], product["marketplace"], text,
        )
        try:
            telegram.send_message(
                cfg["bot_token"], cfg["chat_id"], text,
                reply_markup=_product_keyboard(),
            )
        except telegram.TelegramError as exc:
            flash(f"Не удалось отправить сводку: {exc}", "error")
        else:
            flash(f"Сводка по товару «{product['name']}» отправлена в Telegram.", "ok")
        return redirect(url_for("product_edit", pid=pid))

    @app.post("/products/<int:pid>/active")
    def product_set_active(pid):
        product = next((p for p in storage.read_products(data_dir()) if p["id"] == pid), None)
        if product is None:
            abort(404)
        active = request.form.get("active") in {"1", "true", "on", "yes"}
        try:
            storage.update_product(data_dir(), pid, {"active": active})
        except StorageError as exc:
            if request.headers.get("X-Requested-With") == "fetch":
                return jsonify({"error": str(exc)}), 409
            raise
        flash(
            "Товар снова в продаже — редактирование разблокировано." if active
            else "Товар снят с продажи — редактор заблокирован, статистика остаётся доступной.",
            "ok",
        )
        return jsonify({"id": pid, "active": active})

    @app.post("/products/<int:pid>/activate")
    def product_activate(pid):
        product = next((p for p in storage.read_products(data_dir()) if p["id"] == pid), None)
        if product is None:
            abort(404)
        storage.update_product(data_dir(), pid, {"active": True})
        flash("Товар снова в продаже — редактирование разблокировано.", "ok")
        if request.form.get("next") == "edit":
            return redirect(url_for("product_edit", pid=pid))
        return redirect(url_for("index"))

    @app.post("/products/<int:pid>/history")
    def history_save(pid):
        product = next((p for p in storage.read_products(data_dir()) if p["id"] == pid), None)
        if product is None:
            abort(404)
        if not product.get("active", True):
            flash("Товар снят с продажи — история недоступна для редактирования.", "error")
            return redirect(url_for("product_edit", pid=pid))
        row, errors = storage.parse_history_form(request.form, product["price"])
        submitted_year = str(request.form.get("month") or "")[:4]
        if errors:
            for e in errors:
                flash(e, "error")
            params = {"pid": pid}
            if submitted_year.isdigit():
                params["year"] = submitted_year
            return redirect(url_for("product_edit", **params) + "#history")
        storage.upsert_history(data_dir(), pid, row)
        total = sum(h["sold_qty"] for h in product_history(pid))
        storage.update_product(data_dir(), pid, {"sold_qty": total})
        flash(f"История за {row['month']} сохранена.", "ok")
        return redirect(url_for("product_edit", pid=pid, year=row["month"][:4]) + "#history")

    @app.post("/products/<int:pid>/delete")
    def product_delete(pid):
        product = next((p for p in storage.read_products(data_dir()) if p["id"] == pid), None)
        if product is None:
            abort(404)
        if not product.get("active", True):
            flash("Товар снят с продажи — сначала верните его в продажу, потом удаляйте.", "error")
            return redirect(url_for("product_edit", pid=pid))
        storage.delete_product(data_dir(), pid)
        _delete_photo(data_dir(), product["photo"])
        flash("Товар и его история выручки удалены.", "ok")
        return redirect(url_for("index"))

    @app.post("/api/calculate")
    def api_calculate():
        payload = request.get_json(silent=True)
        if not isinstance(payload, dict):
            payload = {}
        pid = request.args.get("pid", type=int)
        history = product_history(pid) if pid else []
        product = storage.preview_product(payload)
        return jsonify(_preview_payload(product, history, creating=pid is None))

    @app.get("/products/<int:pid>/photo")
    def product_photo(pid):
        product = next((p for p in storage.read_products(data_dir()) if p["id"] == pid), None)
        if product is None:
            abort(404)
        filename = product.get("photo", "")
        if filename and Path(filename).name == filename:
            uploads = Path(data_dir()) / UPLOADS_DIR
            if (uploads / filename).is_file():
                return send_from_directory(uploads, filename, max_age=3600)
        resp = Response(placeholder_svg(product["name"], str(pid)), mimetype="image/svg+xml")
        resp.headers["Cache-Control"] = "no-store"
        return resp

    @app.get("/photo-placeholder.svg")
    def placeholder_photo():
        resp = Response(placeholder_svg("Товар", "new"), mimetype="image/svg+xml")
        resp.headers["Cache-Control"] = "public, max-age=3600"
        return resp

    @app.get("/favicon.svg")
    def favicon():
        resp = Response(placeholder_svg("Полка", "favicon"), mimetype="image/svg+xml")
        resp.headers["Cache-Control"] = "public, max-age=86400"
        return resp

    @app.get("/favicon.ico")
    def favicon_ico():
        return redirect(url_for("favicon"))

    if app.config["TELEGRAM_WORKER"] and "pytest" not in sys.modules:
        ensure_telegram_worker()

    return app


app = create_app()

if __name__ == "__main__":
    app.run(port=5000)
