"""Owner dashboard. The read token can look; only the admin token can act."""
import asyncio
import hmac
import pathlib

from aiohttp import web

from .engine import Refused
from .sync import on_card_moved, webhook_ok

PAGE = pathlib.Path(__file__).with_name("dashboard.html")


def make_app(engine, read_token, admin_token, trello_secret="", callback_url="", banner=lambda: ""):
    def level(request):
        t = request.headers.get("Authorization", "").removeprefix("Bearer ") or request.cookies.get("t", "") or request.query.get("t", "")
        if hmac.compare_digest(t.encode(), admin_token.encode()):
            return "admin"
        return "read" if hmac.compare_digest(t.encode(), read_token.encode()) else None

    async def page(request):
        if not level(request):
            raise web.HTTPUnauthorized(text="Open the dashboard with your link.")
        res = web.Response(text=PAGE.read_text(encoding="utf-8"), content_type="text/html")
        if request.query.get("t"):
            res.set_cookie("t", request.query["t"], httponly=True, samesite="Strict")
        return res

    async def state(request):
        lv = level(request)
        if not lv:
            raise web.HTTPUnauthorized()
        return web.json_response({"level": lv, "projects": engine.board(), "log": engine.history(), "exceptions": engine.exceptions(),
                                  "chars": engine.spend_used(), "cap": engine.cap, "banner": banner()})

    async def act(request):
        if level(request) != "admin":
            raise web.HTTPForbidden(text="This link is read-only.")
        b = await request.json()
        owner = engine.db.execute("SELECT user FROM member WHERE role='owner'").fetchone()["user"]
        fn = {"approve_title": lambda: engine.approve_title(owner, b["id"], b["version"]),
              "approve": lambda: engine.owner_approve(owner, b["id"], b["version"], b["package"]),
              "back": lambda: engine.owner_send_back(owner, b["id"], b["version"], b.get("note", "")),
              "posted": lambda: engine.mark_posted(owner, b["id"], b["version"])}.get(b.get("action"))
        if not fn:
            raise web.HTTPBadRequest()
        try:
            return web.json_response({"ok": True, "project": await asyncio.to_thread(fn)})
        except Refused as r:
            return web.json_response({"ok": False, "why": str(r)}, status=409)

    async def trello(request):
        body = await request.read()
        if not trello_secret or not webhook_ok(trello_secret, callback_url, body, request.headers.get("X-Trello-Webhook")):
            raise web.HTTPForbidden()
        data = (await request.json()).get("action", {}).get("data", {})
        desc = data.get("card", {}).get("desc", "")
        if desc.startswith("project:"):
            on_card_moved(engine, int(desc.split(":")[1].split()[0]))
        return web.Response(text="ok")

    async def hello(request):                                     # Trello checks the address with HEAD before it sends anything
        return web.Response()

    app = web.Application()
    app.add_routes([web.get("/", page), web.get("/api/state", state), web.post("/api/act", act), web.post("/trello", trello), web.head("/trello", hello)])
    return app
