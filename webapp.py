"""
Мини-приложение бота закупок: маленький веб-сервер внутри того же процесса,
что и бот. Слушает только 127.0.0.1 — наружу его выпускает Caddy по https
(адрес задаётся в STOCK_BOT_WEBAPP_URL, например https://zakup.fairyprof.kg/).

Доступ — только из Telegram: каждая просьба несёт initData, подписанную
токеном бота; проверяем подпись и что пользователь в списке разрешённых.
"""
import hashlib
import hmac
import json
import logging
import os
import time
from urllib.parse import parse_qsl

from aiohttp import web

import orders as orders_mod

log = logging.getLogger("fairyprof-stock-bot.webapp")
HERE = os.path.dirname(os.path.abspath(__file__))


def check_init_data(init_data, bot_token, max_age=7 * 24 * 3600):
    """Проверка подписи Telegram WebApp initData. Возвращает user dict или None."""
    if not init_data:
        return None
    pairs = dict(parse_qsl(init_data, keep_blank_values=True))
    their_hash = pairs.pop("hash", None)
    if not their_hash:
        return None
    check_string = "\n".join(f"{k}={v}" for k, v in sorted(pairs.items()))
    secret = hmac.new(b"WebAppData", bot_token.encode(), hashlib.sha256).digest()
    ours = hmac.new(secret, check_string.encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(ours, their_hash):
        return None
    if time.time() - int(pairs.get("auth_date", "0")) > max_age:
        return None
    try:
        return json.loads(pairs.get("user", "{}"))
    except ValueError:
        return None


class WebApp:
    def __init__(self, bot_token, data_dir, book, on_order_sent):
        self.bot_token = bot_token
        self.data_dir = data_dir
        self.book = book
        self.on_order_sent = on_order_sent  # async (user_id, order) -> None
        allowed = os.environ.get("STOCK_BOT_ALLOWED", "").replace(" ", "")
        self.allowed = {int(x) for x in allowed.split(",") if x.strip().lstrip("-").isdigit()}
        self.app = web.Application(middlewares=[self._auth])
        self.app.add_routes([
            web.get("/", self.page),
            web.get("/api/state", self.state),
            web.post("/api/cart/add", self.cart_add),
            web.post("/api/cart/set", self.cart_set),
            web.post("/api/ordered/set", self.ordered_set),
            web.post("/api/order", self.order),
        ])
        self.runner = None

    # ---------- доступ ----------
    def _user_allowed(self, uid):
        if self.allowed:
            return uid in self.allowed
        # если список не задан — пускаем тех, кто уже присылал боту выгрузки
        return os.path.exists(os.path.join(self.data_dir, str(uid), "stock.xlsx"))

    @web.middleware
    async def _auth(self, request, handler):
        if not request.path.startswith("/api/"):
            return await handler(request)
        user = check_init_data(request.headers.get("X-Init-Data", ""), self.bot_token)
        if not user:
            return web.json_response({"error": "Открой приложение из Telegram-бота."}, status=401)
        if not self._user_allowed(int(user.get("id", 0))):
            return web.json_response({"error": "Нет доступа. Попроси добавить тебя в список."}, status=403)
        request["user"] = user
        return await handler(request)

    # ---------- данные ----------
    def _last(self):
        p = os.path.join(self.data_dir, orders_mod.SHARED_DIR_NAME, "last.json")
        if not os.path.exists(p):
            return None
        with open(p, encoding="utf-8") as f:
            return json.load(f)

    async def page(self, request):
        return web.FileResponse(os.path.join(HERE, "miniapp.html"),
                                headers={"Cache-Control": "no-cache"})

    async def state(self, request):
        last = self._last()
        cart, ordered = self.book.lists()
        if not last:
            return web.json_response({"rows": [], "cart": cart, "ordered": ordered, "at": None, "branch": False})
        rows = self.book.annotate(last["rows"])
        return web.json_response({
            "rows": rows, "cart": cart, "ordered": ordered,
            "at": last["at"], "branch": last.get("branch", False),
        })

    async def cart_add(self, request):
        body = await request.json()
        n = self.book.add_to_cart(body.get("items", []))
        return web.json_response({"ok": True, "added": n})

    async def cart_set(self, request):
        body = await request.json()
        self.book.set_cart(body["name"], body.get("qty", 0))
        return web.json_response({"ok": True})

    async def ordered_set(self, request):
        body = await request.json()
        self.book.set_ordered(body["name"], body.get("qty", 0))
        return web.json_response({"ok": True})

    async def order(self, request):
        body = await request.json()
        order = self.book.mark_ordered(body.get("names") or None)
        if not order:
            return web.json_response({"ok": False, "error": "Корзина пустая."})
        try:
            await self.on_order_sent(int(request["user"]["id"]), order)
        except Exception as e:  # файл в чат — не главное, заказ уже записан
            log.warning("couldn't send order file: %s", e)
        return web.json_response({"ok": True, "no": order["no"], "lines": len(order["lines"])})

    # ---------- запуск ----------
    async def start(self, host="127.0.0.1", port=8090):
        self.runner = web.AppRunner(self.app)
        await self.runner.setup()
        await web.TCPSite(self.runner, host, port).start()
        log.info("mini app listening on %s:%s", host, port)

    async def stop(self):
        if self.runner:
            await self.runner.cleanup()
