"""Discord + Trello workflow bot — hands-free task pipeline.

Watches a Discord channel, turns every message into a Trello card, and keeps
the board in sync with reactions and slash commands. Built to run headless
24/7 on a $5 VPS or a Raspberry Pi.

Flow:
  1. Any new message in WATCH_CHANNEL_ID becomes a card in INBOX_LIST.
  2. Reacting with a Trello list's emoji (or /move) moves the card there.
  3. /digest posts a daily summary of the board back into Discord.

Auth: OAuth2 bot token + Trello API key/token. No third-party services.
"""

import asyncio
import logging
import os

import aiohttp
import discord
from discord import app_commands

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("dtb")

DISCORD_TOKEN = os.environ["DISCORD_TOKEN"]
DISCORD_GUILD_ID = int(os.environ["DISCORD_GUILD_ID"])
WATCH_CHANNEL_ID = int(os.environ["WATCH_CHANNEL_ID"])

TRELLO_KEY = os.environ["TRELLO_KEY"]
TRELLO_TOKEN = os.environ["TRELLO_TOKEN"]
TRELLO_BASE = "https://api.trello.com/1"

# Map reaction emoji -> Trello list. Override via EMOJI_LIST_MAP env:
# "✅=Done,🔥=Urgent,👀=Review"
EMOJI_LIST_MAP = {}
for pair in os.environ.get("EMOJI_LIST_MAP", "").split(","):
    if "=" in pair:
        emoji, list_name = pair.split("=", 1)
        EMOJI_LIST_MAP[emoji.strip()] = list_name.strip()

intents = discord.Intents.default()
intents.message_content = True
client = discord.Client(intents=intents)
tree = app_commands.CommandTree(client)

_lists_cache: dict[str, str] = {}


async def trello(method: str, path: str, **params):
    url = f"{TRELLO_BASE}{path}"
    q = {"key": TRELLO_KEY, "token": TRELLO_TOKEN, **params}
    async with aiohttp.ClientSession() as s:
        async with s.request(method, url, params=q) as r:
            r.raise_for_status()
            return await r.json()


async def load_lists(board_id: str) -> dict[str, str]:
    """Fetch board lists, return {name: id} and cache id->name."""
    global _lists_cache
    lists = await trello("GET", f"/boards/{board_id}/lists", fields="name,id")
    _lists_cache = {l["id"]: l["name"] for l in lists}
    return {l["name"]: l["id"] for l in lists}


async def create_card(list_id: str, title: str, desc: str):
    return await trello(
        "POST", "/cards", idList=list_id, name=title[:160], desc=desc
    )


@client.event
async def on_ready():
    await tree.sync()
    log.info("Logged in as %s", client.user)


@client.event
async def on_message(message: discord.Message):
    if message.author.bot:
        return
    if message.channel.id != WATCH_CHANNEL_ID:
        return
    board_id = os.environ.get("TRELLO_BOARD_ID")
    if not board_id:
        return
    lists = await load_lists(board_id)
    inbox = lists.get(os.environ.get("INBOX_LIST", "Inbox"))
    if not inbox:
        log.warning("Inbox list not found on board")
        return
    content = message.content or message.clean_content
    if not content.strip():
        return
    author = message.author.display_name
    card = await create_card(inbox, f"{author}: {content}", message.jump_url)
    await message.add_reaction("📥")
    log.info("Card %s created from message by %s", card["id"], author)


@client.event
async def on_reaction_add(reaction: discord.Reaction, user: discord.User):
    if user.bot or reaction.message.id == os.environ.get("DIGEST_MSG_ID"):
        return
    emoji = str(reaction.emoji)
    if emoji not in EMOJI_LIST_MAP:
        return
    msg = reaction.message
    board_id = os.environ.get("TRELLO_BOARD_ID")
    if not board_id:
        return
    # Find the card this message created (desc contains jump_url), move it.
    cards = await trello(
        "GET",
        f"/boards/{board_id}/cards",
        fields="id,name,idList",
        filter="open",
    )
    for card in cards:
        if msg.jump_url in (card.get("desc") or ""):
            lists = await load_lists(board_id)
            target = lists.get(EMOJI_LIST_MAP[emoji])
            if target:
                await trello("PUT", f"/cards/{card['id']}", idList=target)
                log.info("Card %s moved to %s", card["id"], EMOJI_LIST_MAP[emoji])
            break


@tree.command(name="move", description="Move the last card from this channel to a list")
@app_commands.describe(list_name="Target Trello list name")
async def move(cmd: discord.Interaction, list_name: str):
    board_id = os.environ.get("TRELLO_BOARD_ID")
    if not board_id:
        await cmd.response.send_message("TRELLO_BOARD_ID not set", ephemeral=True)
        return
    lists = await load_lists(board_id)
    target = lists.get(list_name)
    if not target:
        await cmd.response.send_message(f"No list named {list_name}", ephemeral=True)
        return
    cards = await trello("GET", f"/boards/{board_id}/cards", fields="id,name,desc")
    for card in cards:
        if cmd.channel.jump_url in (card.get("desc") or ""):
            await trello("PUT", f"/cards/{card['id']}", idList=target)
            await cmd.response.send_message(f"Moved {card['name']} to {list_name}")
            return
    await cmd.response.send_message("No card found for this channel", ephemeral=True)


@tree.command(name="digest", description="Post a board summary into this channel")
async def digest(cmd: discord.Interaction):
    board_id = os.environ.get("TRELLO_BOARD_ID")
    if not board_id:
        await cmd.response.send_message("TRELLO_BOARD_ID not set", ephemeral=True)
        return
    board = await trello("GET", f"/boards/{board_id}", fields="name")
    lists = await load_lists(board_id)
    cards = await trello("GET", f"/boards/{board_id}/cards", fields="name,idList")
    by_list: dict[str, list[str]] = {}
    for c in cards:
        by_list.setdefault(_lists_cache.get(c["idList"], "?"), []).append(c["name"])
    lines = [f"**{board['name']} digest** — {len(cards)} open cards"]
    for lname, names in by_list.items():
        lines.append(f"- {lname}: {len(names)}")
    await cmd.response.send_message("\n".join(lines))


if __name__ == "__main__":
    client.run(DISCORD_TOKEN)
