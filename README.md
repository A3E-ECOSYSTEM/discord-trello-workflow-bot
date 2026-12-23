# Discord <-> Trello Workflow Bot

Keeps a Trello board and a Discord server in sync. Tasks created or completed
in Discord update Trello instantly; a live dashboard embed shows board state
anytime; every change is written to an audit log.

## Commands

| Command | What it does |
|---|---|
| `/task add title:...` | Creates a card in your inbox list (default "To Do") and logs it |
| `/task list` | Shows open cards grouped by list |
| `/task done card:...` | Moves a card to your Done list |
| `/board` | Dashboard embed: card counts and titles per list |
| auto-sync | Board snapshot posted to your task-feed channel every 5 minutes |

## Setup (about 15 minutes)

1. **Discord bot**: discord.com/developers -> New Application -> Bot -> copy token.
   Invite it with the `bot` + `applications.commands` scopes and Messages permission.
2. **Trello key/token**: https://trello.com/power-ups/admin -> new power-up ->
   API key -> Token (gets a token scoped to your account).
3. **Board id**: open your board, then
   `https://api.trello.com/1/boards/<BOARD_ID>/lists?key=...&token=...` to confirm ids.
4. Copy `.env.example` to `.env`, fill in the four values, then:

```bash
pip install -r requirements.txt
python bot.py
```

## Config (.env)

```
DISCORD_TOKEN=...
TRELLO_KEY=...
TRELLO_TOKEN=...
TRELLO_BOARD=...
TRELLO_INBOX_LIST=To Do        # where /task add puts cards
TRELLO_DONE_LIST=Done          # where /task done moves cards
TASK_FEED_CHANNEL=123456789    # channel id for the 5-min sync post (optional)
```

## Notes

- Slash commands register globally on first run (can take a minute to appear).
- `activity.log` is a plain-text audit trail: who added/completed what, UTC timestamp.
- Runs on any always-on box (a $5 VPS or the machine you already run Discord on).
- Want webhooks instead of polling, per-member card assignment, or a web
  dashboard? Each is a small add-on to this same codebase.