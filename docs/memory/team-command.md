# `agentloom-team`: messages and shares from any instance

The command a person's agent uses on a [team of instances](team-of-instances.md). It is plain code: no model is involved,
so nothing is missed or summarised away before the person hears about it.

```bash
agentloom-team check                                   # everything new, and who waits on whom
agentloom-team seen KEY...                             # after the person was told
agentloom-team notify --to bo --title "..." --body "..."   # email, then the same text to Bo's agent
agentloom-team share give note-1 --to "group:sales"    # shows what would be shared; add --yes to do it
agentloom-team share list                              # your groups, what you share, what is shared with you
```

Settings come from the environment, then the instance's `.env`: `AGENTLOOM_MCP_URL` and `AGENTLOOM_MCP_TOKEN` for the
server; `EMAIL_ACCOUNT`, `EMAIL_APP_PASSWORD`, `SMTP_SERVER` and `SMTP_PORT` for `notify`. They are never printed. The
instance is `--root`, `$AGENTLOOM_ROOT`, or the nearest folder above with `.agentloom/instance.json`.

## Why `check` and not `inbox`

An inbox filtered by status hides an answer that closed its thread: the thread is "resolved", so a list of open messages
is empty although somebody replied. `check` reads every thread in every status, compares it with what the person was
already told, and prints the rest. `seen` is separate and comes second, so a message is not marked as told before it was.

## Sharing

An item is private until its author shares it. `share give` and `share domain` first print what would be exposed and to
whom, and write only with `--yes`. `share take` and `share private` act at once. The rules are the server's; see
"One rule for everyone" in [team-of-instances](team-of-instances.md#one-rule-for-everyone-spaces).

## What the server must offer

| Commands | Tools | In this package |
|---|---|---|
| `share list`, `give`, `take`, `private`, `group-*`, `log` | `space/create`, `members`, `archive`, `assign`, `list`, `audit` | yes: `team_tools(spaces=...)` |
| `share domain` | `space/domain` | no; only for servers that classify an owner's items |
| `check`, `seen`, `inbox`, `send`, `reply`, `notify` | `messages/check`, `mark_seen`, `inbox`, `send`, `reply` | yes: `teamserver.messages`, on a server installed with [`agentloom-team-server`](../service/team-server.md) |
| `directory`, and the name in `notify --to` | `directory/list` | yes: the same |
