# Production pipeline bot: Discord + Trello + SQLite + Owner dashboard

Runs a YouTube production line from title to published video. The Owner only sees work a manager has marked
100% ready. Built around one rule: **SQLite decides, Discord and Trello display.**

```
titles -> clips (2 finders) -> scripts -> voiceover -> edit -> thumbnails (1-3) -> publish
             |  ^                |  ^                    |  ^        |  ^
             v  |                v  |                    v  |        v  |
          manager <-> owner   manager <-> owner   video manager <-> owner   owner
```

![Owner dashboard](docs/dashboard.png)

**Want a board like this for your team?** A3E Ecosystem Inc. builds approval workflows and dashboards for a fixed price, from C$1,000 for one workflow: [automation builds](https://a3eecosystem.com/automation-builder.html?utm_source=github&utm_medium=readme&utm_campaign=approval-bot).

## See it run (no accounts or keys)

```
pip install -r requirements.txt
python demo.py          # opens the real dashboard and plays one project through every stage
python -m pytest        # 24 tests
```

The demo uses stand-ins for Discord, Trello and ElevenLabs. The engine and dashboard are the real code.

## How it stays correct

| Risk | What stops it |
|---|---|
| Two finders submit at the same second | Each finder owns a slot. The slot is the lock, so neither submission can overwrite or block the other. Tested 25 times in a row with simultaneous threads. |
| Double or repeated clicks | Every button carries the card version. The first click moves the version, the rest are refused. |
| Approving an old message after a revision | Approval carries a fingerprint of the exact files. Old button or old files: refused, with the reason. |
| Send-back loops | One loop for clips, scripts and edits. The manager can reopen one slot without disturbing the other person. |
| Accidental ElevenLabs spend | Only the Owner's click can call it. The request is recorded before the call, one charge per script, a monthly character cap, and no automatic retry. |
| Trello or Discord is down | Changes wait in an outbox saved with the decision. Retries back off, then show on the dashboard as an exception. |
| Someone drags a Trello card | Webhooks are signature-checked. The card is put back; a drag never changes a stage. |
| Channel spam | One panel per manager and owner channel, edited in place and found again after a restart. |
| Data loss | Backups every 6 hours, each one opened and integrity-checked. Restore is tested. |

## Layout

- `pipeline/engine.py` state machine, role gates, versions, spend guard, backups
- `pipeline/discord_app.py` panels, buttons, `/submit`
- `pipeline/sync.py` outbox, Trello client, webhook check
- `pipeline/dashboard.py` Owner page, separate read-only and admin links
- `main.py` starts everything. Copy `settings.example` to `settings.local` and fill it in.

Copyright A3E Ecosystem Inc.
