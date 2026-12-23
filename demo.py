"""Runs a whole project through the pipeline with stand-ins for Discord, Trello and ElevenLabs, and shows it on the
real dashboard. No accounts or keys needed:  python demo.py   then open the link it prints."""
import asyncio
import os
import sys
import tempfile

from aiohttp import web

from pipeline.dashboard import make_app
from pipeline.engine import Engine, Refused
from pipeline.sync import drain, on_card_moved

STEP = float(os.environ.get("STEP", "3"))
say = {"t": ""}


async def main():
    e = Engine(os.path.join(tempfile.mkdtemp(), "demo.db"), voice=lambda text: "voice-7f3a.mp3")
    for user, role in [("Owner", "owner"), ("Manager", "manager"), ("Video manager", "video_manager"), ("Finder A", "clip_finder"),
                       ("Finder B", "clip_finder"), ("Writer", "script_writer"), ("Editor", "video_editor"), ("Designer", "thumbnail_designer")]:
        e.add_member(user, role)
    run = web.AppRunner(make_app(e, "look", "act", banner=lambda: say["t"]))
    await run.setup()
    port = int(os.environ.get("PORT", "8099"))
    await web.TCPSite(run, "127.0.0.1", port).start()
    print(f"http://127.0.0.1:{port}/?t=act", flush=True)
    trello = {}

    async def to_trello(pid, p):
        trello[pid] = p["stage"]

    async def step(text, fn=None, hold=1.0):
        say["t"], out = text, None
        if fn:
            try:
                out = fn()
            except Refused as r:
                say["t"] = f"{text}  Refused: {r}"
        await drain(e, "trello", to_trello)
        await asyncio.sleep(STEP * hold)
        return out

    def background(title, with_clips):
        q = e.add_title("Owner", title)
        q = e.approve_title("Owner", q["id"], q["version"])
        if with_clips:
            e.assign("Manager", q["id"], q["version"], ["Finder A", "Finder B"])
            e.submit("Finder A", q["id"], "clips.zip", title.encode())

    say["t"] = "Demo run: Discord, Trello and ElevenLabs are stand-ins, everything else is the real code"
    await asyncio.sleep(STEP * 1.5)
    p = await step("1. Owner adds a title", lambda: e.add_title("Owner", "The $1 Hotel Night"))
    background("48 Hours Offline", True)
    background("Trading a Pen Up to a Car", False)
    i = p["id"]
    p = await step("Owner approves it", lambda: e.approve_title("Owner", i, p["version"]))
    p = await step("2. Manager assigns two clip finders", lambda: e.assign("Manager", i, p["version"], ["Finder A", "Finder B"]))
    await step("Finder A submits", lambda: e.submit("Finder A", i, "a.zip", b"a"))
    await step("Finder A clicks submit again.", lambda: e.submit("Finder A", i, "a.zip", b"a"), 1.2)
    p = await step("Finder B submits. The set is complete, so it goes to the manager", lambda: e.submit("Finder B", i, "b.zip", b"b"))
    p = await step("3. Manager marks the clips 100% ready", lambda: e.manager_ready("Manager", i, p["version"]))
    old = p
    p = await step("Owner sends them back with a note", lambda: e.owner_send_back("Owner", i, p["version"], "Clip 2 is blurry"))
    p = await step("Manager reopens only clip 2. Finder A is not disturbed", lambda: e.manager_send_back("Manager", i, p["version"], "Re-export clip 2", [2]), 1.2)
    p = await step("Finder B sends version 2", lambda: e.submit("Finder B", i, "b2.zip", b"b2"))
    p = await step("Manager confirms it is ready again", lambda: e.manager_ready("Manager", i, p["version"]))
    await step("Owner taps Approve on the OLD message.", lambda: e.owner_approve("Owner", i, old["version"], old["package"]), 1.4)
    p = await step("Owner approves the current files", lambda: e.owner_approve("Owner", i, p["version"], p["package"]))
    t = "4. Script: assigned, written, checked by the manager"
    p = await step(t, lambda: e.assign("Owner", i, p["version"], ["Writer"]), .7)
    p = await step(t, lambda: e.submit("Writer", i, "script.txt", b"s"), .7)
    p = await step(t, lambda: e.manager_ready("Manager", i, p["version"]), .7)
    p = await step("Owner approves that exact script. Nothing is generated or billed yet", lambda: e.owner_approve("Owner", i, p["version"], p["package"]), 1.3)
    v = p
    p = await step("5. Owner clicks Get Voiceover", lambda: e.get_voiceover("Owner", i, v["version"], "x" * 6400))
    await step("A second click on Get Voiceover.", lambda: e.get_voiceover("Owner", i, v["version"], "x" * 6400), 1.4)
    trello[i] = "publish"
    await step("Someone drags the Trello card to the wrong list. It is put back where it belongs", lambda: on_card_moved(e, i), 1.3)
    assert trello[i] == "edit"
    t = "6. Edit: assigned, delivered, confirmed by the video manager"
    p = await step(t, lambda: e.assign("Video manager", i, p["version"], ["Editor"]), .7)
    p = await step(t, lambda: e.submit("Editor", i, "cut.mp4", b"c"), .7)
    p = await step(t, lambda: e.manager_ready("Video manager", i, p["version"]), .7)
    p = await step("Owner approves the edit", lambda: e.owner_approve("Owner", i, p["version"], p["package"]))
    p = await step("7. Owner picks 2 thumbnails. The queue assigns the designer by itself", lambda: e.pick_thumbnails("Owner", i, p["version"], 2), 1.2)
    await step("Designer delivers the set", lambda: e.submit("Designer", i, "t1.png", b"1"), .6)
    p = await step("Designer delivers the set", lambda: e.submit("Designer", i, "t2.png", b"2"), .8)
    p = await step("Owner approves the set. 8. Ready for the Owner to post", lambda: e.owner_approve("Owner", i, p["version"], p["package"]), 1.3)
    await step("Posted", lambda: e.mark_posted("Owner", i, p["version"]), 1.0)
    print("finished", flush=True)
    if "--stay" in sys.argv:
        await asyncio.Event().wait()
    await asyncio.sleep(2)
    await run.cleanup()


if __name__ == "__main__":
    asyncio.run(main())
