"""Расчёт экономики товара, риски и подсказки по полям формы."""
from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal, ROUND_CEILING, ROUND_HALF_UP

ZERO = Decimal("0")
HUNDRED = Decimal("100")
TARGET_MARGIN = Decimal("20")


def history_changes(history: list[dict]) -> list[Decimal | None]:
    """Изменение выручки к предыдущему записанному месяцу, в процентах."""
    out: list[Decimal | None] = []
    prev: Decimal | None = None
    for h in history:
        revenue = Decimal(h["revenue"])
        if prev is not None and prev > 0:
            out.append((revenue - prev) / prev * HUNDRED)
        else:
            out.append(None)
        prev = revenue
    return out


def calculate(p: dict, today: date | None = None, history: list[dict] | None = None) -> dict:
    today = today or date.today()
    price = Decimal(p["price"])
    commission_pct = Decimal(p["commission_pct"])
    cost_price = Decimal(p["cost_price"])
    logistics_cost = Decimal(p["logistics_cost"])
    ad_spend = Decimal(p["ad_spend"])
    sold = int(p["sold_qty"])
    stock = int(p["stock_qty"])
    raw_delivery = p.get("delivery_days")
    delivery_days = int(raw_delivery) if raw_delivery not in (None, "") else None

    revenue = price * sold
    payout = price * (HUNDRED - commission_pct) / HUNDRED * sold
    commission = revenue - payout
    profit = payout - cost_price * sold - logistics_cost * sold - ad_spend
    margin = profit / revenue * HUNDRED if revenue else None
    ad_share = ad_spend / revenue * HUNDRED if revenue else None
    unit_profit = price * (HUNDRED - commission_pct) / HUNDRED - cost_price - logistics_cost

    added = date.fromisoformat(p["date_added"])
    days = max((today - added).days + 1, 1)
    # Спрос считаем по истории месяцев (1 месяц = 30 дней); без истории он неизвестен,
    # а не sold_qty / 1 день для только что созданного товара.
    if history is None:
        daily_sales = Decimal(sold) / Decimal(days)
    elif history:
        monthly_units = sum(int(h["sold_qty"]) for h in history)
        daily_sales = Decimal(monthly_units) / Decimal(len(history) * 30)
    else:
        daily_sales = None
    stock_days = Decimal(stock) / daily_sales if daily_sales and daily_sales > 0 else None
    order_qty = None
    order_by = None
    if daily_sales and daily_sales > 0:
        horizon = Decimal(30 + (delivery_days or 0))
        need = daily_sales * horizon - stock
        order_qty = max(0, int(need.to_integral_value(rounding=ROUND_CEILING)))
        if order_qty > 0 and delivery_days is not None and stock_days is not None:
            order_by = today + timedelta(days=int(stock_days) - delivery_days)
    changes = history_changes(history) if history else []
    avg_monthly_revenue = (
        sum((Decimal(h["revenue"]) for h in history), ZERO) / Decimal(len(history))
        if history else None
    )

    result = {
        "revenue": revenue,
        "payout": payout,
        "commission": commission,
        "cost": cost_price * sold,
        "logistics": logistics_cost * sold,
        "profit": profit,
        "margin": margin,
        "ad_share": ad_share,
        "unit_profit": unit_profit,
        "days": days,
        "daily_sales": daily_sales,
        "stock_days": stock_days,
        "sold": sold,
        "stock": stock,
        "ad": ad_spend,
        "today": today,
        "delivery_days": delivery_days,
        "order_qty": order_qty,
        "order_by": order_by,
        "avg_monthly_revenue": avg_monthly_revenue,
        "last_revenue_change": changes[-1] if changes else None,
    }
    result["break_even_price"] = _break_even_price(p, result)
    return result


def _rub(value: Decimal) -> str:
    d = Decimal(value).quantize(Decimal("1"), rounding=ROUND_HALF_UP)
    sign = "−" if d < 0 else ""
    return f"{sign}{abs(int(d)):,}".replace(",", "\u00a0") + " ₽"


def _pct(value: Decimal) -> str:
    text = f"{Decimal(value).quantize(Decimal('0.1'), rounding=ROUND_HALF_UP):f}".replace(".", ",")
    return text.replace("-", "−") + "%"


def _plain(value: Decimal, places: int = 2) -> str:
    return f"{Decimal(value).quantize(Decimal(1).scaleb(-places), rounding=ROUND_HALF_UP):f}".replace(".", ",")


def _break_even_price(p: dict, m: dict) -> Decimal | None:
    commission_pct = Decimal(p["commission_pct"])
    if commission_pct >= HUNDRED:
        return None
    per_unit = Decimal(p["cost_price"]) + Decimal(p["logistics_cost"])
    if m["sold"]:
        per_unit += m["ad"] / m["sold"]
    return per_unit / ((HUNDRED - commission_pct) / HUNDRED)


def _stock_left_text(stock_days: Decimal | None) -> str:
    if stock_days is not None and stock_days < 1:
        return "запаса хватит меньше чем на день"
    if stock_days is None:
        return "запас не рассчитан"
    return f"запаса хватит примерно на {int(stock_days)} дн."


def _order_text(m: dict, concise: bool = False) -> str:
    qty = m.get("order_qty")
    if not qty:
        return ""
    order_by = m.get("order_by")
    if order_by is None:
        return f"Заказать примерно {qty} шт. — {_stock_left_text(m.get('stock_days'))}."
    left = _stock_left_text(m.get("stock_days"))
    date_s = order_by.strftime("%d.%m.%Y")
    delivery = m.get("delivery_days")
    if order_by < m["today"]:
        if concise:
            return f"Заказать примерно {qty} шт. срочно (нужно было до {date_s})."
        return (
            f"Заказать примерно {qty} шт. срочно — поставка {delivery} дн., "
            f"{left} (нужно было до {date_s})."
        )
    if order_by == m["today"]:
        if concise:
            return f"Заказать примерно {qty} шт. сегодня ({date_s})."
        return f"Заказать примерно {qty} шт. сегодня ({date_s}) — поставка {delivery} дн., {left}."
    return f"Заказать примерно {qty} шт. до {date_s} — иначе остаток кончится раньше поставки."


def _target_price(p: dict, m: dict) -> Decimal | None:
    commission_pct = Decimal(p["commission_pct"])
    denominator = HUNDRED - commission_pct - TARGET_MARGIN
    if denominator <= 0:
        return None
    per_unit = Decimal(p["cost_price"]) + Decimal(p["logistics_cost"])
    if m["sold"]:
        per_unit += m["ad"] / m["sold"]
    return per_unit / (denominator / HUNDRED)


def advice(p: dict, m: dict, history: list[dict] | None = None) -> list[dict]:
    out: list[dict] = []
    sold, stock = m["sold"], m["stock"]
    price = Decimal(p["price"])
    commission_pct = Decimal(p["commission_pct"])
    ad = m["ad"]

    if price <= 0:
        return [{"level": "warn", "text": "Укажите цену товара — без неё нельзя посчитать выручку, убыток, маржу и рекламу."}]

    if commission_pct >= Decimal("25"):
        out.append({
            "level": "warn",
            "text": f"Комиссия площадки {_pct(commission_pct)} — высокая: с каждой штуки это {_rub(price * commission_pct / HUNDRED)}.",
        })

    if sold == 0:
        if m["unit_profit"] < 0:
            out.append({
                "level": "warn",
                "text": f"Цена после комиссии не покрывает себестоимость и логистику: с каждой продажи убыток {_rub(-m['unit_profit'])}.",
            })
        if m["days"] >= 30:
            text = f"Нет продаж {m['days']} дн. с момента размещения."
            if ad > 0:
                text += f" Реклама {_rub(ad)} уже потрачена впустую."
            out.append({"level": "danger", "text": text})
        elif ad > 0 and m["days"] >= 14:
            out.append({"level": "warn", "text": f"Продаж пока нет, а на рекламу уже ушло {_rub(ad)} — проверьте карточку и ставку."})
    else:
        if m["profit"] < 0:
            text = f"Убыток {_rub(-m['profit'])} при {sold} продажах."
            if commission_pct < HUNDRED:
                break_even = _break_even_price(p, m)
                text += f" Чтобы выйти в ноль, поднимите цену до {_rub(break_even)}"
                if ad > 0:
                    text += f" или сократите рекламу хотя бы на {_rub(min(ad, -m['profit']))}"
                text += "."
            out.append({"level": "danger", "text": text})
        elif m["margin"] is not None and m["margin"] < Decimal("15"):
            out.append({"level": "warn", "text": f"Маржа всего {_pct(m['margin'])} — при росте рекламы легко уйти в минус."})

        if ad > 0 and m["ad_share"] is not None:
            if m["margin"] is not None and m["ad_share"] > m["margin"]:
                out.append({"level": "danger", "text": f"Реклама съедает всю маржу: ДРР {_pct(m['ad_share'])} против маржи {_pct(m['margin'])}."})
            elif m["ad_share"] > Decimal("30"):
                out.append({"level": "warn", "text": f"ДРР {_pct(m['ad_share'])} — больше трети выручки уходит на рекламу. Проверьте окупаемость ставок."})

        today = m["today"]
        order_by = m.get("order_by")
        if stock == 0:
            out.append({"level": "danger", "text": "Товар закончился — вы теряете выручку. Оформите поставку."})
        elif m["stock_days"] is not None and m["stock_days"] < 14:
            if m["stock_days"] < 1:
                text = "Запаса хватит меньше чем на день — пора заказывать поставку."
            else:
                text = f"Запаса хватит примерно на {int(m['stock_days'])} дн. — пора заказывать поставку."
            if m.get("order_qty") and (order_by is None or order_by > today + timedelta(days=7)):
                text += " " + _order_text(m, concise=True)
            out.append({"level": "warn", "text": text})
        elif m["stock_days"] is not None and m["stock_days"] > 180:
            out.append({"level": "warn", "text": f"Запаса хватит на {int(m['stock_days'])} дн. — деньги заморожены в остатке, риск неликвида."})

        if stock > 0 and order_by is not None and m.get("order_qty") and order_by <= today + timedelta(days=7):
            out.append({
                "level": "danger" if order_by < today else "warn",
                "text": f"Риск поставки. {_order_text(m)}",
            })

    if history and len(history) >= 2:
        prev, last = history[-2], history[-1]
        if prev["revenue"] > 0:
            change = (last["revenue"] - prev["revenue"]) / prev["revenue"] * HUNDRED
            if change <= Decimal("-20"):
                out.append({
                    "level": "warn",
                    "text": (
                        f"Выручка падает: {last['month']} {_rub(last['revenue'])} против {_rub(prev['revenue'])} "
                        f"в {prev['month']} ({_pct(change)}). Проверьте цену, карточку и ставки рекламы."
                    ),
                })

    if not out:
        out.append({"level": "ok", "text": "Показатели в норме — следите за остатком и держите ДРР под контролем."})
    return out


def recommendation(
    p: dict, m: dict, history: list[dict] | None = None, creating: bool = False,
) -> dict:
    """Одно главное действие по товару с учётом текущих цифр и истории продаж."""
    if not p.get("active", True):
        return {
            "level": "warn",
            "text": "Товар снят с продажи. Верните его в продажу, когда снова будете готовы торговать: история и расчёты сохранятся.",
        }
    if Decimal(p["price"]) <= 0:
        return {
            "level": "warn",
            "text": "Укажите цену товара — без неё нельзя посчитать прибыль, маржу и риски.",
        }
    if m["stock"] == 0 and not creating:
        return {
            "level": "danger",
            "text": "Товара нет в наличии. Оформите поставку — без остатка продажи не пойдут, а реклама будет тратить бюджет впустую.",
        }
    if m["sold"] > 0 and m["profit"] < 0:
        text = f"Товар в убытке {_rub(-m['profit'])}. "
        break_even = _break_even_price(p, m)
        if break_even is not None:
            text += f"Поднимите цену хотя бы до {_rub(break_even)}"
            if m["ad"] > 0:
                text += f" или сократите рекламу на {_rub(min(m['ad'], -m['profit']))}"
            text += "."
        else:
            text += "Снизьте себестоимость, логистику или рекламу."
        return {"level": "danger", "text": text}
    change = m.get("last_revenue_change")
    if change is not None and change <= Decimal("-20"):
        return {
            "level": "warn",
            "text": f"Выручка последнего месяца упала на {_pct(change)} к предыдущему. Проверьте цену, карточку и ставки рекламы, пока падение не съело прибыль.",
        }
    today = m.get("today")
    order_by = m.get("order_by")
    if order_by is not None and m.get("order_qty") and today is not None and order_by <= today + timedelta(days=7):
        return {"level": "danger" if order_by < today else "warn", "text": _order_text(m)}
    if m["stock_days"] is not None and m["stock_days"] < 14:
        if m.get("order_qty"):
            text = _order_text(m)
            if order_by is None:
                text = text.rstrip(".") + ", пора заказывать поставку."
        elif m["stock_days"] < 1:
            text = "Запаса хватит меньше чем на день — срочно закажите поставку."
        else:
            text = f"Запаса хватит примерно на {int(m['stock_days'])} дн. — пора заказывать поставку."
        return {"level": "warn", "text": text}
    if m["ad"] > 0 and m["ad_share"] is not None and m["ad_share"] > Decimal("30"):
        return {
            "level": "warn",
            "text": f"ДРР {_pct(m['ad_share'])} — больше трети выручки уходит на рекламу. Снизьте ставки или отключите слабые кампании.",
        }
    if m["sold"] == 0:
        return {
            "level": "warn",
            "text": "Продаж пока нет. Проверьте цену по безубыточности, карточку товара и рекламные ставки — при нулевом спросе реклама только тратит бюджет.",
        }
    if m["margin"] is not None and m["margin"] < Decimal("15"):
        return {
            "level": "warn",
            "text": f"Маржа {_pct(m['margin'])} — слишком тонкая. Поднимите цену или снизьте себестоимость и логистику.",
        }
    if m["stock_days"] is not None and m["stock_days"] > 180:
        return {
            "level": "warn",
            "text": f"Остатка хватит на {int(m['stock_days'])} дн. — закупки лучше приостановить, иначе деньги заморожены в складе.",
        }
    text = "Товар прибыльный"
    if m["margin"] is not None:
        text += f", маржа {_pct(m['margin'])}"
    text += ". Держите запас и следите за ДРР, чтобы прибыль не ушла в минус."
    if m.get("order_qty"):
        text += " " + _order_text(m)
    return {"level": "ok", "text": text}


def field_hints(p: dict, m: dict) -> dict[str, str]:
    """Подсказка под каждым полем: общая характеристика или расчёт из текущих вводных."""
    price = Decimal(p["price"])
    commission_pct = Decimal(p["commission_pct"])
    cost_price = Decimal(p["cost_price"])
    logistics_cost = Decimal(p["logistics_cost"])
    sold, stock = m["sold"], m["stock"]
    ad = m["ad"]
    marketplace = str(p.get("marketplace", "")).strip()

    hints: dict[str, str] = {}
    hints["name"] = "Название видно в списке и в отчётах. Коротко укажите, что это за товар и ключевой параметр: объём, размер, цвет."
    hints["marketplace"] = (
        f"Площадка «{marketplace}». От неё зависят комиссия, логистика и спрос — сверьте ставки с тарифом площадки."
        if marketplace else "Укажите маркетплейс: от площадки зависят комиссия, логистика и спрос."
    )
    hints["date_added"] = (
        f"Товар в продаже {m['days']} дн. Для надёжной оценки спроса нужно хотя бы 14–30 дней."
    )

    break_even = _break_even_price(p, m)
    target = _target_price(p, m)
    if price <= 0:
        hints["price"] = "Укажите цену товара — от неё считаются выручка, безубыточность, маржа и комиссия."
    elif break_even is None:
        hints["price"] = "Комиссия 100% — при такой ставке любая цена убыточна. Снизьте комиссию."
    elif sold == 0:
        parts = [f"Безубыточная цена без рекламы — {_rub(break_even)}."]
        if target is not None:
            parts.append(f"Для маржи {int(TARGET_MARGIN)}% ставьте около {_rub(target)}.")
        if ad > 0:
            parts.append("Реклама не учтена: продаж ещё нет, её стоимость ляжет на каждую будущую штуку.")
        else:
            parts.append("Реклама не учтена — добавьте расход, чтобы увидеть полную картину.")
        hints["price"] = " ".join(parts)
    else:
        parts = [f"Безубыточная цена — {_rub(break_even)}."]
        if target is not None:
            parts.append(f"Для маржи {int(TARGET_MARGIN)}% ставьте около {_rub(target)}.")
        if m["profit"] < 0 or price < break_even:
            parts.append(f"Текущая цена {_rub(price)} ниже безубыточной — товар в минусе.")
        else:
            parts.append(f"Текущая цена {_rub(price)} даёт маржу {_pct(m['margin'])}.")
        hints["price"] = " ".join(parts)

    net_per_unit = price * (HUNDRED - commission_pct) / HUNDRED
    parts = [f"После комиссии с каждой штуки остаётся {_rub(net_per_unit)} (ставка {_pct(commission_pct)})."]
    if m["unit_profit"] < 0:
        parts.append(f"Этого не хватает на себестоимость и логистику: убыток {_rub(-m['unit_profit'])} с штуки.")
    else:
        parts.append(f"После себестоимости и логистики прибыль с штуки — {_rub(m['unit_profit'])}.")
    if commission_pct >= Decimal("25"):
        parts.append("Ставка высокая — проверьте тариф площадки.")
    hints["commission_pct"] = " ".join(parts)

    if price > 0:
        share = cost_price / price * HUNDRED
        hints["cost_price"] = (
            f"Себестоимость {_rub(cost_price)} — {_pct(share)} от цены. "
            f"Себестоимость и логистика вместе: {_rub(cost_price + logistics_cost)} на штуку."
        )
        total_share = (logistics_cost + price * commission_pct / HUNDRED) / price * HUNDRED
        hints["logistics_cost"] = (
            f"Логистика {_rub(logistics_cost)} за штуку. "
            f"Комиссия и логистика вместе забирают {_pct(total_share)} цены."
        )
    else:
        hints["cost_price"] = f"Себестоимость {_rub(cost_price)}. Укажите цену, чтобы увидеть её долю в цене."
        hints["logistics_cost"] = f"Логистика {_rub(logistics_cost)} за штуку. Укажите цену, чтобы увидеть её долю в цене."

    if sold == 0:
        hints["sold_qty"] = "Продаж пока нет. После первых продаж здесь появится скорость спроса и выручка."
    elif m["daily_sales"] is None:
        hints["sold_qty"] = (
            f"Продано {sold} шт., но истории по месяцам нет — спрос в день не рассчитан. "
            f"Выручка {_rub(m['revenue'])}."
        )
    else:
        hints["sold_qty"] = (
            f"Продано {sold} шт., спрос {_plain(m['daily_sales'])} шт./день. "
            f"Выручка {_rub(m['revenue'])}."
        )

    daily = m["daily_sales"]
    if daily and daily > 0 and m["stock_days"] is not None:
        if stock == 0:
            hints["stock_qty"] = "Остаток нулевой — продажи остановятся. Оформите поставку."
        elif m["stock_days"] < 1:
            hints["stock_qty"] = (
                f"Остатка {stock} шт. хватит меньше чем на день при спросе {_plain(daily)} шт./день. "
                "Пора заказывать поставку."
            )
        else:
            text = (
                f"Остатка {stock} шт. хватит примерно на {int(m['stock_days'])} дн. "
                f"при спросе {_plain(daily)} шт./день."
            )
            if m["stock_days"] < 14:
                text += " Пора заказывать поставку."
            elif m["stock_days"] > 180:
                text += " Остаток большой — деньги заморожены."
            hints["stock_qty"] = text
        if m.get("order_qty"):
            hints["stock_qty"] += " " + _order_text(m, concise=True)
    elif stock == 0:
        hints["stock_qty"] = "Остаток нулевой — продавать нечего."
    elif daily is None:
        hints["stock_qty"] = (
            f"Истории продаж по месяцам пока нет — спрос неизвестен, запас {stock} шт. в днях не рассчитан."
        )
    else:
        hints["stock_qty"] = f"Продаж ещё не было, спрос неизвестен — запас {stock} шт. в днях пока не оценить."

    delivery_days = p.get("delivery_days")
    if delivery_days is None:
        hints["delivery_days"] = (
            "Срок поставки не указан. Укажите, сколько дней идёт товар от заказа до склада, "
            "— посчитаем дату и объём заказа."
        )
    else:
        text = f"Поставка идёт {int(delivery_days)} дн."
        if m.get("order_qty"):
            text += " " + _order_text(m, concise=True)
        elif stock == 0:
            text += " Остаток нулевой — оформите поставку."
        elif daily is None:
            text += " Добавьте историю продаж, чтобы посчитать дату и объём заказа."
        else:
            text += " Запас пока покрывает ближайшие 30 дней — срочный заказ не нужен."
        hints["delivery_days"] = text

    max_ad = m["payout"] - m["cost"] - m["logistics"]
    if sold == 0:
        if m["unit_profit"] <= 0:
            hints["ad_spend"] = "Даже без рекламы цена не покрывает себестоимость и логистику — сначала поднимите цену или снизьте затраты."
        else:
            text = f"С каждой проданной штуки на рекламу можно тратить до {_rub(m['unit_profit'])} — иначе убыток."
            if ad > 0:
                text += f" Сейчас на рекламу ушло {_rub(ad)}, продаж пока нет."
            hints["ad_spend"] = text
    elif max_ad < 0:
        hints["ad_spend"] = "Даже без рекламы товар убыточен — поднимите цену или снизьте себестоимость и логистику."
    else:
        share = f", ДРР {_pct(m['ad_share'])}" if m["ad_share"] is not None else ""
        text = (
            f"Максимум рекламы, чтобы не уйти в минус: {_rub(max_ad)} "
            f"(сейчас {_rub(ad)}{share})."
        )
        if ad > max_ad:
            text += f" Перерасход {_rub(ad - max_ad)} — товар в минусе."
        elif ad > 0:
            text += f" Запас до нуля: {_rub(max_ad - ad)}."
        hints["ad_spend"] = text

    return hints
