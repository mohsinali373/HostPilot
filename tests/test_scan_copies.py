"""Account Suspend / WordPress Manage: a site on several servers is scanned on each, and Cloudflare marks the live copy."""
import os
import unittest
from unittest.mock import patch

os.environ.setdefault("LICENCE_MONITOR", "0")
import web_app  # noqa: E402

SERVERS = [{"id": "s1", "name": "Kids 01", "host": "203.0.113.1", "token": "t", "port": 2087},
           {"id": "s2", "name": "Kids 02", "host": "203.0.113.2", "token": "t", "port": 2087}]


class Work:
    def plan(self, *a): pass
    def scope(self, *a): return self
    def operation(self, *a): return self
    def __enter__(self): return self
    def __exit__(self, *a): return False


def job():
    return {"rows": [], "results": [], "log": [], "work": Work()}


class ScanCopies(unittest.TestCase):
    def setUp(self):
        p = patch.object(web_app, "job_log", lambda *a, **k: None)
        p.start()
        self.addCleanup(p.stop)

    def test_picked_server(self):
        self.assertEqual(web_app._picked_servers({"server_id": "s2"}, SERVERS), [SERVERS[1]])
        self.assertEqual(web_app._picked_servers({}, SERVERS), SERVERS)

    def test_pasted_site_is_scanned_on_every_server_it_is_on(self):
        idx = {"a.com": [{"server_id": "s1", "host": "203.0.113.1"}, {"server_id": "s2", "host": "203.0.113.2"}]}
        seen = []

        def run_one(srv, doms, rcb, pcb):
            seen.append((srv["id"], tuple(doms)))
            for d in doms:
                rcb({"domain": d, "user": "u"})
        with patch.object(web_app.server_router, "build_domain_index", lambda *a, **k: idx):
            j = job()
            web_app._scoped_scan(j, SERVERS, [], ["a.com"], run_one, all_copies=True)
        self.assertEqual(sorted(seen), [("s1", ("a.com",)), ("s2", ("a.com",))])

    def test_live_copy_marked_only_for_duplicates(self):
        j = job()
        j["rows"] = [{"domain": "a.com", "server_id": "s1", "server": "Kids 01"},
                     {"domain": "a.com", "server_id": "s2", "server": "Kids 02"},
                     {"domain": "b.com", "server_id": "s1", "server": "Kids 01"}]
        with patch.object(web_app.server_router, "cf_origin_ip", lambda d, accs: "203.0.113.2"):
            n = web_app._mark_copies(j, SERVERS, [])
        self.assertEqual(n, 1)
        flags = {(r["domain"], r["server_id"]): (r["dup"], r["live"]) for r in j["rows"]}
        self.assertEqual(flags[("a.com", "s1")], (True, False))
        self.assertEqual(flags[("a.com", "s2")], (True, True))
        self.assertEqual(flags[("b.com", "s1")], (False, False))


if __name__ == "__main__":
    unittest.main()
