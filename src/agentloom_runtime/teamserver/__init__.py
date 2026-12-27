"""A company's AgentLoom server: everything a team needs on one machine, from one settings file.

* ``config``    ``/etc/agentloom-team/team.toml``: the company, its members, mail, search, backup;
* ``codes``     codes sent by email, which register a computer or sign a browser in;
* ``devices``   tokens per computer: register, list, revoke;
* ``messages``  messages between members, and what is new to whom;
* ``app``       the tool service (knowledge, sharing, messages, devices) over MCP;
* ``web``       a page for a phone, where each member sees what that member may read;
* ``backup``    dump, verify, rotate, test a restore, and tell someone when it fails;
* ``host``      install, upgrade and check the machine; ``cli`` is ``agentloom-team-server``.

Every member is equal: the server itself is the store's owner (its instance id is the team id), so
nobody's knowledge, messages or sessions are readable by an administrator through any tool or page.
"""
