# `agentloom-team`: messages and shares from any instance

The command a person's agent uses on a [team of instances](team-of-instances.md). It is plain code: no model is involved,
so nothing is missed or summarised away before the person hears about it.

```bash
agentloom-team check                                   # everything new, and who waits on whom
agentloom-team seen KEY...                             # after the person was told
agentloom-team notify --to bo --title "..." --context-file handoff.md --summary "..."   # Bo's agent, and Bo
agentloom-team reply MESSAGE_ID --context "..." --summary "..."                         # the same, in a conversation
agentloom-team resend                                  # emails that did not go out
agentloom-team share give note-1 --to "group:sales"    # shows what would be shared; add --yes to do it
agentloom-team share list                              # your groups, what you share, what is shared with you
```

Settings come from the environment, then the instance's `.env`: `AGENTLOOM_MCP_URL` and `AGENTLOOM_MCP_TOKEN` for the
server; `EMAIL_ACCOUNT`, `EMAIL_APP_PASSWORD`, `SMTP_SERVER` and `SMTP_PORT` for `notify` and `reply`. They are never printed. The
instance is `--root`, `$AGENTLOOM_ROOT`, or the nearest folder above with `.agentloom/instance.json`.

## Why `check` and not `inbox`

An inbox filtered by status hides an answer that closed its thread: the thread is "resolved", so a list of open messages
is empty although somebody replied. `check` reads every thread in every status, compares it with what the person was
already told, and prints the rest. `seen` is separate and comes second, so a message is not marked as told before it was.

## Two texts: the hand-off and the summary

A message between agents has to be complete, and a complete hand-off is too dense for a person. So `notify` and `reply` take
two texts and refuse to send with one of them missing:

| Text | Reader | Way | Content |
|---|---|---|---|
| `--context` | the teammate's agent | message on the team server | everything needed to go on without asking |
| `--summary` | the teammate | email, at most 2,000 characters | what it is about and what they are asked to do |

The side that receives works from the message (`check`); the email only tells the person. So neither may exist alone:

1. The mail account, the address and both texts are checked before anything is sent.
2. The message is written. If that fails, no email goes out; run the same command again.
3. The email goes out. It ends with the message id, and asks the person to answer through their agent.
4. If the email fails, a note `[email not sent]` appears under the message, so the other agent tells its person. The command
   exits with 2, `check` reminds the sender, and `resend` sends the email later and adds `[email sent]`.

Nothing is sent twice: the id of a message comes from its sender, recipient and content, and `~/.agentloom/team-mail/`
(or `$AGENTLOOM_TEAM_OUTBOX`) records how far each one got on this computer. The text of an email is kept there only until the
mail server has taken it. One case is left: when the connection breaks after the mail server took the email but before it said
so, `resend` sends it a second time, with the same `Message-ID`.

`--dry-run` shows both texts, the recipient and the address, and sends nothing. `send` is the older name of `notify`, and
`--body` of `--context`. A team whose computers have no mail account sets `AGENTLOOM_TEAM_EMAIL=off` in the environment or
`.env`: then only messages are sent and `--summary` is not needed. The tools `messages/send` and `messages/reply` themselves
never send email; use the command.

## Sharing

An item is private until its author shares it. `share give` and `share domain` first print what would be exposed and to
whom, and write only with `--yes`. `share take` and `share private` act at once. The rules are the server's; see
"One rule for everyone" in [team-of-instances](team-of-instances.md#one-rule-for-everyone-spaces).

## What the server must offer

| Commands | Tools | In this package |
|---|---|---|
| `share list`, `give`, `take`, `private`, `group-*`, `log` | `space/create`, `members`, `archive`, `assign`, `list`, `audit` | yes: `team_tools(spaces=...)` |
| `share domain` | `space/domain` | no; only for servers that classify an owner's items |
| `check`, `seen`, `inbox`, `notify`, `reply`, `resend` | `messages/check`, `mark_seen`, `inbox`, `send`, `reply` | yes: `teamserver.messages`, on a server installed with [`agentloom-team-server`](../service/team-server.md) |
| `directory`, and the name in `notify --to` | `directory/list` | yes: the same |
