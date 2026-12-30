"""Хранилище данных в CSV: чтение, запись, валидация формы."""
from __future__ import annotations

import csv
import os
import re
import tempfile
from datetime import date, datetime
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from pathlib import Path

PRODUCTS_FILE = "products.csv"
HISTORY_FILE = "revenue_history.csv"

PRODUCT_COLUMNS = [
    "id", "date_added", "name", "marketplace", "price", "commission_pct",
    "price_after_commission", "cost_price", "logistics_cost",
    "sold_qty", "stock_qty", "delivery_days", "ad_spend", "photo", "active",
]
HISTORY_COLUMNS = ["product_id", "month", "sold_qty", "revenue"]

ZERO = Decimal("0")
HUNDRED = Decimal("100")
CENT = Decimal("0.01")
MAX_AMOUNT = Decimal("1000000000000")  # 1 трлн — дальше ломается точность расчётов
MAX_QTY = 1_000_000_000
MAX_DELIVERY_DAYS = 365


class StorageError(ValueError):
    """Файл CSV повреждён или имеет неожиданный формат."""


class StorageWriteError(StorageError):
    """CSV не удалось записать (например, файл занят другой программой)."""


def _parse_decimal(raw) -> Decimal:
    s = str(raw).strip().replace("\u00a0", "").replace(" ", "").replace(",", ".")
    if not s:
        raise InvalidOperation("пустое число")
    value = Decimal(s)
    if not value.is_finite() or abs(value) > MAX_AMOUNT:
        raise InvalidOperation("недопустимое число")
    return value


def _parse_date(raw) -> str:
    s = str(raw).strip()
    for fmt in ("%Y-%m-%d", "%d.%m.%Y"):
        try:
            return datetime.strptime(s, fmt).date().isoformat()
        except ValueError:
            continue
    raise ValueError(f"непонятная дата {s!r}")


def _fmt_dec(value: Decimal, places: int = 2) -> str:
    q = Decimal(1).scaleb(-places)
    return f"{value.quantize(q, rounding=ROUND_HALF_UP):f}".replace(".", ",")


def _fmt_pct(value: Decimal) -> str:
    if value == value.to_integral_value():
        return str(int(value))
    return _fmt_dec(value.normalize())


def price_after_commission(price: Decimal, commission_pct: Decimal) -> Decimal:
    return (price * (HUNDRED - commission_pct) / HUNDRED).quantize(CENT, rounding=ROUND_HALF_UP)


def _read_rows(path: Path):
    with path.open(encoding="utf-8-sig", newline="") as f:
        return list(csv.DictReader(f, delimiter=";"))


def read_products(data_dir) -> list[dict]:
    path = Path(data_dir) / PRODUCTS_FILE
    if not path.exists():
        return []
    products = []
    for line, row in enumerate(_read_rows(path), start=2):
        try:
            active_raw = str(row.get("active") or "").strip().lower()
            delivery_raw = str(row.get("delivery_days") or "").strip()
            delivery_days = int(delivery_raw) if delivery_raw else None
            if delivery_days is not None and not (0 <= delivery_days <= MAX_DELIVERY_DAYS):
                raise ValueError("недопустимый срок поставки")
            products.append({
                "id": int(str(row["id"]).strip()),
                "date_added": _parse_date(row["date_added"]),
                "name": str(row["name"]).strip(),
                "marketplace": str(row["marketplace"]).strip(),
                "price": _parse_decimal(row["price"]),
                "commission_pct": _parse_decimal(row["commission_pct"]),
                "price_after_commission": _parse_decimal(row["price_after_commission"]),
                "cost_price": _parse_decimal(row["cost_price"]),
                "logistics_cost": _parse_decimal(row["logistics_cost"]),
                "sold_qty": int(str(row["sold_qty"]).strip()),
                "stock_qty": int(str(row["stock_qty"]).strip()),
                "delivery_days": delivery_days,
                "ad_spend": _parse_decimal(row["ad_spend"]),
                "photo": str(row.get("photo") or "").strip(),
                # Старые CSV без колонки active считаем товарами в продаже.
                "active": active_raw not in {"0", "false", "no", "нет"},
            })
        except (KeyError, ValueError, InvalidOperation) as exc:
            raise StorageError(f"{PRODUCTS_FILE}, строка {line}: {exc}") from exc
    return products


def read_history(data_dir) -> list[dict]:
    path = Path(data_dir) / HISTORY_FILE
    if not path.exists():
        return []
    history = []
    for line, row in enumerate(_read_rows(path), start=2):
        try:
            history.append({
                "product_id": int(str(row["product_id"]).strip()),
                "month": str(row["month"]).strip(),
                "sold_qty": int(str(row["sold_qty"]).strip()),
                "revenue": _parse_decimal(row["revenue"]),
            })
        except (KeyError, ValueError, InvalidOperation) as exc:
            raise StorageError(f"{HISTORY_FILE}, строка {line}: {exc}") from exc
    return history


def _write_csv(path: Path, columns: list[str], rows) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8-sig", newline="") as f:
            writer = csv.writer(f, delimiter=";")
            writer.writerow(columns)
            writer.writerows(rows)
        os.replace(tmp, path)
    except PermissionError as exc:
        try:
            os.unlink(tmp)
        except FileNotFoundError:
            pass
        raise StorageWriteError(
            f"Не удалось сохранить {path.name}: файл открыт в другой программе "
            "(например, Excel). Закройте его и повторите."
        ) from exc
    except BaseException:
        try:
            os.unlink(tmp)
        except FileNotFoundError:
            pass
        raise


def write_products(data_dir, products: list[dict]) -> None:
    rows = [
        [
            p["id"], p["date_added"], p["name"], p["marketplace"],
            _fmt_dec(p["price"]), _fmt_pct(p["commission_pct"]),
            _fmt_dec(p["price_after_commission"]), _fmt_dec(p["cost_price"]),
            _fmt_dec(p["logistics_cost"]), p["sold_qty"], p["stock_qty"],
            "" if p.get("delivery_days") is None else p["delivery_days"],
            _fmt_dec(p["ad_spend"]), p.get("photo", ""),
            "1" if p.get("active", True) else "0",
        ]
        for p in products
    ]
    _write_csv(Path(data_dir) / PRODUCTS_FILE, PRODUCT_COLUMNS, rows)


def write_history(data_dir, history: list[dict]) -> None:
    rows = [
        [h["product_id"], h["month"], h["sold_qty"], _fmt_dec(h["revenue"])]
        for h in history
    ]
    _write_csv(Path(data_dir) / HISTORY_FILE, HISTORY_COLUMNS, rows)


def parse_history_form(form, price) -> tuple[dict, list[str]]:
    errors: list[str] = []
    month = str(form.get("month", "") or "").strip()
    if not re.fullmatch(r"\d{4}-(0[1-9]|1[0-2])", month):
        errors.append("Укажите месяц в формате ГГГГ-ММ.")

    raw_qty = str(form.get("sold_qty", "") or "").strip()
    sold_qty = 0
    if not raw_qty:
        errors.append("Поле «Продано, шт.» обязательно.")
    else:
        try:
            sold_qty = int(raw_qty)
        except ValueError:
            errors.append("Поле «Продано, шт.» должно быть целым числом.")
        else:
            if sold_qty < 0:
                errors.append("Поле «Продано, шт.» не может быть отрицательным.")
            elif sold_qty > MAX_QTY:
                errors.append("Поле «Продано, шт.» — слишком большое число.")
                sold_qty = 0

    revenue = (Decimal(price) * sold_qty).quantize(CENT, rounding=ROUND_HALF_UP)
    return {"month": month, "sold_qty": sold_qty, "revenue": revenue}, errors


def upsert_history(data_dir, pid: int, row: dict) -> None:
    history = read_history(data_dir)
    history = [
        h for h in history
        if not (h["product_id"] == pid and h["month"] == row["month"])
    ]
    history.append({"product_id": pid, **row})
    history.sort(key=lambda h: (h["product_id"], h["month"]))
    write_history(data_dir, history)


# shortcut: без блокировки файла; веб и будущий Telegram-бот должны работать в одном процессе
def add_product(data_dir, fields: dict) -> dict:
    products = read_products(data_dir)
    product = {"photo": "", "active": True, "id": max((p["id"] for p in products), default=0) + 1, **fields}
    write_products(data_dir, products + [product])
    return product


def update_product(data_dir, pid: int, fields: dict) -> bool:
    products = read_products(data_dir)
    for i, p in enumerate(products):
        if p["id"] == pid:
            products[i] = {**p, **fields, "id": pid}
            write_products(data_dir, products)
            return True
    return False


def delete_product(data_dir, pid: int) -> bool:
    products = read_products(data_dir)
    left = [p for p in products if p["id"] != pid]
    if len(left) == len(products):
        return False
    write_products(data_dir, left)
    history = read_history(data_dir)
    write_history(data_dir, [h for h in history if h["product_id"] != pid])
    return True


def product_to_form(p: dict) -> dict:
    return {
        "date_added": p["date_added"],
        "name": p["name"],
        "marketplace": p["marketplace"],
        "price": _fmt_dec(p["price"]),
        "commission_pct": _fmt_pct(p["commission_pct"]),
        "cost_price": _fmt_dec(p["cost_price"]),
        "logistics_cost": _fmt_dec(p["logistics_cost"]),
        "sold_qty": str(p["sold_qty"]),
        "stock_qty": str(p["stock_qty"]),
        "delivery_days": "" if p.get("delivery_days") is None else str(p["delivery_days"]),
        "ad_spend": _fmt_dec(p["ad_spend"]),
        "active": p.get("active", True),
    }


def parse_product_form(form) -> tuple[dict, list[str]]:
    errors: list[str] = []

    def text(key: str) -> str:
        return str(form.get(key, "") or "").strip()

    name = text("name")
    if not name:
        errors.append("Укажите название товара.")
    elif len(name) > 200:
        errors.append("Название длиннее 200 символов.")

    marketplace = text("marketplace")
    if not marketplace:
        errors.append("Укажите маркетплейс.")

    date_added = ""
    if not text("date_added"):
        errors.append("Укажите дату размещения.")
    else:
        try:
            date_added = _parse_date(text("date_added"))
        except ValueError:
            errors.append("Дата размещения должна быть в формате ГГГГ-ММ-ДД.")
        else:
            if date.fromisoformat(date_added) > date.today():
                errors.append("Дата размещения не может быть позже сегодняшнего дня.")

    def dec(key: str, label: str, allow_zero: bool = True) -> Decimal:
        raw = text(key)
        if not raw:
            errors.append(f"Поле «{label}» обязательно.")
            return ZERO
        try:
            value = _parse_decimal(raw)
        except InvalidOperation:
            errors.append(f"Поле «{label}» должно быть числом.")
            return ZERO
        if value < 0:
            errors.append(f"Поле «{label}» не может быть отрицательным.")
        elif not allow_zero and value == 0:
            errors.append(f"Поле «{label}» должно быть больше нуля.")
        return value.quantize(CENT, rounding=ROUND_HALF_UP)

    price = dec("price", "Цена", allow_zero=False)
    commission_pct = dec("commission_pct", "Комиссия, %")
    if commission_pct > HUNDRED:
        errors.append("Комиссия не может быть больше 100%.")
    cost_price = dec("cost_price", "Себестоимость")
    logistics_cost = dec("logistics_cost", "Логистика")
    ad_spend = dec("ad_spend", "Реклама")

    def integer(key: str, label: str) -> int:
        raw = text(key)
        if not raw:
            errors.append(f"Поле «{label}» обязательно.")
            return 0
        try:
            value = int(raw)
        except ValueError:
            errors.append(f"Поле «{label}» должно быть целым числом.")
            return 0
        if value < 0:
            errors.append(f"Поле «{label}» не может быть отрицательным.")
        elif value > MAX_QTY:
            errors.append(f"Поле «{label}» — слишком большое число.")
            return 0
        return value

    sold_qty = integer("sold_qty", "Продано, шт.")
    stock_qty = integer("stock_qty", "Остаток, шт.")

    delivery_days = None
    delivery_raw = text("delivery_days")
    if delivery_raw:
        try:
            delivery_days = int(delivery_raw)
        except ValueError:
            errors.append("Поле «Срок поставки, дней» должно быть целым числом.")
        else:
            if delivery_days < 0:
                errors.append("Поле «Срок поставки, дней» не может быть отрицательным.")
                delivery_days = None
            elif delivery_days > MAX_DELIVERY_DAYS:
                errors.append(f"Срок поставки не может быть больше {MAX_DELIVERY_DAYS} дней.")
                delivery_days = None

    data = {
        "date_added": date_added,
        "name": name,
        "marketplace": marketplace,
        "price": price,
        "commission_pct": commission_pct,
        "price_after_commission": price_after_commission(price, commission_pct),
        "cost_price": cost_price,
        "logistics_cost": logistics_cost,
        "sold_qty": sold_qty,
        "stock_qty": stock_qty,
        "delivery_days": delivery_days,
        "ad_spend": ad_spend,
        "active": str(form.get("active", "")).strip().lower() in {"1", "true", "on", "yes", "да"},
    }
    return data, errors


def preview_product(form) -> dict:
    """Мягкий разбор для живого пересчёта: пустые и битые поля дают безопасные нули."""

    def dec(key: str) -> Decimal:
        try:
            value = _parse_decimal(form.get(key, "") or "")
        except InvalidOperation:
            return ZERO
        return max(value, ZERO).quantize(CENT, rounding=ROUND_HALF_UP)

    def integer(key: str) -> int:
        try:
            return min(max(int(str(form.get(key, "") or "").strip()), 0), MAX_QTY)
        except ValueError:
            return 0

    try:
        date_added = _parse_date(form.get("date_added", "") or "")
    except ValueError:
        date_added = date.today().isoformat()

    price = dec("price")
    commission_pct = min(dec("commission_pct"), HUNDRED)
    delivery_days = None
    delivery_raw = str(form.get("delivery_days", "") or "").strip()
    if delivery_raw:
        try:
            delivery_days = int(delivery_raw)
        except ValueError:
            delivery_days = None
        else:
            if not (0 <= delivery_days <= MAX_DELIVERY_DAYS):
                delivery_days = None
    return {
        "date_added": date_added,
        "name": str(form.get("name", "") or "").strip(),
        "marketplace": str(form.get("marketplace", "") or "").strip(),
        "price": price,
        "commission_pct": commission_pct,
        "price_after_commission": price_after_commission(price, commission_pct),
        "cost_price": dec("cost_price"),
        "logistics_cost": dec("logistics_cost"),
        "sold_qty": integer("sold_qty"),
        "stock_qty": integer("stock_qty"),
        "delivery_days": delivery_days,
        "ad_spend": dec("ad_spend"),
        "photo": "",
    }
