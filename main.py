"""Starts the bot, the Trello sync, the dashboard and the backups. Settings: copy settings.example to settings.local."""
import asyncio
import os
import pathlib
import time
import urllib.request

import aiohttp
from aiohttp import web
from dotenv import load_dotenv

from pipeline.dashboard import make_app
from pipeline.discord_app import Bot
from pipeline.engine import Engine
from pipeline.sync import Trello
from pipeline.voice import elevenlabs


async def backups(engine, folder, hours=6, keep=28):
    folder = pathlib.Path(folder)
    folder.mkdir(parents=True, exist_ok=True)
    while True:
        await asyncio.to_thread(engine.backup, folder / time.strftime("pipeline-%Y%m%d-%H%M.db"))
        for old in sorted(folder.glob("pipeline-*.db"))[:-keep]:
            old.unlink()
        await asyncio.sleep(hours * 3600)


async def main():
    load_dotenv("settings.local")
    cfg = os.environ
    media = pathlib.Path(cfg.get("MEDIA_DIR", "media"))
    media.mkdir(exist_ok=True)
    engine = Engine(cfg.get("DB_PATH", "pipeline.db"), voice=elevenlabs(cfg["ELEVENLABS_KEY"], cfg["ELEVENLABS_VOICE"], media),
                    monthly_char_cap=int(cfg.get("VOICE_MONTHLY_CHARS", "100000")))
    panels = {}
    for role in ("owner", "manager", "video_manager", "clip_finder", "script_writer", "video_editor", "thumbnail_designer"):
        for user in filter(None, cfg.get(role.upper() + "_IDS", "").replace(" ", "").split(",")):
            engine.add_member(user, role)
        channel = cfg.get(role.upper() + "_CHANNEL")
        if channel:
            engine.set_channel(role, channel)
            if role in ("owner", "manager", "video_manager"):
                panels[role] = int(channel)

    def script_text(pid):
        row = engine.db.execute("SELECT file FROM work WHERE project=? AND stage='scripts'", (pid,)).fetchone()
        with urllib.request.urlopen(row["file"], timeout=30) as r:
            return r.read().decode("utf-8")

    async with aiohttp.ClientSession() as http:
        trello = Trello(http, cfg["TRELLO_KEY"], cfg["TRELLO_TOKEN"], cfg["TRELLO_BOARD"])
        app = make_app(engine, cfg["READ_TOKEN"], cfg["ADMIN_TOKEN"], cfg.get("TRELLO_SECRET", ""), cfg.get("TRELLO_CALLBACK", ""))
        runner = web.AppRunner(app)
        await runner.setup()
        await web.TCPSite(runner, "0.0.0.0", int(cfg.get("PORT", "8080"))).start()
        async with Bot(engine, panels, trello, script_text) as bot:
            await asyncio.gather(bot.start(cfg["DISCORD_TOKEN"]), backups(engine, cfg.get("BACKUP_DIR", "backups")))


if __name__ == "__main__":
    asyncio.run(main())
