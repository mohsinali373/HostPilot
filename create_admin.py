"""Create a HostPilot admin account (first run, or a spare admin).

    python create_admin.py              asks for the username and the password (the password is not shown)
    python create_admin.py --reset NAME sets a new password for an existing account

Works on the same database the app uses (local SQLite by default, or MySQL from auth_db.json).
"""
import argparse
import getpass
import sys

import auth

MIN_PASSWORD = 8


def ask_password():
    while True:
        first = getpass.getpass("Password (at least %d characters): " % MIN_PASSWORD)
        if len(first) < MIN_PASSWORD:
            print("Too short, try again.")
            continue
        if getpass.getpass("Repeat the password: ") != first:
            print("The two passwords are different, try again.")
            continue
        return first


def main():
    parser = argparse.ArgumentParser(description="Create a HostPilot admin, or reset an account's password.")
    parser.add_argument("--reset", metavar="USERNAME", help="set a new password for this existing account")
    args = parser.parse_args()
    auth.ensure_seed()                         # opens / creates the database and its tables

    if args.reset:
        ok, msg = auth.set_password(args.reset, ask_password(), changed_by=args.reset, method="reset")
    else:
        name = input("Admin username: ").strip()
        ok, msg = auth.create_user(name, ask_password(), [], role="admin")
    print(msg)
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
