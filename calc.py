"""
Основная расчётная логика FAIRYPROF-бота по закупкам.
Это перенос (на Python) той же логики, что работает в веб-инструменте
(index.html): ABC-анализ, свой/авто минимальный остаток, сезонность,
баланс между филиалами Ош/Бишкек.

Файл не содержит ничего телеграм-специфичного — его можно
протестировать отдельно (см. если __name__ == "__main__" внизу).
"""
import json
import os
import re
from datetime import date

import openpyxl

HERE = os.path.dirname(os.path.abspath(__file__))

with open(os.path.join(HERE, "seasonal_coeff.json"), encoding="utf-8") as f:
    SEASONAL = json.load(f)  # {"fallback":[q1,q2,q3,q4], "products": {name: [q1,q2,q3,q4]}}

with open(os.path.join(HERE, "avg_daily.json"), encoding="utf-8") as f:
    AVG_DAILY_HISTORY = json.load(f)  # {name: шт/день в среднем за 2025-2026}


# ---------- колонки: те же эвристики, что и в веб-инструменте ----------
NAME_HINTS = ["наименование", "название товара", "назв", "товар", "наимен", "продукт", "name"]
STOCK_HINTS = ["общий остаток", "итого остаток", "остаток на складе", "остаток", "склад", "налич", "stock", "баланс"]
SOLD_HINTS = ["продано", "кол-во продан", "шт продано", "реализ", "расход", "sold"]
REVENUE_HINTS = ["выручка", "сумма продаж", "revenue", "сумма реализ"]
OSH_HINTS = ["ош (остаток)", "ош(остаток)", "fairy prof ош", "остаток ош", " ош "]
BISHKEK_HINTS = ["бишкек (остаток)", "бишкек(остаток)", "fairy prof бишкек", "остаток бишкек", "бишкек"]


def norm_name(s):
    return re.sub(r"\s+", " ", str(s).strip().lower())


def parse_num(v):
    if v is None or v == "":
        return 0.0
    if isinstance(v, (int, float)):
        return float(v)
    s = str(v).strip().replace(" ", "").replace(",", ".")
    try:
        return float(s)
    except ValueError:
        return 0.0


def guess_column(headers_lower, hints):
    for hint in hints:
        for i, h in enumerate(headers_lower):
            if hint in h:
                return i
    return None


def read_rows(path):
    """Returns (headers, rows) for the first sheet, like the browser tool's
    sheet_to_json(header:1)."""
    wb = openpyxl.load_workbook(path, read_only=True, data_only=True)
    ws = wb.active
    it = ws.iter_rows(values_only=True)
    headers = [str(h).strip() if h is not None else "" for h in next(it)]
    rows = [list(r) for r in it]
    return headers, rows


def detect_file_kind(headers):
    """'sales' if it has Продано/Выручка columns, 'stock' otherwise."""
    low = [h.lower() for h in headers]
    has_sold = guess_column(low, SOLD_HINTS) is not None
    has_revenue = guess_column(low, REVENUE_HINTS) is not None
    if has_sold or has_revenue:
        return "sales"
    return "stock"


def build_colmap(headers, keys_hints):
    low = [h.lower() for h in headers]
    return {k: guess_column(low, hints) for k, hints in keys_hints.items()}


def build_items_two_files(stock_path, sales_path):
    s_headers, s_rows = read_rows(stock_path)
    v_headers, v_rows = read_rows(sales_path)

    stock_map_cols = build_colmap(s_headers, {
        "name": NAME_HINTS, "stock": STOCK_HINTS,
        "stockOsh": OSH_HINTS, "stockBishkek": BISHKEK_HINTS,
    })
    sales_map_cols = build_colmap(v_headers, {
        "name": NAME_HINTS, "sold": SOLD_HINTS, "revenue": REVENUE_HINTS,
    })

    branch_available = stock_map_cols["stockOsh"] is not None and stock_map_cols["stockBishkek"] is not None

    stock_map = {}
    for r in s_rows:
        if stock_map_cols["name"] is None or stock_map_cols["stock"] is None:
            break
        name = str(r[stock_map_cols["name"]] or "").strip()
        if not name:
            continue
        key = norm_name(name)
        entry = stock_map.setdefault(key, {"name": name, "stock": 0.0, "stockOsh": 0.0, "stockBishkek": 0.0})
        entry["stock"] += parse_num(r[stock_map_cols["stock"]])
        if branch_available:
            entry["stockOsh"] += parse_num(r[stock_map_cols["stockOsh"]])
            entry["stockBishkek"] += parse_num(r[stock_map_cols["stockBishkek"]])

    sales_map = {}
    for r in v_rows:
        if sales_map_cols["name"] is None or sales_map_cols["sold"] is None:
            break
        name = str(r[sales_map_cols["name"]] or "").strip()
        if not name:
            continue
        key = norm_name(name)
        entry = sales_map.setdefault(key, {"name": name, "sold": 0.0, "revenue": 0.0})
        entry["sold"] += parse_num(r[sales_map_cols["sold"]])
        if sales_map_cols["revenue"] is not None:
            entry["revenue"] += parse_num(r[sales_map_cols["revenue"]])

    all_keys = set(stock_map) | set(sales_map)
    items = []
    for key in all_keys:
        s = stock_map.get(key)
        v = sales_map.get(key)
        no_stock_data = s is None and v is not None
        item = {
            "name": (s and s["name"]) or (v and v["name"]) or key,
            "stock": s["stock"] if s else 0.0,
            "sold": v["sold"] if v else 0.0,
            "revenue": v["revenue"] if v else 0.0,
            "noStockData": no_stock_data,
        }
        if branch_available:
            item["stockOsh"] = s["stockOsh"] if s else 0.0
            item["stockBishkek"] = s["stockBishkek"] if s else 0.0
        items.append(item)

    return items, branch_available


def quarter_for_month(m):  # m: 1-12
    if m in (12, 1, 2, 3):
        return 0
    if m in (4, 5, 6):
        return 1
    if m in (7, 8):
        return 2
    return 3


def get_seasonal_multiplier(name, use_seasonal, today=None):
    if not use_seasonal:
        return 1.0
    today = today or date.today()
    q = quarter_for_month(today.month)
    arr = SEASONAL["products"].get(norm_name(name)) or SEASONAL["fallback"]
    v = arr[q] if arr and len(arr) > q else 1.0
    return v if isinstance(v, (int, float)) and v > 0 else 1.0


def calculate(items, settings, min_stock_overrides, branch_available):
    """settings: {periodDays, targetDays, critDays, autoMinDays, useSeasonal}
    min_stock_overrides: {normName: number|None} — None means "explicitly
    disabled" (same semantics as the web tool)."""
    period_days = max(1, settings.get("periodDays", 30))
    target_days = max(1, settings.get("targetDays", 30))
    crit_days = max(0, settings.get("critDays", 7))
    auto_min_days = max(0, settings.get("autoMinDays", 5))
    use_seasonal = settings.get("useSeasonal", True)

    # merge duplicates by exact name (mirrors the web tool)
    merged = {}
    for it in items:
        m = merged.setdefault(it["name"], {
            "name": it["name"], "stock": 0.0, "sold": 0.0, "revenue": 0.0,
            "stockOsh": 0.0, "stockBishkek": 0.0, "noStockData": False,
        })
        m["stock"] += it["stock"]
        m["sold"] += it["sold"]
        m["revenue"] += it.get("revenue", 0.0)
        if branch_available:
            m["stockOsh"] += it.get("stockOsh", 0.0)
            m["stockBishkek"] += it.get("stockBishkek", 0.0)
        if it.get("noStockData"):
            m["noStockData"] = True

    computed = []
    for it in merged.values():
        velocity = it["sold"] / period_days
        days_left = max(0.0, it["stock"] / velocity) if velocity > 0 else float("inf")
        seasonal_mult = get_seasonal_multiplier(it["name"], use_seasonal)
        target_stock = velocity * target_days * seasonal_mult
        reorder_qty = max(0, round(target_stock - it["stock"]))
        if velocity == 0:
            reorder_qty = 0
        status = "ok"
        if it["noStockData"]:
            reorder_qty = 0
            status = "unknown"
        elif velocity > 0 and it["stock"] <= 0:
            status = "out"
        elif velocity > 0 and days_left <= crit_days:
            status = "critical"
        elif reorder_qty > 0:
            status = "reorder"
        elif it["sold"] == 0:
            status = "dead"

        row = dict(it, velocity=velocity, daysLeft=days_left, reorderQty=reorder_qty,
                   status=status, seasonalMult=seasonal_mult)
        computed.append(row)

    _attach_abc_and_min_stock(computed, min_stock_overrides, auto_min_days)
    if branch_available:
        _attach_branch_balance(computed)
    else:
        for r in computed:
            r["branchImbalance"] = False

    return computed


def _attach_abc_and_min_stock(computed, min_stock_overrides, auto_min_days):
    has_revenue = any(it["revenue"] > 0 for it in computed)
    basis = "revenue" if has_revenue else "sold"
    total = sum(it[basis] for it in computed) or 0

    ranked = sorted(computed, key=lambda it: it[basis], reverse=True)
    cum = 0.0
    for it in ranked:
        cum += it[basis]
        share = (cum / total) if total > 0 else 0
        if it[basis] <= 0:
            it["abc"] = "C"
        elif share <= 0.8:
            it["abc"] = "A"
        elif share <= 0.95:
            it["abc"] = "B"
        else:
            it["abc"] = "C"

    for it in computed:
        key = norm_name(it["name"])
        min_stock, auto = None, False
        if key in min_stock_overrides:
            m = min_stock_overrides[key]
            min_stock = None if m is None else float(m)
        else:
            avg_daily = AVG_DAILY_HISTORY.get(key)
            if avg_daily and auto_min_days > 0:
                min_stock = round(avg_daily * auto_min_days)
                auto = True
        it["minStock"] = min_stock
        it["minStockAuto"] = auto
        it["belowMinStock"] = min_stock is not None and min_stock > 0 and it["stock"] <= min_stock


def _attach_branch_balance(computed):
    for it in computed:
        osh = it.get("stockOsh", 0) or 0
        bishkek = it.get("stockBishkek", 0) or 0
        one_empty = (osh <= 0 and bishkek > 0) or (bishkek <= 0 and osh > 0)
        worth_flagging = (
            it["velocity"] > 0 or it["reorderQty"] > 0
            or it["status"] in ("critical", "out") or it["belowMinStock"]
        )
        it["branchImbalance"] = one_empty and worth_flagging
        if it["branchImbalance"]:
            if osh <= 0:
                it["transferFrom"], it["transferTo"], it["transferQty"] = "Бишкек", "Ош", bishkek
            else:
                it["transferFrom"], it["transferTo"], it["transferQty"] = "Ош", "Бишкек", osh
