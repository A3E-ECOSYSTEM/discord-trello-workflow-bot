import asyncio
import base64
import hashlib
import hmac
import sqlite3
import threading

import pytest
from aiohttp.test_utils import TestClient, TestServer

from pipeline.dashboard import make_app
from pipeline.discord_app import Act, buttons_for, panel
from pipeline.engine import Engine, Refused, verify_backup
from pipeline.sync import MAX_TRIES, drain, webhook_ok


class Voice:
    def __init__(self):
        self.calls, self.fail = 0, False

    def __call__(self, text):
        self.calls += 1
        if self.fail:
            raise RuntimeError("voice service unavailable")
        return "voice.mp3"


@pytest.fixture
def e(tmp_path):
    x = Engine(tmp_path / "p.db", voice=Voice())
    x.add_member("olive", "owner")
    x.add_member("max", "manager")
    x.add_member("vera", "video_manager")
    for u, r in [("cam", "clip_finder"), ("cleo", "clip_finder"), ("sam", "script_writer"), ("ed", "video_editor"),
                 ("tia", "thumbnail_designer"), ("tom", "thumbnail_designer")]:
        x.add_member(u, r)
    return x


def at_manager_review(e, title="Title"):
    p = e.add_title("olive", title)
    p = e.approve_title("olive", p["id"], p["version"])
    e.assign("max", p["id"], p["version"], ["cam", "cleo"])
    e.submit("cam", p["id"], "a.zip", b"a" + title.encode())
    return e.submit("cleo", p["id"], "b.zip", b"b" + title.encode())


def at_voiceover(e, title="Title"):
    p = at_manager_review(e, title)
    p = e.manager_ready("max", p["id"], p["version"])
    p = e.owner_approve("olive", p["id"], p["version"], p["package"])
    p = e.assign("olive", p["id"], p["version"], ["sam"])
    p = e.submit("sam", p["id"], "script.txt", b"words")
    p = e.manager_ready("max", p["id"], p["version"])
    return e.owner_approve("olive", p["id"], p["version"], p["package"])


def edited(e, p):
    p = e.assign("vera", p["id"], p["version"], ["ed"])
    p = e.submit("ed", p["id"], "cut.mp4", b"cut")
    p = e.manager_ready("vera", p["id"], p["version"])
    return e.owner_approve("olive", p["id"], p["version"], p["package"])


def click_together(n, fn):
    """n threads released at the same instant. Returns (accepted, refused); any other error fails the test."""
    gate, ok, no, bad = threading.Barrier(n), [], [], []

    def go(i):
        gate.wait()
        try:
            ok.append(fn(i))
        except Refused as r:
            no.append(r)
        except Exception as x:
            bad.append(x)
    ts = [threading.Thread(target=go, args=(i,)) for i in range(n)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert not bad, bad
    return ok, no


def test_whole_pipeline(e):
    p = at_voiceover(e)
    p = edited(e, e.get_voiceover("olive", p["id"], p["version"], "words"))
    p = e.pick_thumbnails("olive", p["id"], p["version"], 2)
    who = e.board()[0]["work"][0]["user"]
    e.submit(who, p["id"], "t1.png", b"1")
    p = e.submit(who, p["id"], "t2.png", b"2")
    p = e.owner_approve("olive", p["id"], p["version"], p["package"])
    assert e.mark_posted("olive", p["id"], p["version"])["stage"] == "done"


@pytest.mark.parametrize("who", ["cam", "max", "vera", "sam", "nobody"])
def test_only_owner_approves(e, who):
    p = at_manager_review(e)
    p = e.manager_ready("max", p["id"], p["version"])
    with pytest.raises(Refused):
        e.owner_approve(who, p["id"], p["version"], p["package"])


def test_role_gates(e):
    p = at_manager_review(e)
    for who in ("olive", "vera", "cam"):        # the Owner cannot skip the manager; the video manager has no say on clips
        with pytest.raises(Refused):
            e.manager_ready(who, p["id"], p["version"])
    with pytest.raises(Refused):
        e.add_title("max", "x")


def test_channel_gate(e):
    e.set_channel("manager", 10)
    p = at_manager_review(e)
    with pytest.raises(Refused):
        e.manager_ready("max", p["id"], p["version"], channel=99)
    assert e.manager_ready("max", p["id"], p["version"], channel=10)["state"] == "owner_review"


def test_only_assigned_people_submit(e):
    p = e.add_title("olive", "T")
    p = e.approve_title("olive", p["id"], p["version"])
    with pytest.raises(Refused):
        e.assign("max", p["id"], p["version"], ["cam", "cam"])
    e.assign("max", p["id"], p["version"], ["cam", "cleo"])
    with pytest.raises(Refused):
        e.submit("sam", p["id"], "x", b"x")


def test_two_finders_submit_at_the_same_instant(e):
    for n in range(25):
        p = e.add_title("olive", f"T{n}")
        p = e.approve_title("olive", p["id"], p["version"])
        e.assign("max", p["id"], p["version"], ["cam", "cleo"])
        ok, no = click_together(2, lambda i: e.submit(["cam", "cleo"][i], p["id"], "f", str(i).encode()))
        assert len(ok) == 2 and e.project(p["id"])["state"] == "manager_review"


def test_ten_clicks_on_one_button_act_once(e):
    p = at_manager_review(e)
    p = e.manager_ready("max", p["id"], p["version"])
    ok, no = click_together(10, lambda i: e.owner_approve("olive", p["id"], p["version"], p["package"]))
    assert (len(ok), len(no)) == (1, 9)


def test_send_back_loops_and_stale_approval(e):
    p = at_manager_review(e)
    shown = e.manager_ready("max", p["id"], p["version"])
    p = e.owner_send_back("olive", p["id"], shown["version"], "clip 2 is blurry")
    assert p["state"] == "manager_review" and "blurry" in p["note"]
    e.manager_send_back("max", p["id"], p["version"], "re-export clip 2", slots=[2])
    with pytest.raises(Refused):
        e.submit("cam", p["id"], "a2", b"a2")                                    # slot 1 stays closed
    p = e.submit("cleo", p["id"], "b2.zip", b"sharper")
    p = e.manager_ready("max", p["id"], p["version"])
    with pytest.raises(Refused):
        e.owner_approve("olive", p["id"], shown["version"], shown["package"])    # the old button
    with pytest.raises(Refused):
        e.owner_approve("olive", p["id"], p["version"], shown["package"])        # the new card, the old files
    assert e.owner_approve("olive", p["id"], p["version"], p["package"])["stage"] == "scripts"


def test_manager_authored_script(e):
    p = at_manager_review(e)
    p = e.manager_ready("max", p["id"], p["version"])
    p = e.owner_approve("olive", p["id"], p["version"], p["package"])
    with pytest.raises(Refused):
        e.assign("max", p["id"], p["version"], ["max"])
    e.assign("max", p["id"], p["version"], ["max"], manager_authored=True)
    assert e.submit("max", p["id"], "s", b"s")["state"] == "manager_review"
    assert e.board()[0]["work"][0]["manager_authored"] == 1


def test_voiceover_is_owner_only_and_charged_once(e):
    p = at_voiceover(e)
    assert e.voice.calls == 0                                                    # approving a script never spends
    with pytest.raises(Refused):
        e.get_voiceover("max", p["id"], p["version"], "words")
    ok, no = click_together(8, lambda i: e.get_voiceover("olive", p["id"], p["version"], "words"))
    assert len(ok) == 1 and e.voice.calls == 1 and ok[0]["stage"] == "edit"


def test_voiceover_failure_waits_for_a_new_click_and_cap_holds(e):
    p = at_voiceover(e)
    e.voice.fail = True
    p = e.get_voiceover("olive", p["id"], p["version"], "words")
    assert p["state"] == "owner_action" and e.voice.calls == 1 and e.spend_used() == 0
    e.voice.fail, e.cap = False, 3
    with pytest.raises(Refused):
        e.get_voiceover("olive", p["id"], p["version"], "words")
    e.cap = 1000
    assert e.get_voiceover("olive", p["id"], p["version"], "words")["stage"] == "edit"


def test_manual_audio_spends_nothing(e):
    p = at_voiceover(e)
    assert e.attach_audio("olive", p["id"], p["version"], "mine.mp3")["stage"] == "edit" and e.voice.calls == 0


def test_thumbnail_queue_balances_itself(e):
    seen = []
    for n in range(2):
        p = at_voiceover(e, f"T{n}")
        p = edited(e, e.attach_audio("olive", p["id"], p["version"], "a"))
        e.pick_thumbnails("olive", p["id"], p["version"], 3)
        seen.append(e.board()[n]["work"][0]["user"])
    assert sorted(seen) == ["tia", "tom"]


def test_outbox_retries_then_reports(e):
    clock, calls = [1000.0], []
    e.clock = lambda: clock[0]
    e.add_title("olive", "T")

    async def down(pid, p):
        calls.append(1)
        raise RuntimeError("503")

    async def up(pid, p):
        calls.append(p["stage"])
    asyncio.run(drain(e, "trello", down))
    asyncio.run(drain(e, "trello", down))                                        # not due yet
    assert len(calls) == 1
    clock[0] += 3
    assert asyncio.run(drain(e, "trello", up)) == 1 and calls[-1] == "titles"
    e.add_title("olive", "T2")
    for _ in range(MAX_TRIES):
        clock[0] += 1000
        asyncio.run(drain(e, "trello", down))
    assert "stopped after" in e.exceptions()[0]["what"]


def test_restart_keeps_everything(e):
    p = at_manager_review(e)
    again = Engine(e.path, voice=e.voice)
    assert again.project(p["id"]) == p
    assert again.manager_ready("max", p["id"], p["version"])["state"] == "owner_review"


def test_backup_restores(e, tmp_path):
    p = at_manager_review(e)
    counts = e.backup(tmp_path / "copy.db")
    assert counts["project"] == 1 and counts["work"] == 2
    e.manager_ready("max", p["id"], p["version"])
    assert Engine(tmp_path / "copy.db").project(p["id"])["state"] == "manager_review"
    (tmp_path / "bad.db").write_bytes(b"not a database, only bytes that pretend to be one" * 40)
    with pytest.raises(sqlite3.DatabaseError):
        verify_backup(tmp_path / "bad.db")


def test_five_times_volume(e):
    """50 projects from title to thumbnails, 8 at a time."""
    ids, lock = list(range(50)), threading.Lock()

    def worker(_):
        while True:
            with lock:
                if not ids:
                    return
                n = ids.pop()
            p = at_voiceover(e, f"V{n}")
            edited(e, e.get_voiceover("olive", p["id"], p["version"], "words"))
    ok, no = click_together(8, worker)
    assert not no and len(e.board()) == 50 and {p["stage"] for p in e.board()} == {"thumbnails"} and e.voice.calls == 50


def test_webhook_signature():
    body, url = b'{"action":1}', "https://x.test/trello"
    good = base64.b64encode(hmac.new(b"s", body + url.encode(), hashlib.sha1).digest()).decode()
    assert webhook_ok("s", url, body, good)
    assert not webhook_ok("s", url, body + b" ", good) and not webhook_ok("s", url, body, None)


def test_dashboard_tokens_and_webhook(e):
    async def run():
        p = e.add_title("olive", "T")
        async with TestClient(TestServer(make_app(e, "look", "act", "s", "https://x.test/trello"))) as c:
            b = {"id": p["id"], "version": 1, "action": "approve_title"}
            assert (await c.get("/api/state")).status == 401
            assert (await c.post("/api/act", json=b, headers={"Authorization": "Bearer look"})).status == 403
            assert (await c.post("/api/act", json=b, headers={"Authorization": "Bearer act"})).status == 200
            assert (await c.post("/api/act", json=b, headers={"Authorization": "Bearer act"})).status == 409
            assert (await c.post("/trello", data=b"{}")).status == 403
            assert (await c.head("/trello")).status == 200
    asyncio.run(run())


def test_discord_panels_show_the_right_buttons(e):
    async def run():
        p = at_manager_review(e)
        assert buttons_for(p, "manager") == ["ready", "back"] and buttons_for(p, "owner") == [] and buttons_for(p, "video_manager") == []
        text, view = panel(e, "manager")
        assert "Title" in text and len(view.children) == 2
        cid = view.children[0].custom_id
        m = Act.__discord_ui_compiled_template__.fullmatch(cid)
        assert m and int(m["ver"]) == p["version"] and len(cid) <= 100
    asyncio.run(run())
