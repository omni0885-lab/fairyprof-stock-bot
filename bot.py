"""
FAIRYPROF — Telegram-бот для закупок (отдельный от бота доставки).

Что делает:
- Принимает два файла («остатки» и «Продажи по товарам», в любом порядке —
  определяет сам по колонкам), считает ABC, авто/свой мин. остаток,
  сезонность, баланс между Ош/Бишкек — и присылает список того, что нужно
  заказать прямо в этот чат.
- /settings — посмотреть/поменять параметры расчёта.
- /minstock Название; 15   — задать свой порог вручную (; 15 — число, ; off — отключить авто для этого товара).
- /recalc — пересчитать по последним загруженным файлам (например, после
  изменения настроек), без повторной загрузки файлов.
- Ежедневное напоминание в заданное время — прислать свежие файлы (пока нет
  прямой интеграции с Aynur API; как только она появится, это заменится на
  автоматический сбор без участия человека).

Это независимый бот — работает под своим токеном, в своём чате, на том же
сервере, что и FAIRYPROF Доставка, но никак с ним не связан и не трогает его
данные/логику.
"""
import json
import logging
import os
from datetime import time as dt_time

from telegram import Update, InputFile
from telegram.constants import ParseMode
from telegram.ext import (
    Application, CommandHandler, MessageHandler, ContextTypes, filters,
)

import calc

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("fairyprof-stock-bot")

HERE = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.path.join(HERE, "data")
os.makedirs(DATA_DIR, exist_ok=True)

BOT_TOKEN = os.environ.get("STOCK_BOT_TOKEN")
# Часовой пояс сервера может не совпадать с Бишкеком — при необходимости
# поправь REMINDER_HOUR (по UTC) в .env/переменных окружения.
REMINDER_HOUR_UTC = int(os.environ.get("STOCK_BOT_REMINDER_HOUR_UTC", "3"))  # 3 UTC = 9:00 Бишкек (UTC+6)

DEFAULT_SETTINGS = {"periodDays": 30, "targetDays": 30, "critDays": 7, "autoMinDays": 5, "useSeasonal": True}


def chat_dir(chat_id):
    d = os.path.join(DATA_DIR, str(chat_id))
    os.makedirs(d, exist_ok=True)
    return d


def load_json(path, default):
    if os.path.exists(path):
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    return default


def save_json(path, data):
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)


def get_settings(chat_id):
    return load_json(os.path.join(chat_dir(chat_id), "settings.json"), dict(DEFAULT_SETTINGS))


def get_min_overrides(chat_id):
    return load_json(os.path.join(chat_dir(chat_id), "minstock.json"), {})


# ---------- handlers ----------

async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "Привет! Это бот по закупкам FAIRYPROF (отдельно от бота доставки).\n\n"
        "Пришли мне два файла (в любом порядке, как экспортируешь из POS):\n"
        "1) общий остаток (каталог)\n"
        "2) «Продажи по товарам» за период\n\n"
        "Как только придут оба — посчитаю и пришлю, что нужно заказать.\n\n"
        "Команды:\n"
        "/settings — посмотреть и поменять параметры расчёта\n"
        "/recalc — пересчитать по уже загруженным файлам\n"
        "/minstock Название; 15 — задать свой мин. остаток на товар\n"
        "/minstock Название; off — отключить авто-порог для товара"
    )


async def cmd_settings(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id = update.effective_chat.id
    s = get_settings(chat_id)
    args = context.args
    if not args:
        await update.message.reply_text(
            "Текущие настройки:\n"
            f"period={s['periodDays']} (за сколько дней выгрузка продаж)\n"
            f"target={s['targetDays']} (на сколько дней вперёд закупаем)\n"
            f"crit={s['critDays']} (порог «критично мало», дней)\n"
            f"automin={s['autoMinDays']} (авто-мин. остаток, дней запаса)\n"
            f"season={'on' if s['useSeasonal'] else 'off'} (учитывать сезонность)\n\n"
            "Поменять: /settings period=14 target=20 crit=5 automin=5 season=on"
        )
        return
    for a in args:
        if "=" not in a:
            continue
        k, v = a.split("=", 1)
        if k == "period":
            s["periodDays"] = max(1, float(v))
        elif k == "target":
            s["targetDays"] = max(1, float(v))
        elif k == "crit":
            s["critDays"] = max(0, float(v))
        elif k == "automin":
            s["autoMinDays"] = max(0, float(v))
        elif k == "season":
            s["useSeasonal"] = v.lower() in ("on", "1", "true", "да")
    save_json(os.path.join(chat_dir(chat_id), "settings.json"), s)
    await update.message.reply_text("Готово, настройки обновлены. Если файлы уже загружены — набери /recalc.")


async def cmd_minstock(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id = update.effective_chat.id
    text = update.message.text.partition(" ")[2]
    if ";" not in text:
        await update.message.reply_text("Формат: /minstock Название товара; 15   (или ; off, чтобы отключить)")
        return
    name, _, value = text.rpartition(";")
    name = name.strip()
    value = value.strip().lower()
    overrides = get_min_overrides(chat_id)
    key = calc.norm_name(name)
    if value in ("off", "нет", "выкл"):
        overrides[key] = None
    else:
        try:
            overrides[key] = float(value)
        except ValueError:
            await update.message.reply_text("Не понял число. Пример: /minstock Клей Lovely Cleopatra 5 мл; 15")
            return
    save_json(os.path.join(chat_dir(chat_id), "minstock.json"), overrides)
    await update.message.reply_text(f"Готово: «{name}» → {overrides[key] if overrides[key] is not None else 'без порога'}. Набери /recalc, чтобы применить.")


async def handle_document(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id = update.effective_chat.id
    doc = update.message.document
    d = chat_dir(chat_id)
    local_path = os.path.join(d, doc.file_name)
    file = await doc.get_file()
    await file.download_to_drive(local_path)

    try:
        headers, _ = calc.read_rows(local_path)
    except Exception as e:
        await update.message.reply_text(f"Не смог прочитать файл «{doc.file_name}»: {e}")
        return

    kind = calc.detect_file_kind(headers)
    target_name = "stock.xlsx" if kind == "stock" else "sales.xlsx"
    os.replace(local_path, os.path.join(d, target_name))
    await update.message.reply_text(
        f"Принял «{doc.file_name}» как файл {'с остатками' if kind=='stock' else 'с продажами'}."
    )

    stock_path = os.path.join(d, "stock.xlsx")
    sales_path = os.path.join(d, "sales.xlsx")
    if os.path.exists(stock_path) and os.path.exists(sales_path):
        # Считаем, только если второй файл тоже свежий (прислан в ближайшие 15 мин),
        # иначе вчерашний файл продаж смешается с сегодняшними остатками.
        if abs(os.path.getmtime(stock_path) - os.path.getmtime(sales_path)) <= 15 * 60:
            await run_calc_and_reply(update, context, chat_id)
        else:
            other = "продажи" if kind == "stock" else "остатки"
            await update.message.reply_text(f"Жду свежий файл: {other}. (Или набери /recalc, чтобы посчитать со старым.)")


async def cmd_recalc(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id = update.effective_chat.id
    d = chat_dir(chat_id)
    stock_path = os.path.join(d, "stock.xlsx")
    sales_path = os.path.join(d, "sales.xlsx")
    if not (os.path.exists(stock_path) and os.path.exists(sales_path)):
        await update.message.reply_text("Пока не хватает файлов — пришли остатки и продажи.")
        return
    await run_calc_and_reply(update, context, chat_id)


def format_alerts(computed, branch_available, limit=40):
    needs = [r for r in computed if r["reorderQty"] > 0 or r["status"] in ("critical", "out") or r["belowMinStock"]]
    needs.sort(key=lambda r: (r["daysLeft"] if r["daysLeft"] != float("inf") else 1e9))

    lines = [f"Нужно обратить внимание: {len(needs)} товар(ов)\n"]
    for r in needs[:limit]:
        bits = [f"• {r['name']} [{r['abc']}]"]
        bits.append(f"остаток {calc_fmt(r['stock'])}")
        if r["reorderQty"] > 0:
            bits.append(f"заказать {calc_fmt(r['reorderQty'])}")
        if r["status"] == "out":
            bits.append("нет на складе")
        elif r["status"] == "critical":
            bits.append(f"критично (~{round(r['daysLeft'])} дн.)")
        if r["belowMinStock"]:
            bits.append(f"ниже {'авто-' if r['minStockAuto'] else ''}мин. остатка ({calc_fmt(r['minStock'])})")
        if branch_available and r.get("branchImbalance"):
            bits.append(f"⇄ перебрось {calc_fmt(r['transferQty'])} из {r['transferFrom']} в {r['transferTo']}")
        lines.append(" — ".join(bits))
    if len(needs) > limit:
        lines.append(f"\n…и ещё {len(needs)-limit} товар(ов), см. файл ниже.")
    return "\n".join(lines), needs


def chunk_text(text, limit=3500):
    """Telegram caps messages at 4096 chars — split on line breaks, staying under limit."""
    lines = text.split("\n")
    chunks, cur = [], ""
    for line in lines:
        if len(cur) + len(line) + 1 > limit:
            if cur:
                chunks.append(cur)
            cur = line
        else:
            cur = f"{cur}\n{line}" if cur else line
    if cur:
        chunks.append(cur)
    return chunks or [""]


def calc_fmt(n):
    return int(round(n)) if float(n).is_integer() else round(n, 2)


async def run_calc_and_reply(update: Update, context: ContextTypes.DEFAULT_TYPE, chat_id):
    d = chat_dir(chat_id)
    stock_path = os.path.join(d, "stock.xlsx")
    sales_path = os.path.join(d, "sales.xlsx")
    settings = get_settings(chat_id)
    overrides = get_min_overrides(chat_id)

    items, branch_available = calc.build_items_two_files(stock_path, sales_path)
    computed = calc.calculate(items, settings, overrides, branch_available)

    _, needs = format_alerts(computed, branch_available)
    if not needs:
        await context.bot.send_message(chat_id=chat_id, text="Всё в порядке — заказывать ничего не нужно.")
        return

    n_out = sum(1 for r in needs if r["status"] == "out")
    n_crit = sum(1 for r in needs if r["status"] == "critical")
    n_order = sum(1 for r in needs if r["reorderQty"] > 0)
    n_branch = sum(1 for r in needs if r.get("branchImbalance"))
    caption = (
        f"Готово. Требуют внимания: {len(needs)}\n"
        f"нет на складе: {n_out} · критично мало: {n_crit} · заказать: {n_order}"
        + (f" · перебросить: {n_branch}" if branch_available else "")
        + "\nОткрой файл или кинь его на сайт."
    )
    xlsx_path = os.path.join(d, "zakupka.xlsx")
    write_xlsx(xlsx_path, needs, branch_available, computed)
    await context.bot.send_document(chat_id=chat_id, document=open(xlsx_path, "rb"),
                                    filename="fairyprof_zakupka.xlsx", caption=caption)



STATUS_LABELS = {
    "out": "нет на складе", "critical": "критично мало", "reorder": "пора заказать",
    "ok": "ок", "dead": "не продаётся", "unknown": "нет в файле остатков",
}


def _sheet(ws, rows, branch_available):
    head = ["Товар", "ABC", "Остаток"]
    if branch_available:
        head += ["Ош", "Бишкек"]
    head += ["Продано", "Шт/день", "Хватит на дней", "Мин. остаток", "Сезонный коэфф.", "Заказать", "Ниже минимума"]
    if branch_available:
        head += ["Перебросить между филиалами"]
    head += ["Статус"]
    ws.append(head)
    for r in rows:
        row = [r["name"], r["abc"], calc_fmt(r["stock"])]
        if branch_available:
            row += [calc_fmt(r.get("stockOsh", 0)), calc_fmt(r.get("stockBishkek", 0))]
        row += [
            calc_fmt(r["sold"]), round(r["velocity"], 2),
            ("" if r["daysLeft"] == float("inf") else round(r["daysLeft"])),
            ("" if r["minStock"] is None else calc_fmt(r["minStock"])),
            round(r["seasonalMult"], 2), r["reorderQty"],
            ("да" if r["belowMinStock"] else ""),
        ]
        if branch_available:
            row.append(f"{calc_fmt(r['transferQty'])} шт: {r['transferFrom']} → {r['transferTo']}" if r.get("branchImbalance") else "")
        label = STATUS_LABELS.get(r["status"], r["status"])
        if r.get("velocitySource") == "history":
            label += " (скорость по истории)"
        row.append(label)
        ws.append(row)
    ws.column_dimensions["A"].width = 45


def write_xlsx(path, rows, branch_available, all_rows=None):
    """Лист «Закупка» — что требует внимания; лист «Все товары» — полный список
    (его читает сайт, чтобы работали вкладки «Топ продаж» / «Антитоп»)."""
    from openpyxl import Workbook
    wb = Workbook()
    ws = wb.active
    ws.title = "Закупка"
    _sheet(ws, rows, branch_available)
    if all_rows is not None:
        ws2 = wb.create_sheet("Все товары")
        _sheet(ws2, sorted(all_rows, key=lambda r: r["name"].lower()), branch_available)
    wb.save(path)


async def daily_reminder(context: ContextTypes.DEFAULT_TYPE):
    for chat_dir_name in os.listdir(DATA_DIR):
        try:
            chat_id = int(chat_dir_name)
        except ValueError:
            continue
        try:
            await context.bot.send_message(
                chat_id=chat_id,
                text="Доброе утро! Пришли сегодняшние остатки и продажи — пересчитаю, что нужно заказать.",
            )
        except Exception as e:
            log.warning("couldn't message chat %s: %s", chat_id, e)


def main():
    if not BOT_TOKEN:
        raise SystemExit("Укажи токен бота в переменной окружения STOCK_BOT_TOKEN")

    app = Application.builder().token(BOT_TOKEN).build()
    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CommandHandler("settings", cmd_settings))
    app.add_handler(CommandHandler("minstock", cmd_minstock))
    app.add_handler(CommandHandler("recalc", cmd_recalc))
    app.add_handler(MessageHandler(filters.Document.ALL, handle_document))

    app.job_queue.run_daily(daily_reminder, time=dt_time(hour=REMINDER_HOUR_UTC, minute=0))

    log.info("FAIRYPROF stock bot starting...")
    app.run_polling()


if __name__ == "__main__":
    main()
