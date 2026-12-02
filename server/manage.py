"""
Server-side admin CLI. Run it over SSH:

    python manage.py gen-secret
    python manage.py create-admin alice
    python manage.py create-user bob
    python manage.py reset-password bob
    python manage.py list
"""

import argparse
import getpass
import sys

from dotenv import load_dotenv

load_dotenv()

import db  # noqa: E402
import security  # noqa: E402


def _prompt_password():
    while True:
        first = getpass.getpass("Password (blank to generate one): ")
        if not first:
            return security.generate_password(), True
        try:
            security.validate_password(first)
        except ValueError as exc:
            print(exc)
            continue
        if getpass.getpass("Repeat password: ") != first:
            print("Passwords do not match.")
            continue
        return first, False


def _create(username, role):
    db.init()
    try:
        username = security.validate_username(username)
    except ValueError as exc:
        sys.exit(str(exc))
    if db.user_by_name(username):
        sys.exit(f"User '{username}' already exists.")
    password, generated = _prompt_password()
    db.create_user(username, security.hash_password(password), role)
    print(f"Created {role} '{username}'.")
    if generated:
        print(f"Generated password: {password}")


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("gen-secret", help="print a new APP_SECRET for .env")
    for name in ("create-admin", "create-user", "reset-password", "delete-user"):
        sub.add_parser(name).add_argument("username")
    sub.add_parser("list", help="list accounts")
    args = parser.parse_args()

    if args.cmd == "gen-secret":
        print(security.generate_secret())
    elif args.cmd == "create-admin":
        _create(args.username, "admin")
    elif args.cmd == "create-user":
        _create(args.username, "user")
    elif args.cmd == "reset-password":
        db.init()
        user = db.user_by_name(args.username)
        if not user:
            sys.exit("No such user.")
        password, generated = _prompt_password()
        db.update_user(user["id"], password_hash=security.hash_password(password))
        db.delete_user_sessions(user["id"])
        print("Password updated; existing sessions were signed out.")
        if generated:
            print(f"Generated password: {password}")
    elif args.cmd == "delete-user":
        db.init()
        user = db.user_by_name(args.username)
        if not user:
            sys.exit("No such user.")
        if input(f"Delete '{user['username']}' and their data? Type the username to confirm: ") != user["username"]:
            sys.exit("Aborted.")
        db.delete_user(user["id"])
        from manager import wipe_user_data
        wipe_user_data(user["id"])
        print("Deleted. If the server is running, restart it to stop their bot.")
    elif args.cmd == "list":
        db.init()
        for u in db.list_users():
            print(f"{u['id']:>3}  {u['username']:<24} {u['role']:<6} {'active' if u['active'] else 'DISABLED'}")


if __name__ == "__main__":
    main()
