"""``agentloom-session-admin`` — manage session service tokens.

Run where the session database is reachable (the service host, or an operator
machine on the same network). The plaintext token is printed once, at issue or
rotate time; only its digest is stored.

    agentloom-session-admin token issue --agent my-agent --expires-days 180 --note "laptop"
    agentloom-session-admin token list [--agent my-agent]
    agentloom-session-admin token revoke <token_id>
    agentloom-session-admin token rotate <token_id>
"""

from __future__ import annotations

import argparse
import json
import sys
from typing import Optional

from agentloom_runtime.session.tokens import (
    KNOWN_SCOPES,
    SCOPE_AGENT,
    DbTokenStore,
    TokenStore,
)


def _issue(tokens: TokenStore, args: argparse.Namespace) -> int:
    scopes = frozenset(s.strip() for s in args.scopes.split(",") if s.strip())
    unknown = scopes - KNOWN_SCOPES
    if unknown:
        raise SystemExit(f"error: unknown scope(s): {', '.join(sorted(unknown))}")
    # Expiry is computed by the token store's clock (the database), not this machine's.
    plaintext, row = tokens.issue(args.agent, scopes, note=args.note, expires_days=args.expires_days)
    _print_new(plaintext, row.public(), args.json)
    return 0


def _rotate(tokens: TokenStore, args: argparse.Namespace) -> int:
    old = tokens.get(args.token_id)
    if old is None:
        raise SystemExit(f"error: no token {args.token_id}")
    # Issue first, then revoke: a failure in between leaves two valid tokens
    # (recoverable), never zero (locks the agent out).
    if args.expires_days:
        plaintext, row = tokens.issue(old.agent_id, old.scopes, note=old.note, expires_days=args.expires_days)
    else:
        # Keep the old absolute expiry; it was written with the store's clock.
        plaintext, row = tokens.issue(old.agent_id, old.scopes, expires_at=old.expires_at, note=old.note)
    tokens.revoke(old.token_id)
    _print_new(plaintext, row.public() | {"replaces": old.token_id}, args.json)
    return 0


def _print_new(plaintext: str, public: dict, as_json: bool) -> None:
    if as_json:
        print(json.dumps({"token": plaintext, **public}, indent=2, default=str))
        return
    print(f"token for {public['agent_id']} (id {public['token_id']}, scopes {','.join(public['scopes'])})")
    print("shown once — put it in the agent's .env as AGENTLOOM_SESSION_TOKEN:")
    print(f"  {plaintext}")


def main(argv: Optional[list[str]] = None, tokens: Optional[TokenStore] = None) -> int:
    from agentloom_runtime.config import load_env
    from agentloom_runtime.console import use_utf8

    use_utf8()
    parser = argparse.ArgumentParser(prog="agentloom-session-admin", description="Manage session service tokens.")
    sub = parser.add_subparsers(dest="area", required=True)
    tok = sub.add_parser("token").add_subparsers(dest="action", required=True)

    p = tok.add_parser("issue", help="issue a token for an agent")
    p.add_argument("--agent", required=True)
    p.add_argument("--scopes", default=SCOPE_AGENT, help="comma-separated: agent, admin")
    p.add_argument("--expires-days", type=int, default=None)
    p.add_argument("--note", default=None)
    p.add_argument("--json", action="store_true")

    p = tok.add_parser("list", help="list tokens (never shows secrets)")
    p.add_argument("--agent", default=None)
    p.add_argument("--json", action="store_true")

    p = tok.add_parser("revoke", help="revoke a token")
    p.add_argument("token_id")

    p = tok.add_parser("rotate", help="issue a replacement and revoke the old token")
    p.add_argument("token_id")
    p.add_argument("--expires-days", type=int, default=None)
    p.add_argument("--json", action="store_true")

    args = parser.parse_args(argv)
    if tokens is None:
        load_env()
        from agentloom_runtime.db import get_database_settings

        if get_database_settings().driver != "mysql":
            print("session service tokens live in MySQL; the local SQLite store has none.",
                  file=sys.stderr)
            return 2
        tokens = DbTokenStore()

    if args.action == "issue":
        return _issue(tokens, args)
    if args.action == "rotate":
        return _rotate(tokens, args)
    if args.action == "revoke":
        ok = tokens.revoke(args.token_id)
        print("revoked" if ok else "not found or already revoked")
        return 0 if ok else 1
    rows = [r.public() for r in tokens.list(args.agent)]
    if args.json:
        print(json.dumps(rows, indent=2, default=str))
    else:
        for r in rows:
            state = "revoked" if r["revoked_at"] else ("expires " + r["expires_at"] if r["expires_at"] else "active")
            print(f"{r['token_id']}  {r['agent_id']:<24} {','.join(r['scopes']):<12} {state}  last used {r['last_used_at'] or '-'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
