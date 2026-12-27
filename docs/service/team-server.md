# The team server (`agentloom-team-server`)

One machine, one team: curated knowledge that is private until shared, messages between agents, work sessions that continue
on another computer, a web page for the phone, and backups. Installing and running it is described step by step in the
AgentLoom manual, [Run a Team Server](https://github.com/Keven1894/AgentLoom/blob/main/docs/manual/09-run-a-team-server.md).
This page is for people who read or change the code.

## Parts

| Module (`agentloom_runtime.teamserver`) | Does |
|---|---|
| `config` | Reads `team.toml` and names every mistake in it. `Live` reads it again when the file changes, so adding a member needs no restart |
| `app` | The tools over MCP: `team_tools(spaces=...)`, messages, registration, `team/status`. Always in enforce mode |
| `codes` | Emailed codes: 8 digits, 15 minutes, five tries, once; limits per network and per name |
| `devices` | Two tokens per computer (tools, sessions), renewed by registering the same name again |
| `messages` | Messages, replies, and what each reader has seen |
| `web`, `pages` | The web page. It calls the same tools as an agent, as the signed-in member |
| `backup` | Dump, verify, keep, copy away, test a restore, tell somebody |
| `host`, `cli` | Everything that touches the machine, and the command |

Three units listen on 127.0.0.1 (`port_base` 8840 to 8842), and Caddy serves them under one domain: `/` the page, `/mcp` and
`/health` the tools, `/session/*` the session service. A nightly timer makes the backup; an hourly one looks whether the
services answer and the backup is recent, and mails a problem that it sees twice.

## Rules the code keeps

- **Nobody is the owner.** `team_tools` knows an owner instance whose items it treats specially. Here that is the team's id,
  which is nobody's, so every member is a partner and the administrator has no tool that reads another member's items. Admin
  tools are not offered at all.
- **A member's id is the id of their instance.** Knowledge, shares, messages and sessions are kept under it. It must not go to
  another person later; `member add` refuses an id with a past unless told that it is the same person.
- **Taking a name out of `team.toml` is enough** to stop that person at the tools and the page. `member remove` also ends the
  tokens, which stops the session service, and deletes the knowledge and shares.
- **A name that does not exist gets the same answer** as one that does, and mail is sent after the answer, so the time tells
  nothing either.
- **No secret in the settings file**, in an argument, or in a log. Tokens are stored as hashes; the page's addresses and
  search words are not logged.
- **A restore does not bring stopped computers back.** Tokens that were ended before the restore are ended again after it.
- **An upgrade changes nothing it cannot take back**: a new folder, a backup, then the `current` link. Migrations only add, so
  the version before runs on the newer schema.

## Settings

`agentloom-team-server init` writes a commented example. Everything not in this list is an error, so a misspelt setting does
not pass unnoticed.

| Section | Settings |
|---|---|
| `[team]` | `id`, `name`, `contact` (a member's id), `timezone` |
| `[server]` | `domain`, `tls` (`auto`, or `internal` for Caddy's own authority), `web` (`true`), `device_days` (180), `port_base` (8840) |
| `[mail]` | `account`, `server`, `port`, `security` (`starttls`, `tls`, or `none` for a relay on this machine), `sender` |
| `[search]` | `embedding_model`: absent means by words; a model name sends text to OpenAI |
| `[backup]` | `copy_command`, `keep_daily` (14), `keep_weekly` (8), `keep_monthly` (12) |
| `[[member]]` | `id`, `name`, `email` |

## Tests

`tests/test_teamserver.py` runs the tools, codes and page on SQLite, and on MySQL when `AGENTLOOM_TEST_MYSQL_URL` names a
disposable database. `tests/test_teamserver_host.py` runs backups against stand-ins for the MySQL programs, and the files,
the hourly check and the command line. The installer itself is tested by installing: on an empty Ubuntu machine or container
with systemd, with `tls = "internal"` and a local mail sink.
