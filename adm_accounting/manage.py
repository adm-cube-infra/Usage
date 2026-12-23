"""Offline operations for the existing portal administrator."""
import getpass
import sys

from .auth import initialize, password_policy, update_password
from .database import connect


def main():
    operation = sys.argv[1] if len(sys.argv) == 2 else ""
    if operation == "init":
        initialize()
    elif operation == "reset-password":
        first = getpass.getpass("New admin password: ")
        if first != getpass.getpass("Confirm password: ") or not password_policy(first):
            raise SystemExit("Passwords must match and contain 10–256 characters.")
        with connect("portal") as db, db.cursor() as cur:
            update_password(cur, "admin", first)
            db.commit()
        print("Password changed. Existing sessions revoked.")
    elif operation == "revoke-sessions":
        with connect("portal") as db, db.cursor() as cur:
            cur.execute("UPDATE portal_account SET generation=generation+1 WHERE name='admin'")
            cur.execute("DELETE FROM portal_session WHERE account='admin'")
            db.commit()
        print("Sessions revoked.")
    else:
        raise SystemExit("Use init, reset-password or revoke-sessions.")


if __name__ == "__main__":
    main()
