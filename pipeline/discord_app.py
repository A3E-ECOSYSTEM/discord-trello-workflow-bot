"""Discord layer: one living panel per role channel, edited in place. It holds no state of its own."""
import asyncio
import re

import discord
from discord import app_commands

from .engine import Refused
from .sync import drain

LABEL = {"approve_title": "Approve title", "ready": "100% ready, send to Owner", "back": "Send back", "approve": "Approve",
         "voice": "Get Voiceover (uses credits)", "thumb1": "1 thumbnail", "thumb2": "2 thumbnails", "thumb3": "3 thumbnails",
         "posted": "Posted to YouTube"}


def buttons_for(p, role):
    """Which buttons this role sees for this project right now."""
    s, st = p["stage"], p["state"]
    if role == "owner":
        if s == "titles":
            return ["approve_title"]
        if st == "owner_review":
            return ["approve", "back"]
        return {"voiceover": ["voice"], "thumbnails": ["thumb1", "thumb2", "thumb3"], "publish": ["posted"]}.get(s, []) \
            if st in ("owner_action", "pick_quantity") else []
    if st == "manager_review" and ((role == "manager" and s in ("clips", "scripts")) or (role == "video_manager" and s == "edit")):
        return ["ready", "back"]
    return []


class BackNote(discord.ui.Modal, title="What needs to change?"):
    note = discord.ui.TextInput(label="Revision note", style=discord.TextStyle.paragraph, max_length=600)

    def __init__(self, run):
        super().__init__()
        self.run = run

    async def on_submit(self, interaction):
        await interaction.response.defer(ephemeral=True, thinking=True)
        await self.run(interaction, str(self.note))


class Act(discord.ui.DynamicItem[discord.ui.Button], template=r"p:(?P<pid>\d+):(?P<ver>\d+):(?P<act>\w+):(?P<pkg>\w*)"):
    """The project, version and file fingerprint live in the button id, so buttons survive restarts and old ones are refused."""

    def __init__(self, pid, ver, act, pkg=""):
        style = discord.ButtonStyle.success if act in ("approve", "ready", "approve_title") else discord.ButtonStyle.secondary
        super().__init__(discord.ui.Button(label=LABEL[act], style=style, custom_id=f"p:{pid}:{ver}:{act}:{pkg[:40]}"))
        self.pid, self.ver, self.act, self.pkg = pid, ver, act, pkg

    @classmethod
    async def from_custom_id(cls, interaction, item, match: re.Match):
        return cls(int(match["pid"]), int(match["ver"]), match["act"], match["pkg"])

    async def callback(self, interaction):
        if self.act == "back":
            return await interaction.response.send_modal(BackNote(self.apply))
        await interaction.response.defer(ephemeral=True, thinking=True)      # acknowledge first: slow clicks never time out
        await self.apply(interaction)

    async def apply(self, interaction, note=""):
        e, who = interaction.client.engine, str(interaction.user.id)
        ch = str(interaction.channel_id)

        def run():
            p = e.project(self.pid)
            if self.act == "approve":
                if not p["package"].startswith(self.pkg):
                    raise Refused("The files changed after this was shown to you. Open the current version.")
                return e.owner_approve(who, self.pid, self.ver, p["package"])
            if self.act == "back":
                if e.has(who, "owner") and p["state"] == "owner_review":
                    return e.owner_send_back(who, self.pid, self.ver, note)
                return e.manager_send_back(who, self.pid, self.ver, note, channel=ch)
            if self.act == "voice":
                return e.get_voiceover(who, self.pid, self.ver, interaction.client.script_text(self.pid))
            return {"approve_title": lambda: e.approve_title(who, self.pid, self.ver),
                    "ready": lambda: e.manager_ready(who, self.pid, self.ver, channel=ch),
                    "posted": lambda: e.mark_posted(who, self.pid, self.ver)}.get(
                        self.act, lambda: e.pick_thumbnails(who, self.pid, self.ver, int(self.act[-1])))()
        try:
            p = await asyncio.to_thread(run)
            text = f"Done. **{p['title']}** is now at {p['stage']}: {p['state'].replace('_', ' ')}."
        except Refused as r:
            text = str(r)
        await interaction.followup.send(text, ephemeral=True)


def panel(engine, role):
    """Text and buttons for one role's panel."""
    view, lines = discord.ui.View(timeout=None), []
    for p in engine.board():
        acts = buttons_for(p, role)
        if acts:
            lines.append(f"**{p['title']}** · {p['stage']}" + (f"\n> {p['note']}" if p["note"] else ""))
            for a in acts:
                if len(view.children) < 25:
                    view.add_item(Act(p["id"], p["version"], a, p["package"]))
    return "\n".join(lines) or "Nothing waiting on you.", view


class Bot(discord.Client):
    def __init__(self, engine, panels, trello=None, script_text=lambda pid: ""):
        super().__init__(intents=discord.Intents.default())
        self.engine, self.panels, self.trello, self.script_text = engine, panels, trello, script_text
        self.messages, self.tree = {}, app_commands.CommandTree(self)

        @self.tree.command(name="submit", description="Hand in your file for a project assigned to you")
        async def submit(interaction, project: int, file: discord.Attachment):
            await interaction.response.defer(ephemeral=True, thinking=True)
            try:
                data = await file.read()
                p = await asyncio.to_thread(engine.submit, str(interaction.user.id), project, file.url, data, None, interaction.channel_id)
                await interaction.followup.send(f"Received for **{p['title']}**.", ephemeral=True)
            except Refused as r:
                await interaction.followup.send(str(r), ephemeral=True)

    async def setup_hook(self):
        self.add_dynamic_items(Act)
        await self.tree.sync()
        self.loop.create_task(self.pump())

    async def refresh(self, *_):
        for role, channel_id in self.panels.items():
            text, view = panel(self.engine, role)
            channel = self.get_channel(channel_id) or await self.fetch_channel(channel_id)
            msg = self.messages.get(role)
            if msg is None:                                             # after a restart, find the panel again instead of posting a new one
                async for m in channel.history(limit=50):
                    if m.author == self.user:
                        msg = m
                        break
            if msg:
                self.messages[role] = await msg.edit(content=text, view=view)
            else:
                self.messages[role] = await channel.send(text, view=view)

    async def pump(self):
        await self.wait_until_ready()
        while not self.is_closed():
            if await drain(self.engine, "discord", self._noop):
                await self.refresh()
            if self.trello:
                await drain(self.engine, "trello", self.trello.send)
            await asyncio.sleep(1)

    async def _noop(self, *_):
        return None
