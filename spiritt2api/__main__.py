from __future__ import annotations

import argparse
import asyncio
import json
import os
from pathlib import Path

from .store import Store


def main():
    parser = argparse.ArgumentParser(prog="spiritt2api")
    parser.add_argument("--data-dir", type=Path, default=Path(os.getenv("SPIRITT_DATA_DIR", "data")))
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("inspect-registration")
    sub.add_parser("accounts")
    reg = sub.add_parser("register")
    reg.add_argument("--mailboxes", type=Path, required=True)
    reg.add_argument("--index", type=int, default=0)
    reg.add_argument("--timeout", type=int, default=900)
    login = sub.add_parser("login", help="One-time Google/Apple authorization and encrypted session import")
    login.add_argument("--provider", choices=("google", "apple"), required=True)
    login.add_argument("--no-open", action="store_true", help="Show instructions without opening a browser")
    imp = sub.add_parser("import-har", help="Verify and import ONLY Spiritt session cookies from a local HAR")
    imp.add_argument("--provider", choices=("google", "apple"), required=True)
    imp.add_argument("--file", type=Path, required=True)
    cookie = sub.add_parser("import-cookie", help="Verify a host-bound Spiritt workspace Cookie from a local file")
    cookie.add_argument("--provider", choices=("google", "apple"), required=True)
    cookie.add_argument("--origin", required=True)
    cookie.add_argument("--file", type=Path, required=True, help="Local single-line Cookie file; never put secrets in command arguments")
    chk = sub.add_parser("check-session")
    chk.add_argument("account_id")
    mail = sub.add_parser("mail-watch", help="Temporarily receive a Spiritt verification email")
    mail.add_argument("--mailboxes", type=Path, required=True)
    mail.add_argument("--index", type=int, default=0)
    mail.add_argument("--timeout", type=int, default=600)
    mail.add_argument("--interval", type=int, default=5)
    mail.add_argument("--since", type=float)
    server = sub.add_parser("serve")
    server.add_argument("--host", default="127.0.0.1")
    server.add_argument("--port", type=int, default=8787)
    server.add_argument("--ssl-certfile", type=Path, help="TLS certificate in PEM format")
    server.add_argument("--ssl-keyfile", type=Path, help="TLS private key in PEM format")
    sub.add_parser("selftest")
    args = parser.parse_args()
    if args.command == "inspect-registration":
        from .auth import inspect_registration
        print(json.dumps(asyncio.run(inspect_registration())))
        return
    if args.command == "serve":
        if bool(args.ssl_certfile) != bool(args.ssl_keyfile):
            parser.error("--ssl-certfile and --ssl-keyfile must be provided together")
        import uvicorn
        from .api import create_app
        uvicorn.run(create_app(args.data_dir), host=args.host, port=args.port,
                    ssl_certfile=str(args.ssl_certfile) if args.ssl_certfile else None,
                    ssl_keyfile=str(args.ssl_keyfile) if args.ssl_keyfile else None)
        return
    if args.command == "selftest":
        from .selftest import run
        run()
        return
    store = Store(args.data_dir)
    try:
        if args.command == "accounts":
            result = store.accounts()
        elif args.command == "register":
            from .bootstrap import register
            result = asyncio.run(register(store, args.mailboxes, args.index, args.timeout))
        elif args.command == "login":
            from .bootstrap import login
            result = asyncio.run(login(store, args.provider, open_browser=not args.no_open))
        elif args.command == "import-har":
            from .session_import import import_har
            result = asyncio.run(import_har(store, args.file, args.provider))
        elif args.command == "import-cookie":
            from .session_import import import_workspace_cookie
            if args.file.stat().st_size > 65536:
                raise ValueError("Cookie file exceeds 64 KiB")
            result = asyncio.run(import_workspace_cookie(store, args.file.read_text("utf-8-sig"), args.origin, args.provider))
        elif args.command == "check-session":
            from .auth import check_session
            result = asyncio.run(check_session(store, args.account_id))
        elif args.command == "mail-watch":
            from .mail_watch import watch
            result = asyncio.run(watch(store, args.mailboxes, index=args.index,
                                      timeout=args.timeout, interval=args.interval, since=args.since))
        print(json.dumps(result, ensure_ascii=False, indent=2))
    finally:
        store.close()


if __name__ == "__main__":
    main()
