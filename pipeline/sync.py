"""Outbox worker and Trello client. SQLite decides, Trello mirrors."""
import base64
import hashlib
import hmac
import json

MAX_TRIES = 6


async def drain(engine, target, send):
    """Send every due item. Failures back off 2, 4, 8... seconds, then surface on the dashboard as an exception."""
    now, sent = engine.clock(), 0
    rows = engine.db.execute("SELECT * FROM outbox WHERE target=? AND status='pending' AND next_at<=? ORDER BY id", (target, now)).fetchall()
    for r in rows:
        try:
            await send(r["project"], json.loads(r["payload"]))
            engine.db.execute("UPDATE outbox SET status='sent' WHERE id=?", (r["id"],))
            sent += 1
        except Exception as e:
            tries = r["tries"] + 1
            engine.db.execute("UPDATE outbox SET tries=?, next_at=?, status=?, error=? WHERE id=?",
                              (tries, now + 2 ** tries, "dead" if tries >= MAX_TRIES else "pending", str(e)[:200], r["id"]))
    return sent


def webhook_ok(secret, callback_url, body: bytes, header):
    """Trello signs base64(HMAC-SHA1(secret, body + callbackURL)). Anything else is dropped."""
    good = base64.b64encode(hmac.new(secret.encode(), body + callback_url.encode(), hashlib.sha1).digest()).decode()
    return hmac.compare_digest(good, header or "")


def on_card_moved(engine, project_id):
    """A card dragged by hand never changes a stage: the card is queued to go back where SQLite says it belongs."""
    p = engine.db.execute("SELECT * FROM project WHERE id=?", (project_id,)).fetchone()
    if p:
        with engine.lock:
            engine._queue(p)


class Trello:
    def __init__(self, session, key, token, board):
        self.s, self.auth, self.board, self.lists, self.cards = session, {"key": key, "token": token}, board, {}, {}

    async def _call(self, method, path, **params):
        async with self.s.request(method, "https://api.trello.com/1" + path, params={**self.auth, **params}, timeout=20) as r:
            r.raise_for_status()
            return await r.json()

    async def load(self):
        self.lists = {x["name"].lower(): x["id"] for x in await self._call("GET", f"/boards/{self.board}/lists")}
        for c in await self._call("GET", f"/boards/{self.board}/cards"):
            if c["desc"].startswith("project:"):
                self.cards[int(c["desc"].split(":")[1].split()[0])] = c["id"]

    async def send(self, pid, p):
        if not self.lists:
            await self.load()
        params = {"idList": self.lists[p["stage"]], "name": f"{p['title']} [{p['state'].replace('_', ' ')}]"}
        if pid in self.cards:
            await self._call("PUT", f"/cards/{self.cards[pid]}", **params)
        else:
            self.cards[pid] = (await self._call("POST", "/cards", desc=f"project:{pid}", **params))["id"]
