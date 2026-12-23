"""Production pipeline state machine. SQLite is the single source of truth.

Every action runs in one BEGIN IMMEDIATE transaction that checks role, channel, assignment, stage and
version before it writes. Trello and Discord updates go to an outbox in that same transaction, so a
crash or an API outage can delay a card but never lose or repeat a decision.
"""
import hashlib
import json
import sqlite3
import threading
import time

STAGES = ["titles", "clips", "scripts", "voiceover", "edit", "thumbnails", "publish", "done"]
SLOTS = {"clips": 2, "scripts": 1, "edit": 1}                      # workers per stage
WORKER = {"clips": "clip_finder", "scripts": "script_writer", "edit": "video_editor", "thumbnails": "thumbnail_designer"}
REVIEWER = {"clips": "manager", "scripts": "manager", "edit": "video_manager"}

SCHEMA = """
CREATE TABLE IF NOT EXISTS member(user TEXT, role TEXT, PRIMARY KEY(user, role));
CREATE TABLE IF NOT EXISTS channel(role TEXT PRIMARY KEY, channel TEXT);
CREATE TABLE IF NOT EXISTS project(id INTEGER PRIMARY KEY, title TEXT, stage TEXT, state TEXT,
  version INTEGER DEFAULT 1, qty INTEGER DEFAULT 0, note TEXT DEFAULT '', package TEXT DEFAULT '', script TEXT DEFAULT '',
  updated REAL);
CREATE TABLE IF NOT EXISTS work(project INTEGER, stage TEXT, slot INTEGER, user TEXT, manager_authored INTEGER DEFAULT 0,
  file TEXT, sha TEXT, revision INTEGER DEFAULT 0, PRIMARY KEY(project, stage, slot));
CREATE TABLE IF NOT EXISTS log(id INTEGER PRIMARY KEY, at REAL, project INTEGER, actor TEXT, action TEXT, version INTEGER,
  stage TEXT, state TEXT, detail TEXT);
CREATE TABLE IF NOT EXISTS outbox(id INTEGER PRIMARY KEY, target TEXT, project INTEGER, payload TEXT, tries INTEGER DEFAULT 0,
  next_at REAL DEFAULT 0, status TEXT DEFAULT 'pending', error TEXT DEFAULT '');
CREATE TABLE IF NOT EXISTS spend(project INTEGER, script TEXT, chars INTEGER, status TEXT, at REAL, audio TEXT DEFAULT '',
  PRIMARY KEY(project, script));
"""


class Refused(Exception):
    """The action was not allowed. The message is safe to show to the person who clicked."""


class Rows(list):
    """Fetched rows, so nothing reads from a live cursor after the lock is released."""
    lastrowid = rowcount = 0

    def fetchone(self):
        return self[0] if self else None

    def fetchall(self):
        return self


class LockedDB:
    """One connection shared by the bot, the dashboard and the workers. Every statement takes the engine's lock."""

    def __init__(self, conn, lock):
        self.conn, self.lock = conn, lock

    def execute(self, sql, params=()):
        with self.lock:
            cur = self.conn.execute(sql, params)
            rows = Rows(cur.fetchall())
            rows.lastrowid, rows.rowcount = cur.lastrowid, cur.rowcount
            return rows


class Engine:
    def __init__(self, path, voice=None, monthly_char_cap=100_000, clock=time.time):
        self.path, self.voice, self.cap, self.clock = str(path), voice, monthly_char_cap, clock
        self.lock = threading.RLock()
        conn = sqlite3.connect(self.path, check_same_thread=False, isolation_level=None, timeout=15)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=FULL")
        conn.executescript(SCHEMA)
        self.db = LockedDB(conn, self.lock)

    # ---- setup -------------------------------------------------------------------------------------------------
    def add_member(self, user, *roles):
        for role in roles:
            self.db.execute("INSERT OR IGNORE INTO member VALUES(?,?)", (user, role))

    def set_channel(self, role, channel):
        self.db.execute("INSERT OR REPLACE INTO channel VALUES(?,?)", (role, str(channel)))

    # ---- one guarded transaction --------------------------------------------------------------------------------
    def _act(self, actor, action, pid, version, roles, stage, state, fn, channel=None):
        with self.lock:
            self.db.execute("BEGIN IMMEDIATE")
            try:
                p = self.db.execute("SELECT * FROM project WHERE id=?", (pid,)).fetchone()
                if not p:
                    raise Refused("That project does not exist.")
                role = next((r for r in roles if self.has(actor, r)), None)
                if not role:
                    raise Refused("This button is for: " + ", ".join(roles) + ".")
                if channel is not None:
                    want = self.db.execute("SELECT channel FROM channel WHERE role=?", (role,)).fetchone()
                    if want and want["channel"] != str(channel):
                        raise Refused("Use this from your own work channel.")
                if version is not None and version != p["version"]:
                    raise Refused("Already handled: this card has moved on since that button was shown.")
                if p["stage"] != stage and p["stage"] not in (stage if isinstance(stage, tuple) else ()):
                    raise Refused(f"This project is at {p['stage']} now.")
                if p["state"] != state:
                    raise Refused(f"This project is waiting on: {p['state'].replace('_', ' ')}.")
                change = fn(p) or {}
                detail = change.pop("detail", "")
                if change.pop("quiet", False):                      # recorded, but other people's buttons stay valid
                    self._log(p, actor, action, detail)
                else:
                    change["version"] = p["version"] + 1
                    change["updated"] = self.clock()
                    sets = ",".join(f"{k}=?" for k in change)
                    self.db.execute(f"UPDATE project SET {sets} WHERE id=?", (*change.values(), pid))
                    p = self.db.execute("SELECT * FROM project WHERE id=?", (pid,)).fetchone()
                    self._log(p, actor, action, detail)
                self._queue(p)
                self.db.execute("COMMIT")
                return dict(p)
            except BaseException:
                self.db.execute("ROLLBACK")
                raise

    def has(self, user, role):
        return bool(self.db.execute("SELECT 1 FROM member WHERE user=? AND role=?", (user, role)).fetchone())

    def _log(self, p, actor, action, detail=""):
        self.db.execute("INSERT INTO log(at,project,actor,action,version,stage,state,detail) VALUES(?,?,?,?,?,?,?,?)",
                        (self.clock(), p["id"], actor, action, p["version"], p["stage"], p["state"], detail))

    def _queue(self, p):
        """One pending sync per project and target: ten quick changes become one Trello move and one panel edit."""
        body = json.dumps({"title": p["title"], "stage": p["stage"], "state": p["state"], "version": p["version"]})
        for target in ("trello", "discord"):
            self.db.execute("DELETE FROM outbox WHERE target=? AND project=? AND status='pending'", (target, p["id"]))
            self.db.execute("INSERT INTO outbox(target,project,payload) VALUES(?,?,?)", (target, p["id"], body))

    # ---- 1 titles ----------------------------------------------------------------------------------------------
    def add_title(self, actor, title):
        if not self.has(actor, "owner"):
            raise Refused("Only the Owner adds titles.")
        with self.lock:
            self.db.execute("BEGIN IMMEDIATE")
            try:
                cur = self.db.execute("INSERT INTO project(title,stage,state,updated) VALUES(?,'titles','owner_review',?)",
                                      (title.strip(), self.clock()))
                p = self.db.execute("SELECT * FROM project WHERE id=?", (cur.lastrowid,)).fetchone()
                self._log(p, actor, "title added")
                self._queue(p)
                self.db.execute("COMMIT")
                return dict(p)
            except BaseException:
                self.db.execute("ROLLBACK")
                raise

    def approve_title(self, actor, pid, version):
        return self._act(actor, "title approved", pid, version, ["owner"], "titles", "owner_review",
                         lambda p: {"stage": "clips", "state": "assign"})

    # ---- assign, submit, review: the same loop for clips, scripts and edits ------------------------------------
    def assign(self, actor, pid, version, users, manager_authored=False, channel=None):
        def run(p):
            stage = p["stage"]
            if len(users) != SLOTS[stage] or len(set(users)) != len(users):
                raise Refused(f"{stage.title()} needs {SLOTS[stage]} different people.")
            for u in users:
                if not manager_authored and not self.has(u, WORKER[stage]):
                    raise Refused(f"{u} is not a {WORKER[stage].replace('_', ' ')}.")
            if manager_authored and not (self.has(users[0], REVIEWER[stage]) and stage != "clips"):
                raise Refused("Manager-authored work must be assigned to the manager of this stage.")
            self.db.execute("DELETE FROM work WHERE project=? AND stage=?", (p["id"], stage))
            for i, u in enumerate(users):
                self.db.execute("INSERT INTO work(project,stage,slot,user,manager_authored) VALUES(?,?,?,?,?)",
                                (p["id"], stage, i + 1, u, int(manager_authored)))
            return {"state": "working", "note": "", "package": "",
                    "detail": ", ".join(users) + (" (manager-authored)" if manager_authored else "")}
        return self._act(actor, "assigned", pid, version, ["owner", "manager", "video_manager"],
                         ("clips", "scripts", "edit"), "assign", run, channel)

    def submit(self, actor, pid, file, content: bytes, slot=None, channel=None):
        """No version needed: two finders may submit at the same second. The slot is the lock, not the card."""
        sha = hashlib.sha256(content).hexdigest()

        def run(p):
            stage = p["stage"]
            q, a = "SELECT * FROM work WHERE project=? AND stage=? AND user=?", [p["id"], stage, actor]
            if slot is not None:
                q, a = q + " AND slot=?", a + [slot]
            w = self.db.execute(q + " ORDER BY (sha IS NOT NULL), slot", a).fetchone()
            if not w:
                raise Refused("This project is not assigned to you.")
            if w["sha"] is not None:
                raise Refused("You already submitted. It opens again if a revision is requested.")
            self.db.execute("UPDATE work SET file=?, sha=?, revision=revision+1 WHERE project=? AND stage=? AND slot=?",
                            (file, sha, p["id"], stage, w["slot"]))
            left = self.db.execute("SELECT COUNT(*) FROM work WHERE project=? AND stage=? AND sha IS NULL",
                                   (p["id"], stage)).fetchone()[0]
            if left:
                return {"quiet": True, "detail": f"slot {w['slot']}: {file}, {left} to come"}
            return {"state": "owner_review" if stage == "thumbnails" else "manager_review",
                    "package": self._package(p["id"], stage), "detail": f"slot {w['slot']}: {file}, set complete"}
        return self._act(actor, "submitted", pid, None, ["clip_finder", "script_writer", "video_editor", "thumbnail_designer",
                         "manager", "video_manager"], ("clips", "scripts", "edit", "thumbnails"), "working", run, channel)

    def _package(self, pid, stage):
        rows = self.db.execute("SELECT slot,sha FROM work WHERE project=? AND stage=? ORDER BY slot", (pid, stage)).fetchall()
        return hashlib.sha256("|".join(f"{r['slot']}:{r['sha']}" for r in rows).encode()).hexdigest()

    def _reopen(self, p, slots):
        q = "UPDATE work SET sha=NULL WHERE project=? AND stage=?"
        a = [p["id"], p["stage"]]
        if slots:
            q, a = q + f" AND slot IN ({','.join('?' * len(slots))})", a + list(slots)
        if not self.db.execute(q, a).rowcount:
            raise Refused("No such slot on this project.")

    def manager_send_back(self, actor, pid, version, note, slots=None, channel=None):
        def run(p):
            self._stage_manager(actor, p)
            self._reopen(p, slots)
            return {"state": "working", "note": note, "package": "", "detail": note}
        return self._act(actor, "manager sent back", pid, version, ["manager", "video_manager"],
                         ("clips", "scripts", "edit"), "manager_review", run, channel)

    def manager_ready(self, actor, pid, version, channel=None):
        def run(p):
            self._stage_manager(actor, p)
            return {"state": "owner_review", "note": ""}
        return self._act(actor, "manager marked 100% ready", pid, version, ["manager", "video_manager"],
                         ("clips", "scripts", "edit"), "manager_review", run, channel)

    def _stage_manager(self, actor, p):
        if not self.has(actor, REVIEWER[p["stage"]]):
            raise Refused(f"{p['stage'].title()} are reviewed by the {REVIEWER[p['stage']].replace('_', ' ')}.")

    def owner_approve(self, actor, pid, version, package):
        """Approval is bound to the exact files the Owner was looking at, not just to the card."""
        def run(p):
            if package != p["package"] or package != self._package(p["id"], p["stage"]):
                raise Refused("The files changed after this was shown to you. Open the current version.")
            nxt = STAGES[STAGES.index(p["stage"]) + 1]
            state = {"voiceover": "owner_action", "thumbnails": "pick_quantity", "publish": "owner_action"}.get(nxt, "assign")
            out = {"stage": nxt, "state": state, "note": "", "package": "", "detail": package[:12]}
            if p["stage"] == "scripts":
                out["script"] = package
            return out
        return self._act(actor, "owner approved", pid, version, ["owner"], ("clips", "scripts", "edit", "thumbnails"),
                         "owner_review", run)

    def owner_send_back(self, actor, pid, version, note):
        def run(p):
            if p["stage"] == "thumbnails":                          # no manager on thumbnails
                self._reopen(p, None)
                return {"state": "working", "note": note, "package": "", "detail": note}
            return {"state": "manager_review", "note": "Owner: " + note, "detail": note}
        return self._act(actor, "owner sent back", pid, version, ["owner"], ("clips", "scripts", "edit", "thumbnails"),
                         "owner_review", run)

    # ---- 5 voiceover: the only step that costs money ------------------------------------------------------------
    def get_voiceover(self, actor, pid, version, text):
        """Reserve first, call second. The (project, script) key makes a second charge for one script impossible."""
        chars = len(text)

        def reserve(p):
            if p["script"] == "":
                raise Refused("No approved script on this project.")
            month = self.clock() - 30 * 86400
            used = self.db.execute("SELECT COALESCE(SUM(chars),0) FROM spend WHERE at>? AND status!='failed'", (month,)).fetchone()[0]
            if used + chars > self.cap:
                raise Refused(f"This would pass the {self.cap:,} character cap ({used:,} used).")
            row = self.db.execute("SELECT status FROM spend WHERE project=? AND script=?", (p["id"], p["script"])).fetchone()
            if row and row["status"] != "failed":
                raise Refused("This script already has a voiceover request.")
            self.db.execute("INSERT OR REPLACE INTO spend(project,script,chars,status,at) VALUES(?,?,?,'reserved',?)",
                            (p["id"], p["script"], chars, self.clock()))
            return {"state": "generating", "detail": f"{chars:,} characters"}
        p = self._act(actor, "Get Voiceover clicked", pid, version, ["owner"], "voiceover", "owner_action", reserve)
        try:
            audio = self.voice(text)
        except Exception as e:                                      # never retried on its own: the Owner clicks again
            err = str(e)[:200]
            return self._act(actor, "voiceover failed", pid, p["version"], ["owner"], "voiceover", "generating",
                             lambda q: (self.db.execute("UPDATE spend SET status='failed' WHERE project=? AND script=?",
                                                        (pid, q["script"])), {"state": "owner_action", "note": err, "detail": err})[1])
        return self._act(actor, "voiceover ready", pid, p["version"], ["owner"], "voiceover", "generating",
                         lambda q: (self.db.execute("UPDATE spend SET status='done', audio=? WHERE project=? AND script=?",
                                                    (audio, pid, q["script"])), {"stage": "edit", "state": "assign", "note": "", "detail": audio})[1])

    def attach_audio(self, actor, pid, version, file):
        return self._act(actor, "manual audio attached", pid, version, ["owner"], "voiceover", "owner_action",
                         lambda p: {"stage": "edit", "state": "assign", "note": "", "detail": file})

    # ---- 7 thumbnails: the queue assigns itself ----------------------------------------------------------------
    def pick_thumbnails(self, actor, pid, version, qty):
        def run(p):
            if qty not in (1, 2, 3):
                raise Refused("Pick 1, 2 or 3.")
            who = self.db.execute("""SELECT m.user, (SELECT COUNT(DISTINCT w.project) FROM work w JOIN project x ON x.id=w.project
                WHERE w.user=m.user AND w.stage='thumbnails' AND x.stage='thumbnails') AS load
                FROM member m WHERE m.role='thumbnail_designer' ORDER BY load, m.user LIMIT 1""").fetchone()
            if not who:
                raise Refused("No thumbnail designer is set up.")
            for i in range(qty):
                self.db.execute("INSERT INTO work(project,stage,slot,user) VALUES(?,'thumbnails',?,?)", (p["id"], i + 1, who["user"]))
            return {"state": "working", "qty": qty, "detail": f"{qty} for {who['user']}"}
        return self._act(actor, "thumbnails requested", pid, version, ["owner"], "thumbnails", "pick_quantity", run)

    def mark_posted(self, actor, pid, version):
        return self._act(actor, "posted to YouTube", pid, version, ["owner"], "publish", "owner_action",
                         lambda p: {"stage": "done", "state": "done"})

    # ---- reads -------------------------------------------------------------------------------------------------
    def project(self, pid):
        return dict(self.db.execute("SELECT * FROM project WHERE id=?", (pid,)).fetchone())

    def board(self):
        with self.lock:
            ps = [dict(r) for r in self.db.execute("SELECT * FROM project ORDER BY id")]
            for p in ps:
                p["work"] = [dict(r) for r in self.db.execute("SELECT slot,user,file,revision,sha IS NOT NULL AS sent, manager_authored "
                             "FROM work WHERE project=? AND stage=? ORDER BY slot", (p["id"], p["stage"]))]
            return ps

    def history(self, n=12):
        return [dict(r) for r in self.db.execute("SELECT l.*, p.title FROM log l JOIN project p ON p.id=l.project ORDER BY l.id DESC LIMIT ?", (n,))]

    def exceptions(self, stale_hours=24):
        out = []
        for r in self.db.execute("SELECT * FROM outbox WHERE status='dead'"):
            out.append({"project": r["project"], "what": f"{r['target']} sync stopped after {r['tries']} tries: {r['error']}"})
        for r in self.db.execute("SELECT * FROM project WHERE state='generating' AND updated<?", (self.clock() - 300,)):
            out.append({"project": r["id"], "what": "Voiceover reserved but no result came back. Check ElevenLabs before clicking again."})
        for r in self.db.execute("SELECT * FROM project WHERE state='working' AND updated<?", (self.clock() - stale_hours * 3600,)):
            out.append({"project": r["id"], "what": f"No submission for over {stale_hours} hours."})
        return out

    def spend_used(self):
        return self.db.execute("SELECT COALESCE(SUM(chars),0) FROM spend WHERE status='done'").fetchone()[0]

    # ---- backups -----------------------------------------------------------------------------------------------
    def backup(self, dest):
        with self.lock, sqlite3.connect(str(dest)) as out:
            self.db.conn.backup(out)
        return verify_backup(dest)


def verify_backup(path):
    """Opens the copy and reads it back. A backup that was never opened is not a backup."""
    db = sqlite3.connect(str(path))
    try:
        if db.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
            raise RuntimeError("backup failed its integrity check")
        return {t: db.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] for t in ("project", "work", "log", "spend")}
    finally:
        db.close()
