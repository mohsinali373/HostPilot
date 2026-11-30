"""Record applied security measures in WP Toolkit's own database.

Runs on the cPanel server, sent there by the migration tool. WP Toolkit keeps
every security measure as a row in InstanceProperties and ships no CLI for
setting one, so after the tool writes WP Toolkit's vhost include the Security
tab still lists all twelve rules as "to apply". This writes the checker status
WP Toolkit would have written itself.

It only ever merges: whatever checkers are already recorded are kept, and only
the ones named on the command line are marked resolved. Nothing here overrides
WP Toolkit's own verdict - it re-checks each measure against the server and
flips any of them back if the rule is not really in place.

    python3 wpt_record_security.py <db> <instance-id> <json of {checker: status}>
"""
import json
import sqlite3
import sys

PROP = "securityCheckersStatus"


def main():
    if len(sys.argv) != 4:
        print("usage: wpt_record_security.py <db> <instance-id> <json>", file=sys.stderr)
        return 2
    db, instance, merge = sys.argv[1], int(sys.argv[2]), json.loads(sys.argv[3])

    con = sqlite3.connect(db, timeout=15)
    try:
        row = con.execute(
            "SELECT value FROM InstanceProperties WHERE instanceId=? AND name=?",
            (instance, PROP)).fetchone()
        current = {}
        if row and row[0]:
            try:
                current = json.loads(row[0])
            except ValueError:
                current = {}
        if not isinstance(current, dict):
            current = {}
        current.update(merge)
        con.execute(
            "INSERT INTO InstanceProperties (instanceId, name, value) VALUES (?, ?, ?) "
            "ON CONFLICT(instanceId, name) DO UPDATE SET value=excluded.value",
            (instance, PROP, json.dumps(current, separators=(",", ":"))))
        con.commit()
    finally:
        con.close()

    print("WPT_SEC_OK")
    return 0


if __name__ == "__main__":
    sys.exit(main())
