"""
Очередь заказов FAIRYPROF (общий список, без деления по поставщикам).

Три состояния товара:
  cart     — «в корзине»: отмечен к заказу, ещё копим за неделю;
  ordered  — «заказано»: отправили поставщику, ждём;
  received — пришло по накладной, но в Aynur-остатках бот это ещё не видел
             (до следующей выгрузки остатков).

Главное правило: всё, что уже в корзине, заказано или только что пришло,
бот считает «уже едет» и вычитает из нового расчёта «заказать». Поэтому
2 + 2 + 2 не задваивается: если вчера в корзину легло 2, а сегодня бот
считает 7 — к заказу покажется только 5, в сумме будет 7.
"""
import json
import os
import re
import time

import calc

SHARED_DIR_NAME = "_shared"


def _now():
    return int(time.time())


def match_key(name):
    """Ключ для сопоставления названий: регистр, пробелы, мм/mm, ё/е."""
    n = calc.norm_name(name).replace("ё", "е")
    n = re.sub(r"(\d)\s*мм\b", r"\1mm", n)
    n = re.sub(r"(\d)\s*mm\b", r"\1mm", n)
    return n


class OrderBook:
    def __init__(self, data_dir):
        self.dir = os.path.join(data_dir, SHARED_DIR_NAME)
        os.makedirs(self.dir, exist_ok=True)
        self.path = os.path.join(self.dir, "orders.json")
        self.state = self._load()

    # ---------- хранение ----------
    def _load(self):
        if os.path.exists(self.path):
            with open(self.path, encoding="utf-8") as f:
                st = json.load(f)
        else:
            st = {}
        st.setdefault("items", {})     # key -> {name, cart, ordered, cartSince, orderedAt, orderNo}
        st.setdefault("received", {})  # key -> [{qty, at}]
        st.setdefault("orders", [])    # история отправленных заказов
        st.setdefault("invoices", [])  # история накладных
        st.setdefault("nextOrderNo", 1)
        return st

    def save(self):
        tmp = self.path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(self.state, f, ensure_ascii=False, indent=1)
        os.replace(tmp, self.path)

    def _item(self, name):
        key = match_key(name)
        it = self.state["items"].setdefault(key, {"name": name, "cart": 0.0, "ordered": 0.0})
        it["name"] = name
        return key, it

    def _cleanup(self, key):
        it = self.state["items"].get(key)
        if it and it.get("cart", 0) <= 0 and it.get("ordered", 0) <= 0:
            del self.state["items"][key]

    # ---------- сколько «уже едет» ----------
    def received_qty(self, key):
        return sum(r["qty"] for r in self.state["received"].get(key, []))

    def pending(self, name):
        key = match_key(name)
        it = self.state["items"].get(key, {})
        return it.get("cart", 0.0) + it.get("ordered", 0.0) + self.received_qty(key)

    def on_new_stock(self, stock_mtime):
        """Пришли свежие остатки из Aynur — всё, что пришло по накладным
        раньше этой выгрузки, в них уже учтено."""
        changed = False
        for key in list(self.state["received"]):
            keep = [r for r in self.state["received"][key] if r["at"] > stock_mtime]
            if len(keep) != len(self.state["received"][key]):
                changed = True
            if keep:
                self.state["received"][key] = keep
            else:
                del self.state["received"][key]
        if changed:
            self.save()

    def annotate(self, rows):
        """Добавляет к строкам расчёта cart / ordered / received / toOrder."""
        for r in rows:
            key = match_key(r["name"])
            it = self.state["items"].get(key, {})
            r["cart"] = it.get("cart", 0.0)
            r["ordered"] = it.get("ordered", 0.0)
            r["received"] = self.received_qty(key)
            pend = r["cart"] + r["ordered"] + r["received"]
            r["toOrder"] = max(0, int(round(r.get("reorderQty", 0) - pend)))
        return rows

    # ---------- корзина ----------
    def add_to_cart(self, lines):
        """lines: [{name, qty}] — qty добавляется к тому, что уже в корзине."""
        n = 0
        for ln in lines:
            qty = float(ln.get("qty") or 0)
            if qty <= 0:
                continue
            key, it = self._item(ln["name"])
            if it.get("cart", 0) <= 0:
                it["cartSince"] = _now()
            it["cart"] = it.get("cart", 0) + qty
            n += 1
        self.save()
        return n

    def set_cart(self, name, qty):
        key, it = self._item(name)
        it["cart"] = max(0.0, float(qty or 0))
        self._cleanup(key)
        self.save()

    def set_ordered(self, name, qty):
        key, it = self._item(name)
        it["ordered"] = max(0.0, float(qty or 0))
        self._cleanup(key)
        self.save()

    def mark_ordered(self, names=None):
        """Корзина → «заказано». names=None — всю корзину. Возвращает запись заказа."""
        keys = [match_key(n) for n in names] if names else list(self.state["items"])
        lines = []
        for key in keys:
            it = self.state["items"].get(key)
            if not it or it.get("cart", 0) <= 0:
                continue
            lines.append({"name": it["name"], "qty": it["cart"]})
            it["ordered"] = it.get("ordered", 0) + it["cart"]
            it["cart"] = 0.0
            it["orderedAt"] = _now()
            it["orderNo"] = self.state["nextOrderNo"]
        if not lines:
            return None
        order = {"no": self.state["nextOrderNo"], "at": _now(), "lines": lines}
        self.state["orders"].append(order)
        self.state["orders"] = self.state["orders"][-200:]
        self.state["nextOrderNo"] += 1
        self.save()
        return order

    # ---------- накладная ----------
    def apply_invoice(self, invoice, known_names=()):
        """Списывает пришедшее: сначала из «заказано», потом из корзины.
        Возвращает отчёт для сообщения в чат."""
        known = {match_key(n): n for n in known_names}
        report = {"matched": [], "notQueued": [], "unknown": []}
        at = _now()
        for ln in invoice["lines"]:
            key = match_key(ln["name"])
            qty = float(ln["qty"])
            it = self.state["items"].get(key)
            if key not in known and not it:
                report["unknown"].append(ln)
            took = 0.0
            if it:
                for field in ("ordered", "cart"):
                    t = min(it.get(field, 0.0), qty - took)
                    if t > 0:
                        it[field] -= t
                        took += t
                self._cleanup(key)
            if took > 0:
                report["matched"].append({"name": ln["name"], "qty": qty, "fromQueue": took})
            elif key in known:
                report["notQueued"].append(ln)
            # пришедшее — «уже на складе», пока не придёт свежая выгрузка остатков
            self.state["received"].setdefault(key, []).append({"qty": qty, "at": at})
        self.state["invoices"].append({
            "no": invoice.get("no"), "date": invoice.get("date"), "supplier": invoice.get("supplier"),
            "store": invoice.get("store"), "at": at, "lines": invoice["lines"],
        })
        self.state["invoices"] = self.state["invoices"][-200:]
        self.save()
        return report

    def invoice_seen(self, no, date):
        return any(i.get("no") == no and i.get("date") == date for i in self.state["invoices"]) if no else False

    # ---------- для мини-приложения ----------
    def lists(self):
        cart, ordered = [], []
        for key, it in self.state["items"].items():
            if it.get("cart", 0) > 0:
                cart.append({"name": it["name"], "qty": it["cart"], "since": it.get("cartSince")})
            if it.get("ordered", 0) > 0:
                ordered.append({"name": it["name"], "qty": it["ordered"], "at": it.get("orderedAt"), "orderNo": it.get("orderNo")})
        cart.sort(key=lambda x: x["name"].lower())
        ordered.sort(key=lambda x: (-(x["at"] or 0), x["name"].lower()))
        return cart, ordered


# ---------- чтение приходной накладной ----------
# pypdf отдаёт таблицу Aynur по одной ячейке на строку («1», «Название…», «шт.», «30»),
# а другие просмотрщики — строкой целиком. Поэтому склеиваем всё в одну строку и
# ищем повторяющийся шаблон: «№  название  ед.изм.  кол-во».
UNIT_RE = r"(шт\.?|уп\.?|упак\.?|пар[аы]?|компл\.?|кг\.?|гр?\.?|л\.?|мл\.?|м\.?|набор)"
ROW_RE = re.compile(
    r"(?:^|\s)(\d{1,4})\s+(.+?)\s+" + UNIT_RE + r"\s+(\d+(?:[.,]\d+)?)(?=\s+\d{1,4}\s|\s*$)",
    re.I,
)


def parse_invoice_text(text):
    flat = re.sub(r"\s+", " ", text).strip()
    inv = {"no": None, "date": None, "supplier": None, "store": None, "lines": []}
    m = re.search(r"накладная\s*№\s*(\S+)\s+от\s+([\d.]+)", flat, re.I)
    if m:
        inv["no"], inv["date"] = m.group(1), m.group(2)
    m = re.search(r"Поставщик:\s*(.+?)\s+(?:Автор:|Покупатель:|Склад:)", flat)
    if m:
        inv["supplier"] = m.group(1).strip()
    m = re.search(r"Склад:\s*«([^»]+)»", flat) or re.search(r"Склад:\s*([^,]+)", flat)
    if m:
        inv["store"] = m.group(1).strip()

    hm = re.search(r"Наименование.*?Кол-?во", flat, re.I)
    if not hm:
        return inv
    body = flat[hm.end():]
    em = re.search(r"\s(Отпустил|Итого|Всего|Получил)\b", body)
    if em:
        body = body[:em.start()]
    body = body.strip()
    expected = 1
    for rm in ROW_RE.finditer(body):
        if int(rm.group(1)) != expected:
            continue
        expected += 1
        inv["lines"].append({
            "name": rm.group(2).strip(),
            "qty": float(rm.group(4).replace(",", ".")),
        })
    return inv


def parse_invoice_pdf(path):
    from pypdf import PdfReader
    text = "\n".join((p.extract_text() or "") for p in PdfReader(path).pages)
    return parse_invoice_text(text)


def resolve_names(inv, known_names):
    """В накладной может быть артикул, приклеенный к названию. Если точного
    совпадения нет — пробуем без последнего слова."""
    known = {match_key(n): n for n in known_names}
    for ln in inv["lines"]:
        if match_key(ln["name"]) in known:
            ln["name"] = known[match_key(ln["name"])]
            continue
        parts = ln["name"].rsplit(" ", 1)
        if len(parts) == 2 and match_key(parts[0]) in known:
            ln["name"] = known[match_key(parts[0])]
    return inv
