import io
import json
import shutil
import urllib.error
from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pytest

import metrics
import storage
import telegram
from app import (
    _format_number, _process_bot_update, _telegram_bot_response, _telegram_product_report,
    _telegram_report, _truncate_telegram, create_app,
)

ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture
def data_dir(tmp_path):
    for name in (storage.PRODUCTS_FILE, storage.HISTORY_FILE):
        shutil.copy(ROOT / name, tmp_path / name)
    # Рабочие CSV могут содержать товары, добавленные пользователем; тесты ждут демо-набор.
    storage.write_products(tmp_path, [
        {**p, "active": True} for p in storage.read_products(tmp_path) if p["id"] <= 10
    ])
    storage.write_history(tmp_path, [h for h in storage.read_history(tmp_path) if h["product_id"] <= 10])
    return tmp_path


@pytest.fixture
def client(data_dir):
    app = create_app(data_dir)
    app.config.update(TESTING=True)
    return app.test_client()


def make_product(**overrides):
    base = {
        "id": 1, "date_added": "2026-12-01", "name": "Тест", "marketplace": "Ozon",
        "price": Decimal("1000"), "commission_pct": Decimal("10"),
        "price_after_commission": Decimal("900"), "cost_price": Decimal("100"),
        "logistics_cost": Decimal("50"), "sold_qty": 100, "stock_qty": 50,
        "ad_spend": Decimal("0"),
    }
    base.update(overrides)
    return base


def valid_form(**overrides):
    form = {
        "name": "Тестовый товар", "marketplace": "Ozon", "date_added": "2026-01-15",
        "price": "1000", "commission_pct": "10", "cost_price": "300,50",
        "logistics_cost": "50", "sold_qty": "10", "stock_qty": "5", "ad_spend": "500,25",
        "active": "1",
    }
    form.update(overrides)
    return form


def test_calculate_healthy_product():
    product = make_product()
    m = metrics.calculate(product, date(2026, 12, 30))
    # 1000*0.9*100 - 100*100 - 50*100 = 75000
    assert m["revenue"] == Decimal("100000")
    assert m["profit"] == Decimal("75000")
    assert m["margin"] == Decimal("75")
    assert m["ad_share"] == Decimal("0")
    assert m["stock_days"] == Decimal("15")
    levels = [a["level"] for a in metrics.advice(product, m)]
    assert levels == ["ok"]


def test_loss_advice_suggests_break_even_price():
    product = make_product(
        price=Decimal("500"), cost_price=Decimal("400"), logistics_cost=Decimal("50"),
        sold_qty=10, ad_spend=Decimal("2000"), stock_qty=5,
    )
    m = metrics.calculate(product, date(2026, 12, 30))
    assert m["profit"] == Decimal("-2000")
    texts = " ".join(a["text"] for a in metrics.advice(product, m))
    assert "Убыток" in texts
    assert "722 ₽" in texts  # (400 + 50 + 2000/10) / 0.9 = 722.2


def test_stock_and_ad_advice():
    product = make_product(stock_qty=3, ad_spend=Decimal("40000"))  # ДРР 40%, маржа 35%
    m = metrics.calculate(product, date(2026, 12, 30))
    assert m["stock_days"] < 14
    items = metrics.advice(product, m)
    text = " ".join(a["text"] for a in items)
    assert "поставку" in text
    assert "съедает всю маржу" in text
    assert any(a["level"] == "warn" for a in items)


def test_no_sales_advice():
    product = make_product(sold_qty=0, stock_qty=10, ad_spend=Decimal("3000"), date_added="2026-10-01")
    m = metrics.calculate(product, date(2026, 12, 30))
    items = metrics.advice(product, m)
    assert any("Нет продаж" in a["text"] and "впустую" in a["text"] for a in items)
    assert all(a["level"] == "danger" for a in items)


def test_form_validation_and_commission_price():
    data, errors = storage.parse_product_form(valid_form())
    assert errors == []
    assert data["price_after_commission"] == Decimal("900.00")
    assert data["cost_price"] == Decimal("300.50")
    assert data["delivery_days"] is None

    data, errors = storage.parse_product_form(valid_form(delivery_days="14"))
    assert errors == [] and data["delivery_days"] == 14
    data, errors = storage.parse_product_form(valid_form(delivery_days="0"))
    assert errors == [] and data["delivery_days"] == 0
    for bad in ("-1", "abc", "366", "1.5"):
        _, errors = storage.parse_product_form(valid_form(delivery_days=bad))
        assert any("Срок поставки" in e or "«Срок поставки" in e for e in errors), bad

    data, errors = storage.parse_product_form({})
    assert len(errors) >= 8

    _, errors = storage.parse_product_form(valid_form(price="-5", commission_pct="120", sold_qty="1.5", name=""))
    assert any("Цена" in e for e in errors)
    assert any("100%" in e for e in errors)
    assert any("целым" in e for e in errors)
    assert any("название" in e for e in errors)

    tomorrow = (date.today() + timedelta(days=1)).isoformat()
    _, errors = storage.parse_product_form(valid_form(date_added=tomorrow, name="x" * 201))
    assert any("позже сегодняшнего" in e for e in errors)
    assert any("200 символов" in e for e in errors)


def test_form_rejects_non_finite_huge_and_rounds_money():
    for bad in ("NaN", "Infinity", "-Infinity", "1e13"):
        _, errors = storage.parse_product_form(valid_form(price=bad))
        assert any("должно быть числом" in e for e in errors), bad
    _, errors = storage.parse_product_form(valid_form(sold_qty="999999999999"))
    assert any("слишком большое" in e for e in errors)

    data, errors = storage.parse_product_form(valid_form(price="1000.005", commission_pct="12.345"))
    assert errors == []
    assert data["price"] == Decimal("1000.01")
    assert data["commission_pct"] == Decimal("12.35")
    preview = storage.preview_product(valid_form(price="1000.005"))
    assert preview["price"] == Decimal("1000.01")


def test_storage_roundtrip_bom_and_delete(data_dir):
    raw = (data_dir / storage.PRODUCTS_FILE).read_bytes()
    assert raw.startswith(b"\xef\xbb\xbf")
    assert b"1290,00" in raw

    data, errors = storage.parse_product_form(valid_form())
    assert not errors
    created = storage.add_product(data_dir, data)
    assert created["id"] == 11
    assert len(storage.read_products(data_dir)) == 11

    history = storage.read_history(data_dir)
    history.append({"product_id": 11, "month": "2026-12", "sold_qty": 2, "revenue": Decimal("1000.50")})
    storage.write_history(data_dir, history)

    storage.update_product(data_dir, 11, {**data, "name": "Переименован"})
    assert storage.read_products(data_dir)[-1]["name"] == "Переименован"

    assert storage.delete_product(data_dir, 11) is True
    assert len(storage.read_products(data_dir)) == 10
    assert all(h["product_id"] != 11 for h in storage.read_history(data_dir))
    assert any(h["product_id"] == 1 for h in storage.read_history(data_dir))
    assert storage.delete_product(data_dir, 999) is False


def test_routes_crud(client, data_dir):
    resp = client.get("/")
    assert resp.status_code == 200
    page = resp.get_data(as_text=True)
    assert "Термокружка 450 мл" in page
    assert "Без явных рисков" in page
    assert "~" in page and "дн." in page

    assert client.get("/products/new").status_code == 200

    resp = client.post("/products/new", data=valid_form(name=""), follow_redirects=False)
    assert resp.status_code == 400
    assert len(storage.read_products(data_dir)) == 10

    resp = client.post("/products/new", data=valid_form())
    assert resp.status_code == 302
    assert len(storage.read_products(data_dir)) == 11

    resp = client.get("/products/11/edit")
    assert resp.status_code == 200
    assert "Тестовый товар" in resp.get_data(as_text=True)
    assert "Риски и что улучшить" in resp.get_data(as_text=True)
    assert "Хватит запаса" in resp.get_data(as_text=True)

    resp = client.post("/products/11/edit", data=valid_form(name="Обновлённое имя", price="1200"))
    assert resp.status_code == 302
    updated = storage.read_products(data_dir)[-1]
    assert updated["name"] == "Обновлённое имя"
    assert updated["price"] == Decimal("1200")
    assert updated["price_after_commission"] == Decimal("1080.00")

    resp = client.post("/products/11/edit", data=valid_form(sold_qty="-1"))
    assert resp.status_code == 400
    assert len(storage.read_products(data_dir)) == 11

    resp = client.post("/products/11/delete")
    assert resp.status_code == 302
    assert len(storage.read_products(data_dir)) == 10

    resp = client.get("/products/999/edit")
    assert resp.status_code == 404
    assert "Страница не найдена" in resp.get_data(as_text=True)
    assert client.post("/products/999/delete").status_code == 404
    assert client.post("/api/calculate", json={}).status_code == 200


def test_history_csv_has_sold_qty_and_sums(data_dir):
    text = (data_dir / storage.HISTORY_FILE).read_text(encoding="utf-8-sig")
    assert text.splitlines()[0] == "product_id;month;sold_qty;revenue"
    history = storage.read_history(data_dir)
    for product in storage.read_products(data_dir):
        units = sum(h["sold_qty"] for h in history if h["product_id"] == product["id"])
        assert units == product["sold_qty"]


def test_field_hints_cover_all_fields_and_break_even():
    product = make_product(
        price=Decimal("1000"), cost_price=Decimal("400"), logistics_cost=Decimal("50"),
        sold_qty=10, stock_qty=30, ad_spend=Decimal("0"),
    )
    m = metrics.calculate(product, date(2026, 12, 30))
    hints = metrics.field_hints(product, m)
    assert set(hints) == {
        "name", "marketplace", "date_added", "price", "commission_pct",
        "cost_price", "logistics_cost", "sold_qty", "stock_qty", "delivery_days", "ad_spend",
    }
    assert "500 ₽" in hints["price"]  # (400 + 50) / 0.9
    assert "643 ₽" in hints["price"]  # (400 + 50) / 0.7
    assert "4\u00a0500 ₽" in hints["ad_spend"]  # 9000 - 4000 - 500
    assert "на 90 дн." in hints["stock_qty"]
    assert "900 ₽" in hints["commission_pct"]


def test_no_sales_price_hint_marks_ad_not_counted():
    product = make_product(sold_qty=0, stock_qty=20, ad_spend=Decimal("3000"))
    m = metrics.calculate(product, date(2026, 12, 30))
    hints = metrics.field_hints(product, m)
    assert "без рекламы" in hints["price"]
    assert "Реклама не учтена" in hints["price"]
    assert "продаж пока нет" in hints["ad_spend"]


def test_delivery_days_form_storage_template_and_api(client, data_dir):
    page = client.get("/products/new").get_data(as_text=True)
    assert 'name="delivery_days"' in page
    assert 'id="tip-delivery_days"' in page and 'data-tip-for="delivery_days"' in page
    assert "Срок поставки, дней" in page
    assert page.index('name="stock_qty"') < page.index('name="delivery_days"') < page.index('name="ad_spend"')

    resp = client.post("/products/new", data=valid_form(name="Срок поставки", delivery_days="14"))
    assert resp.status_code == 302
    created = storage.read_products(data_dir)[-1]
    assert created["delivery_days"] == 14
    assert storage.product_to_form(created)["delivery_days"] == "14"
    page = client.get(f"/products/{created['id']}/edit").get_data(as_text=True)
    assert 'name="delivery_days" value="14"' in page

    # Старые CSV без колонки delivery_days читаются как «срок не указан».
    legacy = data_dir / "legacy.csv"
    legacy.write_text(
        "id;date_added;name;marketplace;price;commission_pct;price_after_commission;"
        "cost_price;logistics_cost;sold_qty;stock_qty;ad_spend;photo\n"
        "1;2026-01-15;X;Ozon;1000;10;900;300;50;10;5;500;\n",
        encoding="utf-8-sig",
    )
    (data_dir / storage.PRODUCTS_FILE).write_bytes(legacy.read_bytes())
    assert storage.read_products(data_dir)[0]["delivery_days"] is None

    payload = client.post("/api/calculate?pid=1", json={**valid_form(), "delivery_days": "14"}).get_json()
    assert "Срок поставки" in payload["hints"]["delivery_days"] or "Поставка идёт 14 дн." in payload["hints"]["delivery_days"]
    assert "delivery_days" in payload["hints"]


def test_supply_plan_order_qty_deadline_and_risk():
    today = date(2026, 12, 30)
    history = [
        {"product_id": 1, "month": "2026-10", "sold_qty": 20, "revenue": Decimal("48000")},
        {"product_id": 1, "month": "2026-11", "sold_qty": 25, "revenue": Decimal("60000")},
        {"product_id": 1, "month": "2026-12", "sold_qty": 30, "revenue": Decimal("72000")},
    ]
    product = make_product(
        sold_qty=75, stock_qty=18, delivery_days=30, ad_spend=Decimal("6500"),
        price=Decimal("2400"), cost_price=Decimal("1100"), logistics_cost=Decimal("140"),
        date_added="2026-09-20",
    )
    m = metrics.calculate(product, today, history)
    assert m["order_qty"] == 32
    assert m["order_by"] == date(2026, 12, 21)
    rec = metrics.recommendation(product, m, history)
    assert rec["level"] == "danger"
    assert "Заказать примерно 32 шт. срочно" in rec["text"]
    assert "нужно было до 21.12.2026" in rec["text"]
    advice_text = " ".join(a["text"] for a in metrics.advice(product, m, history))
    assert "Риск поставки" in advice_text and "Заказать примерно 32 шт. срочно" in advice_text
    hints = metrics.field_hints(product, m)
    assert "Заказать примерно 32 шт. срочно" in hints["stock_qty"]
    assert "Поставка идёт 30 дн." in hints["delivery_days"]
    assert "Заказать примерно 32 шт." in hints["delivery_days"]

    # Срок поставки равен запасу — заказывать нужно сегодня; за 5 дней до конца — дата в будущем.
    history_one = [
        {"product_id": 1, "month": "2026-11", "sold_qty": 30, "revenue": Decimal("30000")},
        {"product_id": 1, "month": "2026-12", "sold_qty": 30, "revenue": Decimal("30000")},
    ]
    for delivery, expected_date, expected_qty, phrase in (
        (20, "30.12.2026", 30, "сегодня"),
        (15, "04.01.2027", 25, "до 04.01.2027"),
    ):
        p = make_product(sold_qty=60, stock_qty=20, delivery_days=delivery)
        mm = metrics.calculate(p, today, history_one)
        assert mm["order_qty"] == expected_qty, delivery
        rr = metrics.recommendation(p, mm, history_one)
        assert rr["level"] == "warn" and "Заказать примерно" in rr["text"]
        assert expected_date in rr["text"] and phrase in rr["text"]
        assert any("Риск поставки" in a["text"] for a in metrics.advice(p, mm, history_one))

    # Без срока поставки считаем закупку на 30 дней и показываем запас в днях.
    p = make_product(sold_qty=60, stock_qty=20)
    mm = metrics.calculate(p, today, history_one)
    assert mm["delivery_days"] is None and mm["order_by"] is None and mm["order_qty"] == 10
    assert "Заказать примерно 10 шт." in metrics.recommendation(p, mm, history_one)["text"]
    assert "Срок поставки не указан" in metrics.field_hints(p, mm)["delivery_days"]


def test_history_falling_revenue_advice():
    product = make_product()
    m = metrics.calculate(product, date(2026, 12, 30))
    history = [
        {"product_id": 1, "month": "2026-11", "sold_qty": 10, "revenue": Decimal("10000")},
        {"product_id": 1, "month": "2026-12", "sold_qty": 5, "revenue": Decimal("5000")},
    ]
    items = metrics.advice(product, m, history)
    text = " ".join(a["text"] for a in items)
    assert "Выручка падает" in text
    assert "−50,0%" in text
    assert any(a["level"] == "warn" for a in items)


def test_preview_product_tolerates_empty_and_garbage():
    preview = storage.preview_product({})
    assert preview["price"] == Decimal("0")
    assert preview["commission_pct"] == Decimal("0")
    assert preview["date_added"] == date.today().isoformat()
    m = metrics.calculate(preview)
    assert m["profit"] == Decimal("0")
    assert metrics.field_hints(preview, m)["price"]

    preview = storage.preview_product({"price": "abc", "commission_pct": "150", "sold_qty": "-3", "date_added": "xx"})
    assert preview["price"] == Decimal("0")
    assert preview["commission_pct"] == Decimal("100")
    assert preview["sold_qty"] == 0

    preview = storage.preview_product({"price": "NaN", "cost_price": "Infinity", "stock_qty": "999999999999"})
    assert preview["price"] == Decimal("0")
    assert preview["cost_price"] == Decimal("0")
    assert preview["stock_qty"] == storage.MAX_QTY
    m = metrics.calculate(preview)
    assert m["profit"] == Decimal("0")


def test_api_calculate_live(client, data_dir):
    resp = client.post("/api/calculate?pid=1", json=valid_form())
    assert resp.status_code == 200
    payload = resp.get_json()
    assert set(payload) == {"metrics", "advice", "hints", "recommendation"}
    for key in ("revenue", "commission", "cost_total", "logistics_total", "ad_spend", "profit"):
        assert payload["metrics"][key].endswith("₽")
    assert payload["metrics"]["profit"].endswith("₽")
    assert payload["metrics"]["stock_days"].endswith("дн.")
    assert payload["metrics"]["avg_monthly_revenue"].endswith("₽")
    assert payload["metrics"]["break_even_price"].endswith("₽")
    assert payload["recommendation"]["text"] and payload["recommendation"]["level"] in {"ok", "warn", "danger"}
    assert "Безубыточная цена" in payload["hints"]["price"]
    assert payload["advice"][0]["level"] in {"ok", "warn", "danger"}

    resp = client.post("/api/calculate", json={"price": "abc", "date_added": ""})
    assert resp.status_code == 200
    assert resp.get_json()["metrics"]["revenue"] == "0,00 ₽"

    resp = client.post("/api/calculate", json={**valid_form(), "commission_pct": "100"})
    assert "Комиссия 100%" in resp.get_json()["hints"]["price"]

    for bad_payload in ([], "строка", 42):
        resp = client.post("/api/calculate", json=bad_payload)
        assert resp.status_code == 200
        assert resp.get_json()["metrics"]["revenue"] == "0,00 ₽"

    # Без истории спрос неизвестен, а не sold_qty / 1 день для товара, созданного сегодня.
    resp = client.post(
        "/api/calculate",
        json={**valid_form(), "sold_qty": "1000", "stock_qty": "1", "date_added": date.today().isoformat()},
    )
    payload = resp.get_json()
    assert payload["metrics"]["daily_sales"] == "—"
    assert payload["metrics"]["stock_days"] == "—"
    assert "истории по месяцам нет" in payload["hints"]["sold_qty"]
    assert "Истории продаж по месяцам пока нет" in payload["hints"]["stock_qty"]

    # С историей спрос считается по среднему за месяцы (1 месяц = 30 дней).
    resp = client.post("/api/calculate?pid=1", json=valid_form())
    payload = resp.get_json()
    history = [h for h in storage.read_history(data_dir) if h["product_id"] == 1]
    daily = Decimal(sum(h["sold_qty"] for h in history)) / Decimal(len(history) * 30)
    stock_days = Decimal("5") / daily
    assert payload["metrics"]["daily_sales"] == _format_number(daily, 2) + " шт./день"
    assert payload["metrics"]["stock_days"] == (
        "меньше дня" if stock_days < 1 else _format_number(stock_days, 0) + " дн."
    )


def test_history_form_validation_and_upsert(client, data_dir):
    for bad in (
        {"month": "2026-13", "sold_qty": "5"},
        {"month": "2026-12", "sold_qty": "abc"},
        {"month": "2026-12", "sold_qty": "-1"},
        {"month": "2026-12", "sold_qty": "5.5"},
        {"month": "", "sold_qty": ""},
    ):
        resp = client.post("/products/1/history", data=bad, follow_redirects=True)
        assert resp.status_code == 200
        assert "flash-error" in resp.get_data(as_text=True)
        assert len(storage.read_history(data_dir)) == 75
    assert client.post("/products/999/history", data={"month": "2026-12", "sold_qty": "5"}).status_code == 404

    resp = client.post("/products/new", data=valid_form(name="Без истории", sold_qty="100", stock_qty="200"))
    assert resp.status_code == 302
    new_id = storage.read_products(data_dir)[-1]["id"]
    page = client.get(f"/products/{new_id}/edit").get_data(as_text=True)
    assert "Истории пока нет" in page
    assert 'data-bind="daily_sales">—</dd>' in page
    assert 'name="month"' in page and f'/products/{new_id}/history' in page
    assert 'id="history-revenue"' in page and "readonly" in page and "Считается сама" in page
    assert 'name="revenue"' not in page

    # Цена товара 1000 ₽: выручка считается сама, присланное вручную значение игнорируется.
    resp = client.post(
        f"/products/{new_id}/history",
        data={"month": "2026-12", "sold_qty": "5", "revenue": "999999"},
        follow_redirects=True,
    )
    assert resp.status_code == 200
    assert "История за 2026-12 сохранена." in resp.get_data(as_text=True)
    rows = [h for h in storage.read_history(data_dir) if h["product_id"] == new_id]
    assert rows == [{"product_id": new_id, "month": "2026-12", "sold_qty": 5, "revenue": Decimal("5000.00")}]
    assert storage.read_products(data_dir)[-1]["sold_qty"] == 5
    page = client.get(f"/products/{new_id}/edit").get_data(as_text=True)
    assert "0,17 шт./день" in page
    assert 'class="month-edit" data-month="2026-12" data-qty="5"' in page

    client.post(f"/products/{new_id}/history", data={"month": "2026-12", "sold_qty": "10"})
    rows = [h for h in storage.read_history(data_dir) if h["product_id"] == new_id]
    assert len(rows) == 1 and rows[0]["sold_qty"] == 10 and rows[0]["revenue"] == Decimal("10000.00")
    assert storage.read_products(data_dir)[-1]["sold_qty"] == 10

    js = client.get("/static/form.js").get_data(as_text=True)
    assert "history-revenue" in js and "dataset.price" in js
    # Кнопки ✎ лежат в таблице вне формы — обработчик должен искать их по документу.
    assert 'document.querySelectorAll(".month-edit[data-month]")' in js
    assert "historyForm.querySelectorAll(\".month-edit" not in js
    assert "Сохранить изменения" in js


def test_history_year_tabs_filter_and_preserve_year(client, data_dir):
    this_year = date.today().year
    past_year = this_year - 1
    history = storage.read_history(data_dir)
    history += [
        {"product_id": 1, "month": f"{past_year}-11", "sold_qty": 7, "revenue": Decimal("9030.00")},
        {"product_id": 1, "month": f"{past_year}-12", "sold_qty": 9, "revenue": Decimal("11610.00")},
    ]
    storage.write_history(data_dir, history)

    page = client.get("/products/1/edit").get_data(as_text=True)
    assert 'class="year-tabs"' in page
    assert f"year={this_year}" in page and f"year={past_year}" in page
    assert f'data-month="{this_year}-03"' in page
    assert f'data-month="{past_year}-11"' not in page

    page = client.get(f"/products/1/edit?year={past_year}").get_data(as_text=True)
    assert 'class="year-tab active"' in page
    assert f'data-month="{past_year}-11" data-qty="7"' in page
    assert f'data-month="{this_year}-03"' not in page

    # Правка месяца из прошлого года возвращает в тот же год.
    resp = client.post("/products/1/history", data={"month": f"{past_year}-11", "sold_qty": "8"})
    assert resp.status_code == 302
    assert resp.headers["Location"].endswith(f"/products/1/edit?year={past_year}#history")
    page = client.get(resp.headers["Location"]).get_data(as_text=True)
    assert f'data-month="{past_year}-11" data-qty="8"' in page

    # Если продажи только за прошлый год, он показывается по умолчанию без переключателя.
    client.post("/products/new", data=valid_form(name="Прошлогодний товар", sold_qty="0", stock_qty="10"))
    pid = storage.read_products(data_dir)[-1]["id"]
    client.post(f"/products/{pid}/history", data={"month": f"{past_year}-05", "sold_qty": "3"})
    page = client.get(f"/products/{pid}/edit").get_data(as_text=True)
    assert 'class="year-tabs"' not in page
    assert f'data-month="{past_year}-05" data-qty="3"' in page

    # В неактивной карточке переключатель годов и просмотр остаются, редактирование скрыто.
    storage.update_product(data_dir, 1, {"active": False})
    page = client.get(f"/products/1/edit?year={past_year}").get_data(as_text=True)
    assert 'class="year-tabs"' in page and f"<td>{past_year}-11</td>" in page
    assert 'class="month-edit"' not in page


def test_history_revenue_changes_and_new_metrics(client, data_dir):
    past_year = date.today().year - 1
    this_year = date.today().year
    client.post("/products/new", data=valid_form(name="Динамика", sold_qty="0", stock_qty="10"))
    pid = storage.read_products(data_dir)[-1]["id"]
    for month, qty in ((f"{past_year}-11", "10"), (f"{past_year}-12", "5"), (f"{this_year}-01", "15")):
        client.post(f"/products/{pid}/history", data={"month": month, "sold_qty": qty})

    page = client.get(f"/products/{pid}/edit?year={past_year}").get_data(as_text=True)
    assert "Δ выручки" in page
    assert '<td class="num delta-cell ">—</td>' in page
    assert '<td class="num delta-cell neg">−50,0%</td>' in page
    assert 'data-bind="avg_monthly_revenue">10\u00a0000 ₽' in page
    assert 'data-bind="break_even_price">408 ₽' in page
    assert 'class="recommendation recommendation-ok"' in page and "Товар прибыльный" in page

    page = client.get(f"/products/{pid}/edit?year={this_year}").get_data(as_text=True)
    assert '<td class="num delta-cell pos">+200,0%</td>' in page

    js = client.get("/static/form.js").get_data(as_text=True)
    assert "avg_monthly_revenue" in js and "break_even_price" in js and "data-recommendation" in js


def test_dashboard_monthly_revenue_change(client, data_dir):
    storage.write_history(data_dir, [
        {"product_id": 1, "month": "2025-11", "sold_qty": 2, "revenue": Decimal("10000")},
        {"product_id": 1, "month": "2025-12", "sold_qty": 1, "revenue": Decimal("5000")},
    ])
    page = client.get("/").get_data(as_text=True)
    assert "month-delta neg" in page and "−50,0%" in page
    assert "2025-11" in page and "2025-12" in page


def test_history_changes_and_recommendation_branches():
    assert metrics.history_changes([
        {"revenue": Decimal("10000")}, {"revenue": Decimal("5000")}, {"revenue": Decimal("15000")},
    ]) == [None, Decimal("-50.0"), Decimal("200")]
    assert metrics.history_changes([]) == []

    today = date(2026, 12, 30)
    product = make_product()
    history = [
        {"product_id": 1, "month": "2026-11", "sold_qty": 10, "revenue": Decimal("10000")},
        {"product_id": 1, "month": "2026-12", "sold_qty": 5, "revenue": Decimal("5000")},
    ]
    m = metrics.calculate(product, today, history)
    assert m["avg_monthly_revenue"] == Decimal("7500")
    assert m["last_revenue_change"] == Decimal("-50.0")
    assert m["break_even_price"] == Decimal("166.6666666666666666666666667")
    rec = metrics.recommendation(product, m, history)
    assert rec["level"] == "warn" and "упала на −50,0%" in rec["text"]

    def check(overrides, expected, level=None, history_arg=None):
        p = make_product(**overrides)
        mm = metrics.calculate(p, today, history_arg)
        r = metrics.recommendation(p, mm, history_arg)
        assert expected in r["text"], (expected, r)
        if level:
            assert r["level"] == level

    check({"active": False}, "снят с продажи", "warn")
    check({"stock_qty": 0}, "нет в наличии", "danger")
    check({"price": Decimal("500"), "cost_price": Decimal("400"), "logistics_cost": Decimal("50"),
           "sold_qty": 10, "ad_spend": Decimal("2000"), "stock_qty": 5},
          "Поднимите цену хотя бы до 722 ₽", "danger")
    check({"sold_qty": 100, "stock_qty": 20}, "пора заказывать поставку", "warn")
    check({"ad_spend": Decimal("40000"), "stock_qty": 500}, "ДРР 40,0%", "warn")
    check({"sold_qty": 0, "stock_qty": 10, "ad_spend": Decimal("0"),
           "date_added": "2026-12-20"}, "Продаж пока нет", "warn")
    check({"commission_pct": Decimal("85"), "sold_qty": 10, "stock_qty": 30},
          "Маржа 0,0%", "warn")
    check({"sold_qty": 10, "stock_qty": 200}, "закупки лучше приостановить", "warn")
    check({}, "Товар прибыльный", "ok")


def test_photo_placeholder_upload_replace_delete(client, data_dir):
    resp = client.get("/products/1/photo")
    assert resp.status_code == 200
    assert resp.mimetype == "image/svg+xml"
    assert b"<svg" in resp.data
    assert client.get("/photo-placeholder.svg").status_code == 200

    png = b"\x89PNG\r\n\x1a\n" + b"0" * 32
    resp = client.post(
        "/products/1/edit",
        data={**valid_form(name="Товар с фото"), "photo": (io.BytesIO(png), "cover.png")},
        content_type="multipart/form-data",
    )
    assert resp.status_code == 302
    product = storage.read_products(data_dir)[0]
    assert product["name"] == "Товар с фото"
    assert product["photo"].endswith(".png")
    old_file = data_dir / "uploads" / product["photo"]
    assert old_file.read_bytes() == png
    resp = client.get("/products/1/photo")
    assert resp.status_code == 200
    assert resp.mimetype == "image/png"
    assert resp.data == png
    resp.close()
    index_html = client.get("/").get_data(as_text=True)
    assert f"/products/1/photo?v={product['photo']}" in index_html
    assert 'data-label="Прибыль"' in index_html

    jpg = b"\xff\xd8\xff\xe0" + b"1" * 16
    resp = client.post(
        "/products/1/edit",
        data={**valid_form(name="Товар с фото"), "photo": (io.BytesIO(jpg), "new.JPG")},
        content_type="multipart/form-data",
    )
    assert resp.status_code == 302
    product = storage.read_products(data_dir)[0]
    assert product["photo"].endswith(".jpg")
    assert not old_file.exists()
    new_file = data_dir / "uploads" / product["photo"]
    assert new_file.exists()

    resp = client.post("/products/1/delete")
    assert resp.status_code == 302
    assert not new_file.exists()


def test_remove_photo_returns_placeholder(client, data_dir):
    png = b"\x89PNG\r\n\x1a\n" + b"1" * 24
    resp = client.post(
        "/products/1/edit",
        data={**valid_form(name="Товар с фото"), "photo": (io.BytesIO(png), "cover.png")},
        content_type="multipart/form-data",
    )
    assert resp.status_code == 302
    product = storage.read_products(data_dir)[0]
    photo_file = data_dir / "uploads" / product["photo"]
    assert photo_file.exists()

    resp = client.post("/products/1/edit", data={**valid_form(name="Товар с фото"), "remove_photo": "1"})
    assert resp.status_code == 302
    product = storage.read_products(data_dir)[0]
    assert product["photo"] == ""
    assert not photo_file.exists()
    resp = client.get("/products/1/photo")
    assert resp.mimetype == "image/svg+xml"
    resp.close()


def test_new_product_with_photo(client, data_dir):
    png = b"\x89PNG\r\n\x1a\n" + b"1" * 24
    resp = client.post(
        "/products/new",
        data={**valid_form(name="Новинка с фото"), "photo": (io.BytesIO(png), "new.png")},
        content_type="multipart/form-data",
    )
    assert resp.status_code == 302
    created = storage.read_products(data_dir)[-1]
    assert created["id"] == 11
    assert created["name"] == "Новинка с фото"
    assert created["photo"].endswith(".png")
    assert (data_dir / "uploads" / created["photo"]).read_bytes() == png
    resp = client.get("/products/11/photo")
    assert resp.mimetype == "image/png"
    resp.close()


def test_invalid_photo_rejected(client, data_dir):
    resp = client.post(
        "/products/new",
        data={**valid_form(), "photo": (io.BytesIO(b"MZ"), "virus.exe")},
        content_type="multipart/form-data",
    )
    assert resp.status_code == 400
    assert "JPG, PNG, WEBP или GIF" in resp.get_data(as_text=True)
    assert len(storage.read_products(data_dir)) == 10
    uploads = data_dir / "uploads"
    assert not uploads.exists() or not any(uploads.iterdir())


def test_favicon_and_too_large(client):
    resp = client.get("/favicon.svg")
    assert resp.status_code == 200
    assert resp.mimetype == "image/svg+xml"
    resp = client.get("/favicon.ico")
    assert resp.status_code == 302
    assert resp.headers["Location"].endswith("/favicon.svg")

    big = b"x" * (9 * 1024 * 1024)
    resp = client.post(
        "/products/new",
        data={**valid_form(), "photo": (io.BytesIO(big), "huge.png")},
        content_type="multipart/form-data",
    )
    assert resp.status_code == 413
    assert "Файл слишком большой" in resp.get_data(as_text=True)


def test_corrupt_csv_shows_error(tmp_path):
    (tmp_path / storage.PRODUCTS_FILE).write_text(
        "id;date_added;name;marketplace;price;commission_pct;price_after_commission;cost_price;logistics_cost;sold_qty;stock_qty;ad_spend\n"
        "1;не дата;Товар;Ozon;100;10;90;50;10;1;1;0\n",
        encoding="utf-8-sig",
    )
    app = create_app(tmp_path)
    app.config.update(TESTING=False)
    resp = app.test_client().get("/")
    assert resp.status_code == 500
    assert "Не удалось прочитать CSV" in resp.get_data(as_text=True)


# --- Поля формы: все правила валидации ---

def test_name_and_marketplace_validation():
    _, errors = storage.parse_product_form(valid_form(name="   ", marketplace="  "))
    assert any("название" in e for e in errors)
    assert any("маркетплейс" in e for e in errors)
    assert any("200 символов" in e for e in storage.parse_product_form(valid_form(name="x" * 201))[1])

    data, errors = storage.parse_product_form(valid_form(name="  Товар  ", marketplace="  Ozon  "))
    assert errors == []
    assert data["name"] == "Товар"
    assert data["marketplace"] == "Ozon"


def test_date_parsing_and_validation():
    data, errors = storage.parse_product_form(valid_form(date_added="15.01.2026"))
    assert errors == [] and data["date_added"] == "2026-01-15"

    data, errors = storage.parse_product_form(valid_form(date_added=date.today().isoformat()))
    assert errors == [] and data["date_added"] == date.today().isoformat()

    for bad in ("", "2026-02-30", "01/15/2026", "вчера"):
        _, errors = storage.parse_product_form(valid_form(date_added=bad))
        assert errors, bad


@pytest.mark.parametrize("field,label", [
    ("price", "Цена"),
    ("commission_pct", "Комиссия, %"),
    ("cost_price", "Себестоимость"),
    ("logistics_cost", "Логистика"),
    ("ad_spend", "Реклама"),
])
def test_money_fields_validation(field, label):
    cases = [("", "обязательно"), ("abc", "числом"), ("12abc", "числом"), ("-1", "отрицательным"),
             ("NaN", "числом"), ("Infinity", "числом"), ("1e13", "числом")]
    for raw, fragment in cases:
        _, errors = storage.parse_product_form(valid_form(**{field: raw}))
        assert any(label in e and fragment in e for e in errors), (field, raw, errors)


def test_money_boundaries_and_fraction_formats():
    _, errors = storage.parse_product_form(valid_form(price="0"))
    assert any("Цена" in e and "больше нуля" in e for e in errors)

    _, errors = storage.parse_product_form(valid_form(commission_pct="100.01"))
    assert any("больше 100%" in e for e in errors)

    data, errors = storage.parse_product_form(valid_form(
        price="1 290,50", commission_pct="100", cost_price="0", logistics_cost="0,00", ad_spend="0",
    ))
    assert errors == []
    assert data["price"] == Decimal("1290.50")
    assert data["price_after_commission"] == Decimal("0.00")
    assert data["commission_pct"] == Decimal("100.00")
    assert data["cost_price"] == Decimal("0.00")
    assert data["logistics_cost"] == Decimal("0.00")
    assert data["ad_spend"] == Decimal("0.00")

    for raw in ("1290.5", "1290,5", "1 290.5", "1290,50"):
        data, errors = storage.parse_product_form(valid_form(price=raw))
        assert errors == [] and data["price"] == Decimal("1290.50"), raw

    data, errors = storage.parse_product_form(valid_form(price="0,004"))
    assert errors == [] and data["price"] == Decimal("0.00")

    data, errors = storage.parse_product_form(valid_form(price="999999999999.99"))
    assert errors == [] and data["price"] == Decimal("999999999999.99")


@pytest.mark.parametrize("field,label", [("sold_qty", "Продано, шт."), ("stock_qty", "Остаток, шт.")])
def test_quantity_fields_validation(field, label):
    cases = [("", "обязательно"), ("-1", "отрицательным"), ("1.5", "целым"),
             ("1,5", "целым"), ("1 000", "целым"), ("abc", "целым"), ("999999999999", "слишком большое")]
    for raw, fragment in cases:
        _, errors = storage.parse_product_form(valid_form(**{field: raw}))
        assert any(label in e and fragment in e for e in errors), (field, raw, errors)

    for raw, expected in (("0", 0), ("007", 7), (str(storage.MAX_QTY), storage.MAX_QTY)):
        data, errors = storage.parse_product_form(valid_form(**{field: raw}))
        assert errors == [] and data[field] == expected


# --- CSV-хранилище: форматы, миграция, повреждённые данные ---

def test_storage_missing_and_legacy_files(tmp_path):
    assert storage.read_products(tmp_path) == []
    assert storage.read_history(tmp_path) == []

    (tmp_path / storage.PRODUCTS_FILE).write_text(
        "id;date_added;name;marketplace;price;commission_pct;price_after_commission;"
        "cost_price;logistics_cost;sold_qty;stock_qty;ad_spend\n"
        "1;2026-01-15;Старый товар;Ozon;100,00;10;90,00;50,00;10,00;2;3;0,00\n",
        encoding="utf-8-sig",
    )
    products = storage.read_products(tmp_path)
    assert len(products) == 1 and products[0]["photo"] == ""
    assert products[0]["active"] is True

    products[0]["photo"] = "x.png"
    storage.write_products(tmp_path, products)
    raw = (tmp_path / storage.PRODUCTS_FILE).read_text(encoding="utf-8-sig")
    assert raw.splitlines()[0].endswith(";photo;active")
    assert raw.splitlines()[1].endswith(";x.png;1")


def test_active_column_roundtrip_and_migration(tmp_path):
    (tmp_path / storage.PRODUCTS_FILE).write_text(
        "id;date_added;name;marketplace;price;commission_pct;price_after_commission;"
        "cost_price;logistics_cost;sold_qty;stock_qty;ad_spend;photo;active\n"
        "1;2026-01-15;Активный;Ozon;100,00;10;90,00;50,00;10,00;1;1;0,00;;1\n"
        "2;2026-01-15;Снятый;Ozon;100,00;10;90,00;50,00;10,00;1;1;0,00;;0\n",
        encoding="utf-8-sig",
    )
    products = storage.read_products(tmp_path)
    assert [p["active"] for p in products] == [True, False]
    storage.write_products(tmp_path, products)
    lines = (tmp_path / storage.PRODUCTS_FILE).read_text(encoding="utf-8-sig").splitlines()
    assert lines[0].endswith(";active")
    assert lines[1].endswith(";1") and lines[2].endswith(";0")


def test_history_csv_format_and_roundtrip(data_dir):
    history = [
        {"product_id": 1, "month": "2026-01", "sold_qty": 3, "revenue": Decimal("1234.5")},
        {"product_id": 2, "month": "2026-01", "sold_qty": 1, "revenue": Decimal("0")},
    ]
    storage.write_history(data_dir, history)
    raw = (data_dir / storage.HISTORY_FILE).read_bytes()
    assert raw.startswith(b"\xef\xbb\xbf")
    lines = raw.decode("utf-8-sig").splitlines()
    assert lines[0] == "product_id;month;sold_qty;revenue"
    assert lines[1] == "1;2026-01;3;1234,50"
    assert lines[2] == "2;2026-01;1;0,00"
    assert storage.read_history(data_dir) == history


def test_corrupt_history_and_non_finite_csv(tmp_path):
    (tmp_path / storage.HISTORY_FILE).write_text(
        "product_id;month;sold_qty;revenue\n1;2026-01;abc;100,00\n", encoding="utf-8-sig")
    with pytest.raises(storage.StorageError) as exc:
        storage.read_history(tmp_path)
    assert "revenue_history.csv" in str(exc.value) and "строка 2" in str(exc.value)

    (tmp_path / storage.PRODUCTS_FILE).write_text(
        "id;date_added;name;marketplace;price;commission_pct;price_after_commission;"
        "cost_price;logistics_cost;sold_qty;stock_qty;ad_spend;photo\n"
        "1;2026-01-15;X;Ozon;NaN;10;90;50;10;1;1;0;\n",
        encoding="utf-8-sig",
    )
    with pytest.raises(storage.StorageError):
        storage.read_products(tmp_path)


def test_storage_update_delete_missing_and_form_roundtrip(data_dir):
    data, errors = storage.parse_product_form(valid_form(price="1290.5", commission_pct="12.5"))
    assert errors == []
    added = storage.add_product(data_dir, data)
    assert added["id"] == 11 and added["photo"] == ""

    product = storage.read_products(data_dir)[-1]
    form = storage.product_to_form(product)
    assert form["price"] == "1290,50"
    assert form["commission_pct"] == "12,50"
    assert form["sold_qty"] == "10" and form["stock_qty"] == "5"

    assert storage.update_product(data_dir, 999, data) is False
    assert storage.delete_product(data_dir, 999) is False
    assert len(storage.read_products(data_dir)) == 11
    assert len(storage.read_history(data_dir)) == 75

    assert storage.update_product(data_dir, 11, {**data, "commission_pct": Decimal("20.00"), "photo": "custom.png"})
    product = storage.read_products(data_dir)[-1]
    assert product["commission_pct"] == Decimal("20.00")
    assert product["photo"] == "custom.png"
    assert storage.product_to_form(product)["commission_pct"] == "20"
    raw = (data_dir / storage.PRODUCTS_FILE).read_text(encoding="utf-8-sig")
    assert "1290,50" in raw and "custom.png" in raw


# --- Экономика, риски и подсказки: пограничные случаи ---

def test_demand_comes_from_history_not_sold_qty():
    product = make_product(sold_qty=100, stock_qty=200, date_added="2026-12-30")
    today = date(2026, 12, 30)
    m = metrics.calculate(product, today, [])
    assert m["daily_sales"] is None and m["stock_days"] is None
    hints = metrics.field_hints(product, m)
    assert "истории по месяцам нет" in hints["sold_qty"]
    assert "Истории продаж по месяцам пока нет" in hints["stock_qty"]
    assert "меньше чем на день" not in hints["stock_qty"]

    history = [
        {"product_id": 1, "month": "2026-11", "sold_qty": 30, "revenue": Decimal("30000")},
        {"product_id": 1, "month": "2026-12", "sold_qty": 30, "revenue": Decimal("30000")},
    ]
    m = metrics.calculate(product, today, history)
    assert m["daily_sales"] == Decimal("1")
    assert m["stock_days"] == Decimal("200")
    assert "1,00 шт./день" in metrics.field_hints(product, m)["sold_qty"]
    assert metrics.calculate(product, today)["daily_sales"] == Decimal("100")


def test_calculate_zero_sales_and_full_commission():
    product = make_product(sold_qty=0, stock_qty=10, ad_spend=Decimal("0"), date_added="2027-01-01")
    m = metrics.calculate(product, date(2026, 12, 30))
    assert m["revenue"] == 0 and m["profit"] == 0
    assert m["margin"] is None and m["ad_share"] is None and m["stock_days"] is None
    assert m["days"] == 1
    assert m["unit_profit"] == Decimal("750")

    mf = metrics.calculate(make_product(commission_pct=Decimal("100")), date(2026, 12, 30))
    assert mf["payout"] == 0 and mf["commission"] == Decimal("100000")
    assert mf["profit"] < 0


def test_advice_all_branches():
    today = date(2026, 12, 30)

    p = make_product(commission_pct=Decimal("30"))
    texts = " ".join(a["text"] for a in metrics.advice(p, metrics.calculate(p, today)))
    assert "высокая" in texts and "300 ₽" in texts

    p = make_product(cost_price=Decimal("520"), logistics_cost=Decimal("280"))
    texts = " ".join(a["text"] for a in metrics.advice(p, metrics.calculate(p, today)))
    assert "Маржа всего 10,0%" in texts

    p = make_product(ad_spend=Decimal("35000"))  # ДРР 35% < маржи 40%
    items = metrics.advice(p, metrics.calculate(p, today))
    assert any(a["level"] == "warn" and "больше трети" in a["text"] for a in items)

    p = make_product(stock_qty=0)
    assert any("Товар закончился" in a["text"] for a in metrics.advice(p, metrics.calculate(p, today)))

    p = make_product(sold_qty=10, stock_qty=200, date_added="2026-12-20")
    m = metrics.calculate(p, today)
    assert m["stock_days"] > 180
    assert any("деньги заморожены" in a["text"] for a in metrics.advice(p, m))

    p = make_product(sold_qty=0, stock_qty=10, ad_spend=Decimal("1000"), date_added="2026-12-10")
    assert any("Продаж пока нет" in a["text"] for a in metrics.advice(p, metrics.calculate(p, today)))

    p = make_product(sold_qty=0, stock_qty=10, price=Decimal("100"), cost_price=Decimal("200"), ad_spend=Decimal("0"))
    texts = " ".join(a["text"] for a in metrics.advice(p, metrics.calculate(p, today)))
    assert "не покрывает себестоимость" in texts

    p = make_product()
    m = metrics.calculate(p, today)
    history = [
        {"product_id": 1, "month": "2026-11", "sold_qty": 10, "revenue": Decimal("10000")},
        {"product_id": 1, "month": "2026-12", "sold_qty": 9, "revenue": Decimal("8500")},
    ]
    assert not any("Выручка падает" in a["text"] for a in metrics.advice(p, m, history))
    assert not any("Выручка падает" in a["text"] for a in metrics.advice(p, m, history[-1:]))
    zero_prev = [
        {"product_id": 1, "month": "2026-11", "sold_qty": 0, "revenue": Decimal("0")},
        {"product_id": 1, "month": "2026-12", "sold_qty": 1, "revenue": Decimal("1000")},
    ]
    assert not any("Выручка падает" in a["text"] for a in metrics.advice(p, m, zero_prev))


def test_field_hints_edge_cases():
    today = date(2026, 12, 30)

    p = make_product(commission_pct=Decimal("100"))
    h = metrics.field_hints(p, metrics.calculate(p, today))
    assert "Комиссия 100%" in h["price"] and "убыточна" in h["price"]
    assert all(isinstance(v, str) and v for v in h)

    p = make_product(price=Decimal("0"), sold_qty=0, stock_qty=0, cost_price=Decimal("100"), ad_spend=Decimal("0"))
    h = metrics.field_hints(p, metrics.calculate(p, today))
    assert "Укажите цену" in h["cost_price"] and "Укажите цену" in h["logistics_cost"]
    assert "Остаток нулевой" in h["stock_qty"]
    assert "Даже без рекламы" in h["ad_spend"]

    p = make_product(price=Decimal("200"), cost_price=Decimal("100"), logistics_cost=Decimal("10"),
                     commission_pct=Decimal("0"), sold_qty=0, stock_qty=5, ad_spend=Decimal("0"))
    assert "С каждой проданной штуки" in metrics.field_hints(p, metrics.calculate(p, today))["ad_spend"]

    p = make_product(price=Decimal("100"), cost_price=Decimal("200"), sold_qty=0, stock_qty=5, ad_spend=Decimal("500"))
    assert "Даже без рекламы" in metrics.field_hints(p, metrics.calculate(p, today))["ad_spend"]

    p = make_product(sold_qty=10, stock_qty=0, date_added="2026-12-30")
    assert "Остаток нулевой" in metrics.field_hints(p, metrics.calculate(p, today))["stock_qty"]

    p = make_product(sold_qty=1000, stock_qty=1, date_added="2026-12-30")
    assert "меньше чем на день" in metrics.field_hints(p, metrics.calculate(p, today))["stock_qty"]

    p = make_product(price=Decimal("100"), cost_price=Decimal("50"), logistics_cost=Decimal("10"),
                     commission_pct=Decimal("0"), sold_qty=10, ad_spend=Decimal("0"))
    h = metrics.field_hints(p, metrics.calculate(p, today))
    assert "Максимум рекламы" in h["ad_spend"] and "400 ₽" in h["ad_spend"]

    p = make_product(price=Decimal("100"), commission_pct=Decimal("0"), cost_price=Decimal("120"),
                     logistics_cost=Decimal("10"), sold_qty=10, ad_spend=Decimal("0"))
    assert "Даже без рекламы товар убыточен" in metrics.field_hints(p, metrics.calculate(p, today))["ad_spend"]


# --- Маршруты, данные на страницах, загрузка фото ---

def test_new_form_defaults_and_field_attributes(client):
    page = client.get("/products/new").get_data(as_text=True)
    assert f'value="{date.today().isoformat()}"' in page
    assert 'value="15"' in page
    assert 'inputmode="decimal"' in page and 'inputmode="numeric"' in page
    for field in ("price", "cost_price", "logistics_cost", "ad_spend"):
        assert f'name="{field}" value="" inputmode="decimal"' in page
    assert 'name="commission_pct" value="15" inputmode="decimal"' in page
    for field in ("sold_qty", "stock_qty"):
        assert f'name="{field}" value="0" inputmode="numeric"' in page
    assert "Товара нет в наличии" not in page
    assert 'id="initial-hints"' in page and "form.js" in page
    for name in ("name", "marketplace", "date_added", "price", "commission_pct", "cost_price",
                 "logistics_cost", "sold_qty", "stock_qty", "ad_spend", "photo"):
        assert f'name="{name}"' in page
    assert "encctype" not in page
    assert 'enctype="multipart/form-data"' in page


def test_responsive_markup_and_numeric_filter_hooks(client):
    page = client.get("/").get_data(as_text=True)
    assert 'name="viewport" content="width=device-width, initial-scale=1"' in page
    for label in ("Цена", "Продано / остаток", "Реклама", "Выручка", "Прибыль"):
        assert f'data-label="{label}"' in page

    js = client.get("/static/form.js").get_data(as_text=True)
    assert "function cleanNumeric" in js and "function cleanInteger" in js
    assert "function cleanDecimal" in js

    css = client.get("/static/style.css").get_data(as_text=True)
    assert "@media (max-width: 768px)" in css and "@media (max-width: 1119px)" in css
    assert ".field > input" in css and ".field input {" not in css


def test_active_toggle_inactive_dashboard_and_locked_edit(client, data_dir):
    page = client.get("/products/new").get_data(as_text=True)
    assert 'class="switch-field field-wide"' in page
    assert 'name="active" value="1" checked' in page

    resp = client.post("/products/new", data=valid_form(name="Снятый товар", active=""))
    assert resp.status_code == 302
    created = storage.read_products(data_dir)[-1]
    assert created["id"] == 11 and created["active"] is False

    page = client.get("/?page=2").get_data(as_text=True)
    assert "row-inactive" in page and "Не в продаже" in page and "Вернуть в продажу" in page
    assert 'href="/products/11/edit"' not in page
    assert '<span class="product-name product-name-locked" aria-disabled="true">Снятый товар</span>' in page

    page = client.get("/products/11/edit").get_data(as_text=True)
    assert 'class="form-layout form-locked"' in page
    assert 'class="card card-inactive"' in page
    assert 'class="inactive-bar"' in page
    assert "Карточка неактивна" in page and "Вернуть в продажу" in page
    assert '<fieldset class="product-fields" disabled>' in page
    assert 'id="product-form"' in page and 'name="name" value="Снятый товар"' in page
    assert 'type="submit" disabled>Сохранить изменения' in page
    assert 'action="/products/11/delete"' not in page
    assert 'action="/products/11/history"' not in page
    assert 'action="/products/11/telegram"' in page and "Отправить сводку в Telegram" in page
    assert "история показана только для просмотра" in page
    assert 'data-live-badge>неактивно' in page

    css = client.get("/static/style.css").get_data(as_text=True)
    assert ".card-inactive" in css and "background: #636363" in css
    assert ".card-inactive .field > input" in css
    assert "cursor: not-allowed" in css
    assert ".ledger tr.row-inactive" in css and "background: #e0e4e0" in css

    resp = client.post("/products/11/edit", data=valid_form(name="Взлом"))
    assert resp.status_code == 302
    after = storage.read_products(data_dir)[-1]
    assert after["name"] == "Снятый товар" and after["active"] is False

    resp = client.post("/products/11/history", data={"month": "2026-12", "sold_qty": "5", "revenue": "100"})
    assert resp.status_code == 302
    assert not [h for h in storage.read_history(data_dir) if h["product_id"] == 11]

    resp = client.post("/products/11/delete")
    assert resp.status_code == 302
    assert storage.read_products(data_dir)[-1]["id"] == 11

    resp = client.post("/products/11/activate", follow_redirects=True)
    assert "Товар снова в продаже" in resp.get_data(as_text=True)
    assert storage.read_products(data_dir)[-1]["active"] is True
    page = client.get("/products/11/edit").get_data(as_text=True)
    assert 'id="product-form"' in page
    assert 'class="form-layout form-locked"' not in page
    assert '<fieldset class="product-fields" disabled>' not in page

    data = valid_form(name="Термокружка 450 мл")
    data.pop("active")
    resp = client.post("/products/1/edit", data=data, follow_redirects=True)
    assert "Товар снят с продажи" in resp.get_data(as_text=True)
    assert storage.read_products(data_dir)[0]["active"] is False
    page = resp.get_data(as_text=True)
    assert 'class="form-layout form-locked"' in page and 'id="product-form"' in page
    assert "row-inactive" not in page


def test_active_switch_saves_immediately_and_stays_in_card(client, data_dir):
    page = client.get("/products/1/edit").get_data(as_text=True)
    assert 'data-active-url="/products/1/active"' in page
    assert 'class="month-edit"' in page and 'data-month="' in page and 'data-qty="' in page

    resp = client.post("/products/1/active", data={"active": "0"})
    assert resp.status_code == 200
    assert resp.get_json() == {"id": 1, "active": False}
    assert storage.read_products(data_dir)[0]["active"] is False

    page = client.get("/products/1/edit").get_data(as_text=True)
    assert 'class="card card-inactive"' in page and "inactive-bar" in page
    assert 'data-bind="profit"' in page and 'data-bind="revenue"' in page
    assert "month-edit" not in page
    assert 'name="month"' not in page

    resp = client.post("/products/1/activate", data={"next": "edit"})
    assert resp.status_code == 302 and resp.headers["Location"].endswith("/products/1/edit")
    assert storage.read_products(data_dir)[0]["active"] is True

    resp = client.post("/products/1/active", data={"active": "0"})
    assert resp.get_json()["active"] is False
    resp = client.post("/products/1/activate")
    assert resp.status_code == 302 and resp.headers["Location"].endswith("/")
    assert storage.read_products(data_dir)[0]["active"] is True

    js = client.get("/static/form.js").get_data(as_text=True)
    assert "data-active-url" not in js and "dataset.activeUrl" in js and "location.reload" in js
    assert "month-edit" in js and "dataset.month" in js and "dataset.qty" in js
    assert "active-error" in js and "body.error" in js


def test_active_switch_reports_locked_csv(client, data_dir, monkeypatch):
    page = client.get("/products/1/edit").get_data(as_text=True)
    assert 'id="active-error"' in page

    def locked(src, dst):
        raise PermissionError(5, "Отказано в доступе", str(dst))

    monkeypatch.setattr(storage.os, "replace", locked)
    resp = client.post("/products/1/active", data={"active": "0"},
                       headers={"X-Requested-With": "fetch"})
    assert resp.status_code == 409
    error = resp.get_json()["error"]
    assert "products.csv" in error and "Excel" in error
    assert storage.read_products(data_dir)[0]["active"] is True

    resp = client.post("/products/1/active", data={"active": "0"})
    assert resp.status_code == 500
    body = resp.get_data(as_text=True)
    assert "Не удалось сохранить CSV" in body and "products.csv" in body
    assert "Excel" in body
    assert not list(data_dir.glob("*.tmp"))


def test_risk_guide_summary_is_clickable_details_on_all_cards(client, data_dir):
    for page in (
        client.get("/products/1/edit").get_data(as_text=True),
        client.get("/products/new").get_data(as_text=True),
    ):
        assert '<details class="risk-guide">' in page
        assert "<h2>Риски и что улучшить</h2>" in page
        for text in (
            "Риск поставки", "Убыток", "Падение выручки", "Всё в норме",
            "Как выбирается главная рекомендация",
            "спрос в день × (срок поставки + 30 дней)",
        ):
            assert text in page

    storage.update_product(data_dir, 1, {"active": False})
    locked = client.get("/products/1/edit").get_data(as_text=True)
    assert '<details class="risk-guide">' in locked
    assert "Как выбирается главная рекомендация" in locked


def test_profit_stats_have_dark_hover_hints(client):
    page = client.get("/products/1/edit").get_data(as_text=True)
    assert page.count('class="stat-row') == 14
    assert page.count('class="stat-tip" role="tooltip"') == 14
    for text in (
        "Цена × продано", "Выручка × комиссия", "Себестоимость одной штуки",
        "Доставка, упаковка", "вычитается из прибыли", "Выручка после комиссии − себестоимость",
        "Прибыль / выручка", "реклама / выручка", "Цена после комиссии − себестоимость − логистика",
        "Цена × (1 − комиссия / 100)", "истории месяцев", "Остаток / спрос в день",
        "Безубыточная цена", "Средняя выручка по всем месяцам",
    ):
        assert text in page
    css = client.get("/static/style.css").get_data(as_text=True)
    assert ".stat-row:hover > dt > .stat-tip" in css
    assert ".stat-tip" in css and "background: #17251f" in css


def test_index_pagination_ten_per_page(client, data_dir):
    page = client.get("/").get_data(as_text=True)
    assert page.count('<tr class="product-row') == 10
    assert 'class="pager"' not in page

    for i in range(11, 16):
        data, errors = storage.parse_product_form(valid_form(name=f"Товар {i}"))
        assert errors == []
        storage.add_product(data_dir, data)

    page1 = client.get("/").get_data(as_text=True)
    assert page1.count('<tr class="product-row') == 10
    assert 'class="pager"' in page1 and "Показаны 10 из 15" in page1
    assert 'href="/?page=2"' in page1 and "Товар 15" not in page1

    page2 = client.get("/?page=2").get_data(as_text=True)
    assert page2.count('<tr class="product-row') == 5
    assert "Товар 15" in page2 and "Термокружка 450 мл" not in page2
    assert "Показаны 5 из 15" in page2
    assert "Товар 15" in client.get("/?page=99").get_data(as_text=True)
    assert "Термокружка 450 мл" in client.get("/?page=abc").get_data(as_text=True)


def test_new_product_preview_and_saved_zero_stock(client, data_dir):
    page = client.get("/products/new").get_data(as_text=True)
    assert 'name="sold_qty" value="0" inputmode="numeric"' in page
    assert 'name="stock_qty" value="0" inputmode="numeric"' in page
    assert "Товара нет в наличии" not in page

    payload = client.post("/api/calculate", json=valid_form(sold_qty="0", stock_qty="0")).get_json()
    assert "Товара нет в наличии" not in payload["recommendation"]["text"]

    resp = client.post("/products/new", data=valid_form(name="Без остатка", sold_qty="0", stock_qty="0"))
    assert resp.status_code == 302
    edit = client.get("/products/11/edit").get_data(as_text=True)
    assert "Товара нет в наличии" in edit


def test_missing_or_invalid_price_does_not_show_fake_loss_or_crash():
    for form in (
        {},
        {"price": "abc", "sold_qty": "10"},
        {"price": "0", "sold_qty": "10", "cost_price": "0", "logistics_cost": "0", "stock_qty": "5"},
    ):
        p = storage.preview_product(form)
        m = metrics.calculate(p, date(2026, 12, 30), [])
        adv = metrics.advice(p, m, [])
        rec = metrics.recommendation(p, m, [], creating=True)
        hints = metrics.field_hints(p, m)
        assert rec["level"] == "warn" and "Укажите цену" in rec["text"]
        assert "нет в наличии" not in rec["text"]
        assert "Убыток" not in " ".join(a["text"] for a in adv)
        assert "Укажите цену" in adv[0]["text"]
        assert all(hints.values())


def test_index_sorting_controls_and_data(client):
    page = client.get("/").get_data(as_text=True)
    assert 'src="/static/sort.js"' in page
    assert 'id="sort-mobile"' in page and 'id="sort-dir"' in page
    for col, label in enumerate(("Товар", "Цена", "Продано / остаток", "Реклама", "Выручка", "Прибыль")):
        assert f'aria-sort="none"><button type="button" class="sort-btn" data-sort-col="{col}">{label}</button>' in page
        assert f'<option value="{col}">{label}</option>' in page
    assert page.count('class="sort-btn"') == 6
    assert page.count('data-sort="') == 60
    assert 'data-sort="Термокружка 450 мл"' in page
    assert 'data-sort="1290.00"' in page

    js = client.get("/static/sort.js").get_data(as_text=True)
    assert "localeCompare" in js and "appendChild" in js


def test_new_product_validation_keeps_values_and_adds_nothing(client, data_dir):
    resp = client.post("/products/new", data=valid_form(
        name="", price="abc", commission_pct="150", sold_qty="1.5", marketplace=""))
    assert resp.status_code == 400
    page = resp.get_data(as_text=True)
    assert "Не удалось сохранить" in page
    assert 'value="abc"' in page
    assert "Укажите название товара" in page
    assert "Комиссия не может быть больше 100%" in page
    assert len(storage.read_products(data_dir)) == 10


def test_edit_validation_error_keeps_old_data_on_disk(client, data_dir):
    resp = client.post("/products/1/edit", data=valid_form(name="Сломанный", price="-5"))
    assert resp.status_code == 400
    page = resp.get_data(as_text=True)
    assert "Не удалось сохранить" in page and 'value="Сломанный"' in page
    product = storage.read_products(data_dir)[0]
    assert product["name"] == "Термокружка 450 мл"
    assert product["price"] == Decimal("1290.00")


def test_flash_messages_after_crud(client):
    resp = client.post("/products/new", data=valid_form(name="Товар для флеша"), follow_redirects=True)
    assert resp.status_code == 200
    assert "Товар добавлен в CSV." in resp.get_data(as_text=True)

    resp = client.post("/products/11/edit", data=valid_form(name="Товар для флеша 2"), follow_redirects=True)
    assert "Изменения сохранены." in resp.get_data(as_text=True)

    resp = client.post("/products/11/delete", follow_redirects=True)
    assert resp.status_code == 200
    assert "Товар и его история выручки удалены." in resp.get_data(as_text=True)


def test_index_monthly_totals_and_empty_state(client, data_dir, tmp_path):
    history = storage.read_history(data_dir)
    page = client.get("/").get_data(as_text=True)
    for month in sorted({h["month"] for h in history}):
        units = sum(h["sold_qty"] for h in history if h["month"] == month)
        assert f"{month} · {units} шт." in page

    empty_dir = tmp_path / "empty"
    empty_dir.mkdir()
    app = create_app(empty_dir)
    app.config.update(TESTING=True)
    empty_client = app.test_client()
    empty_page = empty_client.get("/").get_data(as_text=True)
    assert "Пока нет товаров" in empty_page
    assert "не найдены" in empty_page
    assert "Выручка по месяцам" not in empty_page
    assert empty_client.post("/api/calculate", json={}).status_code == 200


def test_html_escaping_in_product_name(client, data_dir):
    name = '<script>alert(1)</script> " & Ко'
    resp = client.post("/products/new", data=valid_form(name=name))
    assert resp.status_code == 302
    page = client.get("/?page=2").get_data(as_text=True)
    assert "<script>alert(1)</script>" not in page
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in page
    photo = client.get("/products/11/photo")
    assert photo.mimetype == "image/svg+xml"
    assert b"<script>" not in photo.data and b"&lt;" in photo.data
    photo.close()


def test_api_calculate_uses_product_history(client, data_dir):
    history = [h for h in storage.read_history(data_dir) if h["product_id"] != 1]
    history += [
        {"product_id": 1, "month": "2026-11", "sold_qty": 10, "revenue": Decimal("10000")},
        {"product_id": 1, "month": "2026-12", "sold_qty": 5, "revenue": Decimal("4000")},
    ]
    storage.write_history(data_dir, history)
    payload = client.post("/api/calculate?pid=1", json=valid_form()).get_json()
    assert any("Выручка падает" in a["text"] for a in payload["advice"])
    payload_other = client.post("/api/calculate?pid=999", json=valid_form()).get_json()
    assert not any("Выручка падает" in a["text"] for a in payload_other["advice"])
    assert "photo" not in payload["metrics"] and "photo" not in payload["hints"]


@pytest.mark.parametrize("filename", ["cover.jpg", "cover.JPEG", "cover.png", "cover.webp", "cover.GIF"])
def test_allowed_photo_extensions(client, data_dir, filename):
    resp = client.post(
        "/products/new",
        data={**valid_form(), "photo": (io.BytesIO(b"1234"), filename)},
        content_type="multipart/form-data",
    )
    assert resp.status_code == 302
    created = storage.read_products(data_dir)[-1]
    assert created["photo"].endswith(Path(filename).suffix.lower())
    assert (data_dir / "uploads" / created["photo"]).read_bytes() == b"1234"
    expected = {
        "jpg": "image/jpeg", "jpeg": "image/jpeg", "png": "image/png",
        "webp": "image/webp", "gif": "image/gif",
    }[Path(filename).suffix.lower().lstrip(".")]
    photo = client.get(f"/products/{created['id']}/photo")
    assert photo.mimetype == expected
    assert photo.data == b"1234"
    photo.close()


def test_photo_fallbacks_and_unsafe_paths(client, data_dir):
    assert client.get("/products/999/photo").status_code == 404

    products = storage.read_products(data_dir)
    products[0]["photo"] = "../secret.png"
    storage.write_products(data_dir, products)
    resp = client.get("/products/1/photo")
    assert resp.mimetype == "image/svg+xml"
    resp.close()

    products[0]["photo"] = "missing.png"
    storage.write_products(data_dir, products)
    resp = client.get("/products/1/photo")
    assert resp.mimetype == "image/svg+xml"
    resp.close()

    resp = client.post(
        "/products/new",
        data={**valid_form(), "photo": (io.BytesIO(b"pngdata"), "../../evil.png")},
        content_type="multipart/form-data",
    )
    assert resp.status_code == 302
    created = storage.read_products(data_dir)[-1]
    assert created["photo"].startswith(f"product-{created['id']}-")
    assert "/" not in created["photo"] and "\\" not in created["photo"]
    assert (data_dir / "uploads" / created["photo"]).is_file()
    assert not (data_dir.parent / "evil.png").exists()


def test_photo_between_limits_rejected_and_empty_ignored(client, data_dir):
    big = b"x" * (5 * 1024 * 1024 + 1)
    resp = client.post(
        "/products/new",
        data={**valid_form(), "photo": (io.BytesIO(big), "big.png")},
        content_type="multipart/form-data",
    )
    assert resp.status_code == 400
    assert "больше 5 МБ" in resp.get_data(as_text=True)
    assert len(storage.read_products(data_dir)) == 10

    resp = client.post(
        "/products/new",
        data={**valid_form(), "photo": (io.BytesIO(b""), "")},
        content_type="multipart/form-data",
    )
    assert resp.status_code == 302
    assert storage.read_products(data_dir)[-1]["photo"] == ""

# --- Telegram: настройки, сводка, отправка через Bot API ---

TELEGRAM_TOKEN = "123456789:AAHtest_token_1234567890abcdef"


def test_telegram_settings_validation_and_masking(client, data_dir, monkeypatch):
    monkeypatch.delenv("TELEGRAM_BOT_TOKEN", raising=False)
    monkeypatch.delenv("TELEGRAM_CHAT_ID", raising=False)

    page = client.get("/telegram").get_data(as_text=True)
    assert "не настроен" in page and "Сводка для отправки" in page
    assert "disabled" in page

    for form in (
        {"bot_token": "", "chat_id": ""},
        {"bot_token": "abc", "chat_id": "123"},
        {"bot_token": TELEGRAM_TOKEN, "chat_id": "bad chat"},
        {"bot_token": TELEGRAM_TOKEN, "chat_id": "@x"},
    ):
        resp = client.post("/telegram", data=form)
        assert resp.status_code == 400
        assert not (data_dir / telegram.CONFIG_FILE).exists()

    resp = client.post("/telegram", data={"bot_token": TELEGRAM_TOKEN, "chat_id": "-1001234567890"})
    assert resp.status_code == 302
    assert telegram.load_config(data_dir) == {
        "bot_token": TELEGRAM_TOKEN, "chat_id": "-1001234567890",
        "daily_enabled": False, "daily_time": "09:00", "last_daily_date": "",
    }
    saved = json.loads((data_dir / telegram.CONFIG_FILE).read_text(encoding="utf-8"))
    assert saved["bot_token"] == TELEGRAM_TOKEN

    page = client.get("/telegram").get_data(as_text=True)
    assert TELEGRAM_TOKEN not in page
    assert "Токен сохранён" in page and "подключён" in page

    resp = client.post("/telegram", data={"bot_token": "", "chat_id": "@my_channel"})
    assert resp.status_code == 302
    assert telegram.load_config(data_dir)["bot_token"] == TELEGRAM_TOKEN
    assert telegram.load_config(data_dir)["chat_id"] == "@my_channel"


def test_telegram_env_fallback(tmp_path, monkeypatch):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", TELEGRAM_TOKEN)
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "987")
    cfg = telegram.load_config(tmp_path)
    assert cfg["bot_token"] == TELEGRAM_TOKEN and cfg["chat_id"] == "987"
    (tmp_path / telegram.CONFIG_FILE).write_text("{сломано", encoding="utf-8")
    assert telegram.load_config(tmp_path)["bot_token"] == TELEGRAM_TOKEN


def test_telegram_send_summary_and_test(client, data_dir, monkeypatch):
    monkeypatch.delenv("TELEGRAM_BOT_TOKEN", raising=False)
    monkeypatch.delenv("TELEGRAM_CHAT_ID", raising=False)
    calls = []

    def fake_send(token, chat_id, text, reply_markup=None):
        calls.append((token, chat_id, text))

    monkeypatch.setattr(telegram, "send_message", fake_send)

    resp = client.post("/telegram/send", follow_redirects=True)
    assert resp.status_code == 200
    assert "Сначала укажите токен бота и chat_id" in resp.get_data(as_text=True)
    assert calls == []

    resp = client.post(
        "/telegram",
        data={"bot_token": TELEGRAM_TOKEN, "chat_id": "42", "action": "test"},
        follow_redirects=True,
    )
    assert "Настройки сохранены, тестовое сообщение отправлено." in resp.get_data(as_text=True)
    assert len(calls) == 1
    assert calls[0][0] == TELEGRAM_TOKEN and calls[0][1] == "42"
    assert "тестовое сообщение" in calls[0][2]

    resp = client.post("/telegram/send", follow_redirects=True)
    assert "Сводка отправлена в Telegram." in resp.get_data(as_text=True)
    assert len(calls) == 2
    report = calls[1][2]
    assert report.startswith("Полка — сводка по товарам")
    assert "Товаров: 10 · с рисками:" in report
    assert "Выручка:" in report and "Прибыль:" in report and "Реклама:" in report
    assert "🔴 Риски:" in report and "🟡 Рекомендации:" in report and "🟢 Нормальные:" in report
    assert "Товары с рисками" not in report

    def fail_send(token, chat_id, text, reply_markup=None):
        raise telegram.TelegramError("Токен бота неверный или отозван")

    monkeypatch.setattr(telegram, "send_message", fail_send)
    resp = client.post("/telegram/send", follow_redirects=True)
    assert "Не удалось отправить сводку: Токен бота неверный или отозван" in resp.get_data(as_text=True)
    assert "flash-error" in resp.get_data(as_text=True)


def test_telegram_report_counts_instead_of_details():
    zero = Decimal("0")
    data = {
        "count": 4, "risky": 3, "totals": {"revenue": zero, "profit": zero, "ad_spend": zero},
        "rows": [
            {
                "p": {"name": "Опасный", "marketplace": "Ozon"},
                "m": {"profit": zero},
                "risks": [
                    {"level": "warn", "text": "Обычное предупреждение."},
                    {"level": "danger", "text": "Очень длинное опасное описание " * 12},
                ],
            },
            {
                "p": {"name": "С рекомендацией", "marketplace": "WB"},
                "m": {"profit": zero},
                "risks": [{"level": "warn", "text": "Совет по товару."}],
            },
            {
                "p": {"name": "Нормальный 1", "marketplace": "WB"},
                "m": {"profit": zero}, "risks": [],
            },
            {
                "p": {"name": "Нормальный 2", "marketplace": "Ozon"},
                "m": {"profit": zero}, "risks": [],
            },
        ],
    }
    report = _telegram_report(data)
    assert "🔴 Риски: 1" in report
    assert "🟡 Рекомендации: 1" in report
    assert "🟢 Нормальные: 2" in report
    assert "Очень длинное опасное описание" not in report
    assert "Совет по товару." not in report
    assert len(report) < 600
    assert _truncate_telegram("я" * 5000).endswith("… Сводка обрезана.")

    empty = {
        "count": 0, "risky": 0, "totals": {"revenue": zero, "profit": zero, "ad_spend": zero},
        "rows": [],
    }
    empty_report = _telegram_report(empty)
    assert "🔴 Риски: 0" in empty_report
    assert "🟡 Рекомендации: 0" in empty_report
    assert "🟢 Нормальные: 0" in empty_report


def test_telegram_send_message_request_and_errors(monkeypatch):
    captured = {}

    class FakeResponse:
        def __init__(self, payload):
            self.payload = payload

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def read(self):
            return self.payload

    def fake_urlopen(req, timeout):
        captured["url"] = req.full_url
        captured["body"] = json.loads(req.data.decode("utf-8"))
        captured["timeout"] = timeout
        return FakeResponse(b'{"ok": true}')

    monkeypatch.setattr(telegram.urllib.request, "urlopen", fake_urlopen)
    telegram.send_message("123:abc", "42", "Привет")
    assert captured["url"] == "https://api.telegram.org/bot123:abc/sendMessage"
    assert captured["body"] == {"chat_id": "42", "text": "Привет", "disable_web_page_preview": True}
    assert captured["timeout"] == 10

    telegram.edit_message_text("123:abc", "42", 77, "Новое", reply_markup={"inline_keyboard": []})
    assert captured["url"] == "https://api.telegram.org/bot123:abc/editMessageText"
    assert captured["body"] == {
        "chat_id": "42", "message_id": 77, "text": "Новое",
        "disable_web_page_preview": True, "reply_markup": {"inline_keyboard": []},
    }

    monkeypatch.setattr(
        telegram.urllib.request, "urlopen",
        lambda req, timeout: FakeResponse(b'{"ok": false, "description": "Bad Request: chat not found"}'),
    )
    with pytest.raises(telegram.TelegramError) as exc:
        telegram.send_message("123:abc", "42", "x")
    assert "Чат не найден" in str(exc.value)

    def boom(req, timeout):
        raise urllib.error.URLError("сеть недоступна")

    monkeypatch.setattr(telegram.urllib.request, "urlopen", boom)
    with pytest.raises(telegram.TelegramError) as exc:
        telegram.send_message("123:abc", "42", "x")
    assert "Нет связи с Telegram" in str(exc.value)


def test_telegram_daily_settings_validation_save_and_due(client, data_dir, monkeypatch):
    monkeypatch.delenv("TELEGRAM_BOT_TOKEN", raising=False)
    monkeypatch.delenv("TELEGRAM_CHAT_ID", raising=False)

    assert any("ЧЧ:ММ" in e for e in telegram.validate(TELEGRAM_TOKEN, "42", True, "25:99"))
    assert any("ежедневную" in e for e in telegram.validate("", "", True, "09:00"))

    resp = client.post("/telegram", data={
        "bot_token": TELEGRAM_TOKEN, "chat_id": "42",
        "daily_enabled": "1", "daily_time": "25:00",
    })
    assert resp.status_code == 400 and "ЧЧ:ММ" in resp.get_data(as_text=True)
    assert not (data_dir / telegram.CONFIG_FILE).exists()

    resp = client.post("/telegram", data={
        "bot_token": TELEGRAM_TOKEN, "chat_id": "42",
        "daily_enabled": "1", "daily_time": "07:45",
    })
    assert resp.status_code == 302
    cfg = telegram.load_config(data_dir)
    assert cfg["daily_enabled"] is True and cfg["daily_time"] == "07:45"
    page = client.get("/telegram").get_data(as_text=True)
    assert 'name="daily_enabled" value="1" checked' in page
    assert 'name="daily_time" value="07:45"' in page

    cfg_due = {**cfg, "last_daily_date": ""}
    assert not telegram.due_daily(cfg_due, datetime(2026, 12, 30, 7, 44))
    assert telegram.due_daily(cfg_due, datetime(2026, 12, 30, 7, 45))
    assert not telegram.due_daily({**cfg_due, "last_daily_date": "2026-12-30"}, datetime(2026, 12, 30, 9, 0))
    assert not telegram.due_daily({**cfg_due, "daily_enabled": False}, datetime(2026, 12, 30, 9, 0))

    resp = client.post("/telegram", data={"bot_token": "", "chat_id": "42", "daily_time": "07:45"})
    assert resp.status_code == 302
    assert telegram.load_config(data_dir)["daily_enabled"] is False


def test_telegram_bot_navigation_products_and_summary(data_dir):
    start_text, menu_kb = _telegram_bot_response("/start", str(data_dir))
    assert start_text.startswith("Полка — сводка по товарам")
    assert "Выручка:" in start_text and "Прибыль:" in start_text and "Реклама:" in start_text
    buttons = [b for row in menu_kb["inline_keyboard"] for b in row]
    assert {b["callback_data"] for b in buttons} == {"report", "products", "problems"}

    help_text, _ = _telegram_bot_response("/help", str(data_dir))
    assert "/summary" in help_text and "/products" in help_text and "/problems" in help_text

    report_text, report_kb = _telegram_bot_response("report", str(data_dir))
    assert report_text.startswith("Полка — сводка по товарам")
    assert report_kb == menu_kb

    list_text, list_kb = _telegram_bot_response("products", str(data_dir))
    page_callbacks = [b["callback_data"] for row in list_kb["inline_keyboard"] for b in row]
    assert {"p:1", "p:5", "products:2", "menu"} <= set(page_callbacks)
    assert "p:6" not in page_callbacks
    assert "страница 1 из 2 (всего 10)" in list_text
    assert any("Термокружка" in b["text"] for row in list_kb["inline_keyboard"] for b in row)

    list2_text, list2_kb = _telegram_bot_response("products:2", str(data_dir))
    page2_callbacks = [b["callback_data"] for row in list2_kb["inline_keyboard"] for b in row]
    assert {"p:6", "p:10", "products:1", "menu"} <= set(page2_callbacks)
    assert "p:1" not in page2_callbacks
    assert "страница 2 из 2 (всего 10)" in list2_text
    clamped_text, _ = _telegram_bot_response("products:99", str(data_dir))
    assert "страница 2 из 2 (всего 10)" in clamped_text

    problems_text, problems_kb = _telegram_bot_response("problems", str(data_dir))
    problem_callbacks = [b["callback_data"] for row in problems_kb["inline_keyboard"] for b in row]
    assert "p:4:problems:1" in problem_callbacks and "menu" in problem_callbacks
    assert "Проблемные товары — страница 1 из 1 (всего 1)" in problems_text
    assert any(
        b["text"].startswith("🟡 ") and "Массажный валик" in b["text"]
        for row in problems_kb["inline_keyboard"] for b in row
    )

    text, kb = _telegram_bot_response("p:1", str(data_dir))
    assert text.startswith("Полка — товар:")
    assert "Прибыль:" in text and "маржа:" in text and "Риски и что улучшить:" in text
    assert any(b["callback_data"] == "products" for row in kb["inline_keyboard"] for b in row)

    missing, _ = _telegram_bot_response("p:999", str(data_dir))
    assert "не найден" in missing


def test_telegram_bot_problem_products_paginated(data_dir):
    for pid in range(1, 7):
        storage.update_product(data_dir, pid, {"stock_qty": 0})

    text, kb = _telegram_bot_response("/problems", str(data_dir))
    callbacks = [b["callback_data"] for row in kb["inline_keyboard"] for b in row]
    assert "страница 1 из 2 (всего 6)" in text
    assert {"p:1:problems:1", "p:5:problems:1", "problems:2", "menu"} <= set(callbacks)
    assert "p:6:problems:1" not in callbacks

    text2, kb2 = _telegram_bot_response("problems:2", str(data_dir))
    callbacks2 = [b["callback_data"] for row in kb2["inline_keyboard"] for b in row]
    assert "страница 2 из 2 (всего 6)" in text2
    assert {"p:6:problems:2", "problems:1", "menu"} <= set(callbacks2)
    assert all(
        b["text"].startswith("🔴 ") and " · " in b["text"]
        for row in kb2["inline_keyboard"] for b in row if b["callback_data"].startswith("p:")
    )

    card_text, card_kb = _telegram_bot_response("p:2:problems:1", str(data_dir))
    assert card_text.startswith("Полка — товар:")
    assert card_kb["inline_keyboard"][0] == [
        {"text": "⬅️ Предыдущий", "callback_data": "p:1:problems:1"},
        {"text": "Следующий ➡️", "callback_data": "p:3:problems:1"},
    ]
    card_callbacks = [b["callback_data"] for row in card_kb["inline_keyboard"] for b in row]
    assert {"problems:1", "report"} <= set(card_callbacks)
    assert "products" not in card_callbacks

    _, first_kb = _telegram_bot_response("p:1:problems:1", str(data_dir))
    assert [b["callback_data"] for b in first_kb["inline_keyboard"][0]] == [
        "p:2:problems:1",
    ]
    _, last_page1_kb = _telegram_bot_response("p:5:problems:1", str(data_dir))
    assert [b["callback_data"] for b in last_page1_kb["inline_keyboard"][0]] == [
        "p:4:problems:1",
        "p:6:problems:2",
    ]
    _, last_kb = _telegram_bot_response("p:6:problems:2", str(data_dir))
    assert [b["callback_data"] for b in last_kb["inline_keyboard"][0]] == [
        "p:5:problems:1",
    ]
    last_rows = last_kb["inline_keyboard"]
    assert {"text": "⬅️ К проблемным", "callback_data": "problems:2"} in last_rows[1]


def test_telegram_process_update_filters_chat_and_edits_current_message(data_dir, monkeypatch):
    cfg = {"bot_token": TELEGRAM_TOKEN, "chat_id": "42"}
    sent, edited, answered = [], [], []
    next_id = {"value": 100}

    def fake_send(token, chat_id, text, reply_markup=None):
        sent.append((chat_id, text, reply_markup))
        next_id["value"] += 1
        return {"message_id": next_id["value"]}

    def fake_edit(token, chat_id, message_id, text, reply_markup=None):
        edited.append((chat_id, message_id, text, reply_markup))
        return {"message_id": message_id}

    monkeypatch.setattr(telegram, "send_message", fake_send)
    monkeypatch.setattr(telegram, "edit_message_text", fake_edit)
    monkeypatch.setattr(
        telegram, "answer_callback_query",
        lambda token, cid, text="": answered.append(cid),
    )

    state = {}
    _process_bot_update({"message": {"chat": {"id": 42}, "text": "/summary"}}, cfg, str(data_dir), state)
    assert len(sent) == 1 and sent[0][0] == "42"
    assert sent[0][1].startswith("Полка — сводка по товарам")
    assert sent[0][2]["inline_keyboard"][0][0]["callback_data"] == "report"
    assert state["panel_message_id"] == 101

    _process_bot_update({"message": {"chat": {"id": 42}, "text": "/products"}}, cfg, str(data_dir), state)
    assert len(sent) == 1 and len(edited) == 1
    assert edited[0][1] == 101 and "Выберите товар" in edited[0][2]

    _process_bot_update({"message": {"chat": {"id": 99}, "text": "/summary"}}, cfg, str(data_dir), state)
    _process_bot_update({
        "callback_query": {"id": "cb-foreign", "data": "report", "message": {"chat": {"id": 99}, "message_id": 5}},
    }, cfg, str(data_dir), state)
    assert len(sent) == 1 and len(edited) == 1 and answered == []

    _process_bot_update({
        "callback_query": {
            "id": "cb1", "data": "p:1",
            "message": {"chat": {"id": 42}, "message_id": 777},
        },
    }, cfg, str(data_dir), state)
    assert answered == ["cb1"] and len(edited) == 2
    assert edited[1][1] == 777 and edited[1][2].startswith("Полка — товар:")
    assert edited[1][3]["inline_keyboard"][0][0]["callback_data"] == "products"
    assert state["panel_message_id"] == 777

    # Если старое сообщение удалено, бот присылает новое вместо ошибки.
    def missing_message(*args, **kwargs):
        raise telegram.TelegramError("Telegram отклонил запрос: Bad Request: message to edit not found")

    monkeypatch.setattr(telegram, "edit_message_text", missing_message)
    _process_bot_update({"message": {"chat": {"id": 42}, "text": "/summary"}}, cfg, str(data_dir), state)
    assert len(sent) == 2 and state["panel_message_id"] == 102

    _process_bot_update({"message": {"chat": {"username": "my_channel"}, "text": "/summary"}},
                        {**cfg, "chat_id": "@my_channel"}, str(data_dir))
    assert len(sent) == 3


def test_product_card_telegram_button_sends_summary(client, data_dir, monkeypatch):
    monkeypatch.delenv("TELEGRAM_BOT_TOKEN", raising=False)
    monkeypatch.delenv("TELEGRAM_CHAT_ID", raising=False)
    page = client.get("/products/1/edit").get_data(as_text=True)
    assert 'action="/products/1/telegram"' in page and "Отправить сводку в Telegram" in page

    sent = []
    monkeypatch.setattr(
        telegram, "send_message",
        lambda token, chat_id, text, reply_markup=None: sent.append((token, chat_id, text, reply_markup)),
    )
    resp = client.post("/products/1/telegram", follow_redirects=True)
    assert "Сначала укажите токен бота" in resp.get_data(as_text=True)
    assert sent == []

    client.post("/telegram", data={"bot_token": TELEGRAM_TOKEN, "chat_id": "42"})
    resp = client.post("/products/1/telegram", follow_redirects=True)
    assert "Сводка по товару" in resp.get_data(as_text=True)
    assert len(sent) == 1 and sent[0][1] == "42"
    assert sent[0][2].startswith("Полка — товар:") and "Прибыль:" in sent[0][2]
    assert sent[0][3]["inline_keyboard"][0][0]["callback_data"] == "products"

    def fail(*args, **kwargs):
        raise telegram.TelegramError("Токен бота неверный или отозван")

    monkeypatch.setattr(telegram, "send_message", fail)
    resp = client.post("/products/1/telegram", follow_redirects=True)
    assert "Не удалось отправить сводку: Токен бота неверный или отозван" in resp.get_data(as_text=True)


def test_telegram_product_report_without_history():
    product = make_product(name="Товар без истории")
    text = _telegram_product_report(product, [], date(2026, 12, 30))
    assert text.startswith("Полка — товар: Товар без истории")
    assert "Спрос: — · хватит запаса: —" in text
    assert "Риски и что улучшить:" in text


def test_telegram_reports_inactive_and_out_of_stock():
    zero = Decimal("0")
    data = {
        "count": 3, "risky": 1, "totals": {"revenue": zero, "profit": zero, "ad_spend": zero},
        "rows": [
            {
                "p": {"name": "Снятый товар", "marketplace": "Ozon", "active": False, "stock_qty": 5},
                "m": {"profit": zero}, "risks": [],
            },
            {
                "p": {"name": "Закончился", "marketplace": "WB", "active": True, "stock_qty": 0},
                "m": {"profit": zero},
                "risks": [{"level": "danger", "text": "Товар закончился — оформите поставку."}],
            },
            {
                "p": {"name": "Всё сразу", "marketplace": "Яндекс Маркет", "active": False, "stock_qty": 0},
                "m": {"profit": zero}, "risks": [],
            },
        ],
    }
    report = _telegram_report(data)
    assert "Статусы товаров:" in report
    assert "• Снятый товар (Ozon) — не в продаже" in report
    assert "• Закончился (WB) — нет в наличии" in report
    assert "• Всё сразу (Яндекс Маркет) — не в продаже, нет в наличии" in report
    assert "🔴 Риски: 1" in report
    assert "🟡 Рекомендации: 0" in report
    assert "🟢 Нормальные: 2" in report
    assert "Товар закончился — оформите поставку." not in report

    offline = make_product(name="Снят и пуст", active=False, stock_qty=0)
    text = _telegram_product_report(offline, [], date(2026, 12, 30))
    assert "Ozon · не в продаже, нет в наличии" in text

    empty_stock = make_product(name="Пустой склад", stock_qty=0)
    text = _telegram_product_report(empty_stock, [], date(2026, 12, 30))
    assert "Ozon · нет в наличии" in text


def test_telegram_cache_fallback_when_data_unavailable(client, data_dir, monkeypatch):
    # Обычные просмотры сохраняют сводку, каталог и карточку товара в кэш.
    storage.update_product(data_dir, 1, {"active": False, "stock_qty": 0})
    client.get("/")
    client.get("/products/1/edit")
    cache = telegram.load_cache(data_dir)
    assert cache["summary"]["text"].startswith("Полка — сводка по товарам")
    assert "не в продаже, нет в наличии" in cache["summary"]["text"]
    assert cache["catalog"]["items"] and cache["catalog"]["saved_at"]
    assert "1" in cache["products"] and cache["products"]["1"]["text"].startswith("Полка — товар:")
    assert "не в продаже, нет в наличии" in cache["products"]["1"]["text"]
    saved = json.loads((data_dir / telegram.CACHE_FILE).read_text(encoding="utf-8"))
    assert "bot_token" not in json.dumps(saved)

    def broken(*args, **kwargs):
        raise storage.StorageError("CSV временно недоступен")

    monkeypatch.setattr(storage, "read_products", broken)

    text, kb = _telegram_bot_response("/start", str(data_dir))
    assert text.startswith("⚠️ Сервер не отвечает. Данные из кэша, актуально на ")
    assert "Полка — сводка по товарам" in text and "Выручка:" in text
    assert kb["inline_keyboard"][0][0]["callback_data"] == "report"

    text, kb = _telegram_bot_response("p:1", str(data_dir))
    assert text.startswith("⚠️ Сервер не отвечает. Данные из кэша, актуально на ")
    assert "Полка — товар:" in text and "Прибыль:" in text
    assert kb["inline_keyboard"][0][0]["callback_data"] == "products"

    text, kb = _telegram_bot_response("products", str(data_dir))
    assert "Сервер не отвечает" in text and "Список товаров из кэша, актуален на" in text
    assert "Страница 1 из 2" in text
    assert any(b["callback_data"] == "p:1" for row in kb["inline_keyboard"] for b in row)
    text, kb = _telegram_bot_response("products:2", str(data_dir))
    assert "Страница 2 из 2" in text
    assert any(b["callback_data"] == "p:6" for row in kb["inline_keyboard"] for b in row)

    text, kb = _telegram_bot_response("problems", str(data_dir))
    assert "Сервер не отвечает" in text and "проблемных товаров недоступен" in text
    assert kb["inline_keyboard"][0][0]["callback_data"] == "report"

    text, _ = _telegram_bot_response("p:999", str(data_dir))
    assert "Сервер не отвечает" in text and "нет сводки по этому товару" in text

    empty_dir = data_dir / "empty-cache"
    empty_dir.mkdir()
    text, _ = _telegram_bot_response("/start", str(empty_dir))
    assert "Сервер не отвечает" in text and "кэше ещё нет" in text
    text, _ = _telegram_bot_response("products", str(empty_dir))
    assert "Сервер не отвечает" in text and "списка товаров в кэше ещё нет" in text


def test_telegram_cache_saved_on_summary_and_product_send(client, data_dir, monkeypatch):
    monkeypatch.delenv("TELEGRAM_BOT_TOKEN", raising=False)
    monkeypatch.delenv("TELEGRAM_CHAT_ID", raising=False)
    monkeypatch.setattr(telegram, "send_message", lambda *a, **k: {"message_id": 1})
    client.post("/telegram", data={"bot_token": TELEGRAM_TOKEN, "chat_id": "42"})
    resp = client.post("/telegram/send", follow_redirects=True)
    assert "Сводка отправлена в Telegram." in resp.get_data(as_text=True)
    assert telegram.load_cache(data_dir)["summary"]["text"].startswith("Полка — сводка по товарам")

    (data_dir / telegram.CACHE_FILE).unlink()
    resp = client.post("/products/1/telegram", follow_redirects=True)
    assert "Сводка по товару" in resp.get_data(as_text=True)
    cache = telegram.load_cache(data_dir)
    assert "1" in cache["products"]
    assert cache["products"]["1"]["saved_at"]
    assert cache["summary"] is None
