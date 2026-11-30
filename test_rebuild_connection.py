import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

import update_center_engine as connections
import wp_migrate_engine as remote_engine
import wp_rebuild as rebuild
from wp_server_migrate import BulkMigration


class FakeClient:
    def __init__(self):
        self.active = True

    def get_transport(self):
        return self

    def is_active(self):
        return self.active


class FakeOwner:
    created = []

    def __init__(self, *args, **kwargs):
        self.client = FakeClient()
        self.closed = False
        self.created.append(self)

    def connect(self, *args):
        return self.client

    def run(self, *args, **kwargs):
        return 0, "10", ""

    def close(self):
        self.closed = True
        self.client.active = False


class RebuildConnectionTests(unittest.TestCase):
    def setUp(self):
        FakeOwner.created = []
        self.server = {"host": "example.test", "ssh_port": 22, "ssh_priv_key": "test-key"}
        self.patches = [patch.object(connections, "_POOL", {}),
                        patch.object(connections, "_POOL_STATE", {"sweeper": True}),
                        patch.object(connections.wme, "Remote", FakeOwner)]
        for item in self.patches:
            item.start()
            self.addCleanup(item.stop)

    def test_health_preflight_and_workers_share_one_transport(self):
        health = rebuild.RebuildRemote(self.server)
        first = health.connect()
        health.close()
        barrier = threading.Barrier(4)

        def worker(_):
            remote = rebuild.RebuildRemote(self.server)
            try:
                connection = remote.connect()
                barrier.wait(timeout=5)
                return connection
            finally:
                remote.close()

        with ThreadPoolExecutor(max_workers=4) as executor:
            clients = list(executor.map(worker, range(4)))
        self.assertTrue(all(client is first for client in clients))
        self.assertEqual(len(FakeOwner.created), 1)
        self.assertFalse(FakeOwner.created[0].closed)

    def test_rebuild_source_and_destination_are_the_same_lease(self):
        with tempfile.TemporaryDirectory() as folder:
            bulk = rebuild.RebuildBulk({"server": self.server, "domains": ["example.test"], "work_root": folder})
            self.assertIs(bulk.src_conn(), bulk.dest_conn())
            bulk.close_thread_conns()
            self.assertEqual(len(FakeOwner.created), 1)
            self.assertIsNot(rebuild.RebuildBulk.src_conn, BulkMigration.src_conn)

    def test_dead_transport_is_replaced_once_and_reused(self):
        first = rebuild.RebuildRemote(self.server)
        first.connect()
        first.close()
        FakeOwner.created[0].client.active = False
        replacement = rebuild.RebuildRemote(self.server)
        replacement.connect()
        replacement.close()
        next_site = rebuild.RebuildRemote(self.server)
        next_site.connect()
        next_site.close()
        self.assertEqual(len(FakeOwner.created), 2)
        self.assertTrue(FakeOwner.created[0].closed)

    def test_atomic_write_uses_a_command_channel_without_sftp(self):
        remote = rebuild.RebuildRemote(self.server)
        with patch.object(remote, "run_input", return_value=(0, "", "")) as run:
            self.assertTrue(remote.write_file("/home/test/a file.php", "payload", owner="test:test"))
        command, payload = run.call_args.args
        self.assertEqual(payload, "payload")
        self.assertIn("mv -f", command)
        self.assertIn("chown 'test:test'", command)
        self.assertFalse(run.call_args.kwargs["retry_on_drop"])
        self.assertIsNone(remote._sftp)

    def test_write_failure_is_not_reported_as_success(self):
        remote = rebuild.RebuildRemote(self.server)
        with patch.object(remote, "run_input", return_value=(1, "", "disk full")):
            with self.assertRaises(remote_engine.RemoteError):
                remote.write_file("/home/test/file", "payload")


if __name__ == "__main__":
    unittest.main()
