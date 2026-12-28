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
| `web`, `pages` | The web page. It calls the same tools as an agent, as the signed-in member, and reads where that member's own work stopped |
| `backup` | Dump, verify, keep, copy away, test a restore, tell somebody |
| `host`, `cli` | Everything that touches the machine, and the command |

Three units listen on 127.0.0.1 (`port_base` 8840 to 8842), and Caddy serves them under one domain: `/` the page, `/mcp` and
`/health` the tools, `/session/*` the session service. A nightly timer makes the backup; an hourly one looks at the services,
the database, the public address with its certificate, the age of the backup, the disk and the settings file, and mails a
problem that it sees twice.

## Rules the code keeps

- **Nobody is the owner.** `team_tools` knows an owner instance whose items it treats specially. Here that is the team's id,
  which is nobody's, so every member is a partner and the administrator has no tool that reads another member's items. Admin
  tools are not offered at all.
- **Where work stopped is its owner's alone.** The page asks for the sessions of the signed-in member and nobody else's. An
  address with another person's session gets the same answer as one that does not exist, and the try is on record.
- **A member's id is the id of their instance.** Knowledge, shares, messages and sessions are kept under it. It must not go to
  another person later; `member add` refuses an id with a past unless told that it is the same person.
- **A slip in `team.toml` stops nothing that runs.** While the file cannot be read, the services go on with the settings they
  have, and the backup and the hourly check with a copy of the last ones that could be read
  (`/etc/agentloom-team/last-good/`, root only). The contact is told which line is wrong. A service that is started then
  refuses: the copy may still name somebody who was taken out since. It comes up by itself once the line is corrected.
- **The hourly check cannot be stopped by what it finds.** Every look is guarded and has a time limit, and it only reads.
- **Taking a name out of `team.toml` is enough** to stop that person at the tools and the page. `member remove` also ends the
  tokens, which stops the session service, and deletes the knowledge and shares.
- **A name that does not exist gets the same answer** as one that does, and mail is sent after the answer, so the time tells
  nothing either.
- **No secret in the settings file**, in an argument, or in a log. Tokens are stored as hashes; the page's addresses and
  search words are not logged.
- **`install` finishes what an earlier one left.** What each service was last started with is noted (`applied.json`, digests
  only) after everything answered, not before. So a secret set later, or a run that broke off, is applied by the next
  `install`, whatever is already on disk. Caddy reads the new site before anything is started or switched.
- **`install` tells a problem from a wait.** A public certificate takes seconds to come, so it is waited for. After a request
  that failed (closed ports, no DNS record) Caddy asks again only after minutes; `install` starts it anew, so that running it
  again is all there is to do. It does so only when the domain is reachable and has no certificate, because Let's Encrypt
  allows few failures an hour. On a machine that is installing updates of its own it waits for the package lock.
- **An upgrade changes nothing it cannot take back**: a new folder, a backup, then the `current` link. When the new version
  does not answer, the units, the web server's site, `server.env` and the link are those of the version before. Migrations
  only add, so that version runs on the newer schema.
- **A restore never leaves half a state in use.** The file is first loaded into a database of its own, while everything runs.
  If loading it into the real one breaks off, the state before is loaded again; if that fails too, the services stay stopped
  and the message names the file to restore.
- **A restore does not bring stopped computers back.** Tokens that were ended before the restore are ended again after it.
- **By words means that nothing goes out.** Without `embedding_model` the services do not get `OPENAI_API_KEY`, even when it is
  set. `kg.words` cuts a question in any script; rare words count for more, and `min_score`, a cosine, is not applied.

## Settings

`agentloom-team-server init` writes a commented example. Everything not in this list is an error, so a misspelt setting does
not pass unnoticed.

| Section | Settings |
|---|---|
| `[team]` | `id`, `name`, `contact` (a member's id), `timezone` |
| `[server]` | `domain`, `tls` (`auto`, or `internal` for Caddy's own authority), `web` (`true`), `device_days` (180), `port_base` (8840) |
| `[mail]` | `account`, `server`, `port`, `security` (`starttls`, `tls`, or `none` for a relay on this machine), `sender` |
| `[search]` | `embedding_model`: absent means by words; a model name sends text to OpenAI. After changing it: `reindex`, which first tries the key, then applies the settings. Until it is done, search goes on by words |
| `[backup]` | `copy_command`, `keep_daily` (14), `keep_weekly` (8), `keep_monthly` (12) |
| `[[member]]` | `id`, `name`, `email` |

## Tests

`tests/test_teamserver.py` runs the tools, codes and page on SQLite, and on MySQL when `AGENTLOOM_TEST_MYSQL_URL` names a
disposable database, which every test file empties first. `tests/test_teamserver_host.py` runs backups and restores against
stand-ins for the MySQL programs, the order of an installation on a machine made of folders, the hourly check and the command
line.

`tests/from_zero/run.sh` tests the installer by installing: on an empty Ubuntu 24.04 and 26.04 (containers with systemd), by the steps
of the manual, with the committed code. It then gets a certificate from a local ACME authority, lets two members register and
write to each other, installs again, restores a backup and upgrades. It needs Docker, takes about two minutes, and runs for
every pull request. Let's Encrypt and a mail provider themselves are the only parts it replaces.
