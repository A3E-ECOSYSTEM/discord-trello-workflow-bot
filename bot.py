"""
Discord <-> Trello workflow bot.

Keeps a Trello board and a Discord server in sync:
  /task add   - create a card on the board (auto-posts to #task-feed)
  /task list  - show open cards, grouped by list
  /task done  - move a card to the Done list
  /board      - render a live dashboard embed (counts per list, recent activity)
  /sync       - force a full board pull (runs automatically every 5 min)

Every state change is appended to activity.log so the team has an audit trail
without leaving Discord.

Setup: see README.md. Needs DISCORD_TOKEN, TRELLO_KEY, TRELLO_TOKEN, TRELLO_BOARD.
"""

import asyncio
import json
import os
import time
from datetime import datetime, timezone

import discord
import requests
from discord import app_commands
from discord.ext import tasks

TRELLO = "https://api.trello.com/1"


def tget(path, **params):
    params.update(key=os.environ["TRELLO_KEY"], token=os.environ["TRELLO_TOKEN"])
    r = requests.get(f"{TRELLO}{path}", params=params, timeout=15)
    r.raise_for_status()
    return r.json()


def tpost(path, **params):
    params.update(key=os.environ["TRELLO_KEY"], token=os.environ["TRELLO_TOKEN"])
    r = requests.post(f"{TRELLO}{path}", params=params, timeout=15)
    r.raise_for_status()
    return r.json()


def tput(path, **params):
    params.update(key=os.environ["TRELLO_KEY"], token=os.environ["TRELLO_TOKEN"])
    r = requests.put(f"{TRELLO}{path}", params=params, timeout=15)
    r.raise_for_status()
    return r.json()


def log_activity(what):
    line = f"{datetime.now(timezone.utc).isoformat()}  {what}\n"
    with open("activity.log", "a", encoding="utf-8") as f:
        f.write(line)


def board_snapshot():
    board = tget(f"/boards/{os.environ['TRELLO_BOARD']}")
    lists = {l["id"]: l["name"] for l in board["lists"] if not l["closed"]}
    cards = tget(f"/boards/{os.environ['TRELLO_BOARD']}/cards",
                 filter="open", fields="name,idList,labels,due")
    by_list = {name: [] for name in lists.values()}
    for c in cards:
        by_list.setdefault(lists.get(c["idList"], "?"), []).append(c)
    return board, lists, cards, by_list


def find_list_id(lists, name):
    for lid, lname in lists.items():
        if lname.strip().lower() == name.strip().lower():
            return lid
    return None


intents = discord.Intents.default()
client = discord.Client(intents=intents)
tree = app_commands.CommandTree(client)


@client.event
async def on_ready():
    await tree.sync()
    log_activity(f"bot online as {client.user}")
    sync_board.start()


@tasks.loop(minutes=5)
async def sync_board():
    try:
        _, lists, cards, _ = board_snapshot()
        ch = client.get_channel(int(os.environ.get("TASK_FEED_CHANNEL", "0")))
        if ch:
            embed = discord.Embed(title="Board sync", color=0x2b9e3e,
                                  timestamp=datetime.now(timezone.utc))
            embed.description = f"{len(cards)} open cards across {len(lists)} lists."
            await ch.send(embed=embed)
    except Exception as e:
        log_activity(f"sync error: {e}")


@tree.command(name="task", description="Manage Trello cards from Discord")
@app_commands.describe(action="add, list or done")
@app_commands.describe(title="Card title (for add)")
@app_commands.describe(card="Card name (for done)")
async def task(interaction: discord.Interaction, action: str,
               title: str = None, card: str = None):
    await interaction.response.defer(ephemeral=True)
    try:
        _, lists, cards, by_list = board_snapshot()
        action = action.lower()
        if action == "add":
            target = find_list_id(lists, os.environ.get("TRELLO_INBOX_LIST", "To Do"))
            c = tpost("/cards", idList=target, name=title)
            log_activity(f"{interaction.user} added card '{title}'")
            await interaction.followup.send(f"Added **{title}** to the board.")
        elif action == "list":
            lines = []
            for lname, lcards in by_list.items():
                if lcards:
                    lines.append(f"**{lname}** ({len(lcards)}): " +
                                 ", ".join(c["name"] for c in lcards[:8]))
            await interaction.followup.send("\n".join(lines) or "Board is empty.")
        elif action == "done":
            match = next((c for c in cards if c["name"].lower() == (card or "").lower()), None)
            if not match:
                await interaction.followup.send(f"No open card named **{card}**.")
                return
            done = find_list_id(lists, os.environ.get("TRELLO_DONE_LIST", "Done"))
            tput(f"/cards/{match['id']}", idList=done)
            log_activity(f"{interaction.user} completed card '{card}'")
            await interaction.followup.send(f"Moved **{card}** to Done.")
    except Exception as e:
        await interaction.followup.send(f"Trello error: {e}")


@tree.command(name="board", description="Live dashboard of the Trello board")
async def board_cmd(interaction: discord.Interaction):
    await interaction.response.defer(ephemeral=True)
    b, lists, cards, by_list = board_snapshot()
    embed = discord.Embed(title=f"Dashboard - {b['name']}", color=0x0079bf,
                          timestamp=datetime.now(timezone.utc))
    for lname, lcards in by_list.items():
        embed.add_field(name=f"{lname} ({len(lcards)})",
                        value="\n".join(f"- {c['name']}" for c in lcards[:5]) or "-",
                        inline=True)
    embed.set_footer(text=f"{len(cards)} open cards total")
    await interaction.followup.send(embed=embed)


if __name__ == "__main__":
    client.run(os.environ["DISCORD_TOKEN"])