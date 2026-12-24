import os
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest
from pathlib import Path
from unittest import mock

PLUGIN_ROOT = Path(__file__).resolve().parents[1]
if str(PLUGIN_ROOT) not in sys.path:
    sys.path.insert(0, str(PLUGIN_ROOT))

from server.locks import LockTimeoutError, PageLock  # noqa: E402
from server.store import StateStore, normalize_page_id  # noqa: E402

PAGE_A = "a1b2c3d4e5f640008000000000000001"
PAGE_B = "a1b2c3d4e5f640008000000000000002"
DAY = 86400.0


def _child(code: str, *args: str) -> subprocess.Popen:
    prelude = f"import sys; sys.path.insert(0, {str(PLUGIN_ROOT)!r})\n"
    return subprocess.Popen([sys.executable, "-c", prelude + textwrap.dedent(code), *args],
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)


class StoreTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.data_dir = Path(self._tmp.name)
        self.store = StateStore(self.data_dir)

    def tearDown(self):
        self.store.close()
        self._tmp.cleanup()

    def test_pragmas_and_schema(self):
        conn = self.store._conn
        self.assertEqual(conn.execute("PRAGMA journal_mode").fetchone()[0], "wal")
        self.assertEqual(conn.execute("PRAGMA busy_timeout").fetchone()[0], 5000)
        self.assertEqual(conn.execute("PRAGMA synchronous").fetchone()[0], 1)
        self.assertEqual(conn.execute("PRAGMA foreign_keys").fetchone()[0], 1)
        pk = sorted((row[5], row[1]) for row in conn.execute("PRAGMA table_info(snapshots)") if row[5])
        self.assertEqual(pk, [(1, "page_id"), (2, "rev")])
        self.assertEqual(self.store.get_meta("schema_version"), "1")
        self.assertTrue((self.data_dir / "state.db").exists())

    def test_normalize_page_id(self):
        uuid = "a1b2c3d4-e5f6-4000-8000-000000000001"
        for raw in (PAGE_A, PAGE_A.upper(), uuid,
                    f"https://www.notion.so/My-Cafe-Page-{PAGE_A}?pvs=4",
                    f"https://app.notion.com/p/{PAGE_A}",
                    f"https://www.notion.so/ws/{PAGE_B}?v=abc&p={PAGE_A}"):
            self.assertEqual(normalize_page_id(raw), PAGE_A, raw)
        with self.assertRaises(ValueError):
            normalize_page_id("title:something")

    def test_meta_and_pages(self):
        self.store.set_meta("k", "v1")
        self.store.set_meta("k", "v2")
        self.assertEqual(self.store.get_meta("k"), "v2")
        self.assertIsNone(self.store.get_meta("missing"))
        page = self.store.upsert_page(PAGE_A, title="설계 문서", url="https://www.notion.so/x")
        self.assertEqual(page["rest_access"], "unknown")
        page = self.store.upsert_page(f"https://www.notion.so/{PAGE_A}", latest_rev="a1b2c3d4e5f6",
                                      rest_access="write")
        self.assertEqual((page["title"], page["latest_rev"], page["rest_access"]),
                         ("설계 문서", "a1b2c3d4e5f6", "write"))
        with self.assertRaises(ValueError):
            self.store.upsert_page(PAGE_A, rest_access="bogus")
        self.store.upsert_page(PAGE_B, title="설계 문서 v2")
        self.assertEqual([p["page_id"] for p in self.store.find_pages_by_title("설계 문서")], [PAGE_A])
        self.assertEqual({p["page_id"] for p in self.store.find_pages_by_title("설계")}, {PAGE_A, PAGE_B})
        self.assertEqual(self.store.find_pages_by_title("nothing"), [])

    def test_snapshot_composite_key_across_pages(self):
        for page in (PAGE_A, PAGE_B):
            self.store.put_snapshot(page, "samerev00001", "rest", "# same\n", handles={"h": {"raw_url": page}})
        a = self.store.get_snapshot(PAGE_A, "samerev00001")
        b = self.store.get_snapshot(PAGE_B, "samerev00001")
        self.assertEqual(a["handles"]["h"]["raw_url"], PAGE_A)
        self.assertEqual(b["handles"]["h"]["raw_url"], PAGE_B)
        self.assertEqual(a["char_len"], len("# same\n"))

    def test_native_rest_upgrade_and_no_downgrade(self):
        rev = "rev000000001"
        self.assertEqual(self.store.put_snapshot(PAGE_A, rev, "native", "body", handles={"h": "native-url"},
                                                 has_transcript=True), "native")
        self.assertEqual(self.store.put_snapshot(PAGE_A, rev, "rest", "body", handles={"h": "fresh-s3"}), "rest")
        snap = self.store.get_snapshot(PAGE_A, rev)
        self.assertEqual((snap["source"], snap["handles"]), ("rest", {"h": "fresh-s3"}))
        self.assertFalse(snap["has_transcript"])
        self.assertEqual(self.store.put_snapshot(PAGE_A, rev, "native", "body", handles={"h": "native-again"}), "rest")
        snap = self.store.get_snapshot(PAGE_A, rev)
        self.assertEqual((snap["source"], snap["handles"]), ("rest", {"h": "fresh-s3"}))

    def test_latest_snapshot(self):
        self.store.put_snapshot(PAGE_A, "r1", "rest", "one", created_at=100)
        self.store.put_snapshot(PAGE_A, "r2", "rest", "two", created_at=200)
        self.assertEqual(self.store.get_latest_snapshot(PAGE_A)["rev"], "r2")
        self.store.upsert_page(PAGE_A, latest_rev="r1")
        self.assertEqual(self.store.get_latest_snapshot(PAGE_A)["rev"], "r1")
        self.assertIsNone(self.store.get_latest_snapshot(PAGE_B))

    def test_checkouts_and_receipts(self):
        self.store.add_checkout("co1", PAGE_A, "r1", self.data_dir / "checkouts" / "co1.md")
        self.assertEqual(len(self.store.list_unpushed_checkouts(PAGE_A)), 1)
        self.store.mark_checkout_pushed("co1")
        self.assertIsNotNone(self.store.get_checkout("co1")["pushed_at"])
        self.assertEqual(self.store.list_unpushed_checkouts(), [])
        self.store.add_receipt("rc1", PAGE_A, "r1", "r2", [{"op": "find"}], ["s2"])
        receipt = self.store.get_receipt("rc1")
        self.assertEqual((receipt["ops_summary"], receipt["auto_merged"]), ([{"op": "find"}], ["s2"]))

    def test_lazy_gc(self):
        now = time.time()
        old = now - 10 * DAY
        for i in range(8):
            self.store.put_snapshot(PAGE_A, f"old{i}", "rest", f"v{i}", created_at=old + i)
        self.store.put_snapshot(PAGE_A, "recent", "rest", "r", created_at=now - 3600)
        self.store.put_snapshot(PAGE_A, "recent2", "rest", "r2", created_at=now - 1800)
        # Unpushed checkout pins an old snapshot that would otherwise be collected.
        checkouts = self.data_dir / "checkouts"
        checkouts.mkdir()
        unpushed_file = checkouts / "co_open.md"
        unpushed_file.write_text("x", encoding="utf-8")
        self.store.add_checkout("co_open", PAGE_A, "old0", unpushed_file, created_at=old)
        pushed_file = checkouts / "co_done.md"
        pushed_file.write_text("x", encoding="utf-8")
        self.store.add_checkout("co_done", PAGE_A, "old1", pushed_file, created_at=old)
        self.store.mark_checkout_pushed("co_done", pushed_at=old)
        self.store.add_receipt("rc_old", PAGE_A, "a", "b", [], [], created_at=now - 31 * DAY)
        self.store.add_receipt("rc_new", PAGE_A, "a", "b", [], [], created_at=now - DAY)
        for i in range(6):
            self.store.put_snapshot(PAGE_B, f"b{i}", "rest", f"b{i}", created_at=old + i)

        self.assertTrue(self.store.maybe_gc(now=now))
        revs_a = set(self.store.list_snapshot_revs(PAGE_A))
        self.assertEqual(revs_a, {"recent", "recent2", "old7", "old6", "old5", "old0"})
        self.assertEqual(set(self.store.list_snapshot_revs(PAGE_B)), {"b1", "b2", "b3", "b4", "b5"})
        self.assertTrue(unpushed_file.exists())
        self.assertIsNotNone(self.store.get_checkout("co_open"))
        self.assertFalse(pushed_file.exists())
        self.assertIsNone(self.store.get_checkout("co_done"))
        self.assertIsNone(self.store.get_receipt("rc_old"))
        self.assertIsNotNone(self.store.get_receipt("rc_new"))
        self.assertFalse(self.store.maybe_gc(now=now + 60))
        self.assertTrue(self.store.maybe_gc(now=now + 3601))

    def test_gc_downloads(self):
        now = time.time()
        old_dir = self.store.downloads_dir / PAGE_A / "oldrev"
        mixed_dir = self.store.downloads_dir / PAGE_B / "rev"
        for folder in (old_dir, mixed_dir):
            folder.mkdir(parents=True)
            (folder / "old.html").write_text("x", encoding="utf-8")
            os.utime(folder / "old.html", (now - 8 * DAY, now - 8 * DAY))
        (mixed_dir / "new.html").write_text("x", encoding="utf-8")
        with mock.patch("server.store.GC_TIME_BUDGET_SEC", -1):
            self.store.maybe_gc(now=now, force=True)
        self.assertTrue((old_dir / "old.html").exists())
        with mock.patch("server.store.GC_TIME_BUDGET_SEC", 30):
            self.store.maybe_gc(now=now, force=True)
        self.assertFalse((self.store.downloads_dir / PAGE_A).exists())
        self.assertEqual([p.name for p in mixed_dir.iterdir()], ["new.html"])
        with mock.patch("server.store.GC_TIME_BUDGET_SEC", 30):
            self.store.maybe_gc(now=now + 8 * DAY, force=True)
        self.assertEqual(list(self.store.downloads_dir.iterdir()), [])

    def test_blocked_until_is_monotonic_max(self):
        self.assertEqual(self.store.get_blocked_until(), 0.0)
        self.assertEqual(self.store.bump_blocked_until(1000.5), 1000.5)
        self.assertEqual(self.store.bump_blocked_until(500.0), 1000.5)
        self.assertEqual(self.store.get_blocked_until(), 1000.5)


class CrossProcessTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.data_dir = Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def test_blocked_until_shared_between_processes(self):
        target = time.time() + 42.0
        child = _child("""
            from server.store import StateStore
            s = StateStore(sys.argv[1]); s.bump_blocked_until(float(sys.argv[2])); s.close()
        """, str(self.data_dir), repr(target))
        out, err = child.communicate(timeout=60)
        self.assertEqual(child.returncode, 0, err)
        store = StateStore(self.data_dir)
        try:
            self.assertAlmostEqual(store.get_blocked_until(), target, places=3)
            store.bump_blocked_until(target + 10)
        finally:
            store.close()
        child = _child("""
            from server.store import StateStore
            s = StateStore(sys.argv[1]); print(repr(s.get_blocked_until())); s.close()
        """, str(self.data_dir))
        out, err = child.communicate(timeout=60)
        self.assertEqual(child.returncode, 0, err)
        self.assertAlmostEqual(float(out.strip()), target + 10, places=3)

    @unittest.skipUnless(sys.platform == "win32", "Windows file locks")
    def test_lock_held_by_other_process_times_out(self):
        locks_dir = self.data_dir / "locks"
        holder = _child("""
            import time
            from server.locks import PageLock
            with PageLock(sys.argv[1], sys.argv[2]):
                print("locked", flush=True)
                time.sleep(float(sys.argv[3]))
        """, str(locks_dir), PAGE_A, "3")
        try:
            self.assertEqual(holder.stdout.readline().strip(), "locked")
            start = time.monotonic()
            with self.assertRaises(LockTimeoutError) as ctx:
                with PageLock(locks_dir, PAGE_A, timeout_sec=0.5):
                    pass
            self.assertGreaterEqual(time.monotonic() - start, 0.45)
            self.assertIn("LOCK_TIMEOUT", str(ctx.exception))
            with PageLock(locks_dir, PAGE_B, timeout_sec=0.5):
                pass  # other pages are independent
            with PageLock(locks_dir, PAGE_A, timeout_sec=15) as lock:
                self.assertTrue(lock.locked)
        finally:
            holder.communicate(timeout=60)
        self.assertEqual(holder.returncode, 0)
        self.assertTrue((locks_dir / f"{PAGE_A}.lock").exists())

    @unittest.skipUnless(sys.platform == "win32", "Windows file locks")
    def test_lock_serializes_read_modify_write_across_processes(self):
        workers, rounds = 3, 15
        StateStore(self.data_dir).close()
        code = """
            import time
            from server.locks import PageLock
            from server.store import StateStore
            data_dir, page, rounds = sys.argv[1], sys.argv[2], int(sys.argv[3])
            store = StateStore(data_dir)
            for _ in range(rounds):
                with PageLock(store.locks_dir, page, timeout_sec=30):
                    value = int(store.get_meta("counter", "0"))
                    time.sleep(0.005)
                    store.set_meta("counter", value + 1)
                    rev = f"rev{value + 1:09d}"
                    store.put_snapshot(page, rev, "rest", f"body {value + 1}")
            store.close()
        """
        children = [_child(code, str(self.data_dir), PAGE_A, str(rounds)) for _ in range(workers)]
        for child in children:
            _, err = child.communicate(timeout=120)
            self.assertEqual(child.returncode, 0, err)
        store = StateStore(self.data_dir)
        try:
            self.assertEqual(store.get_meta("counter"), str(workers * rounds))
            self.assertEqual(len(store.list_snapshot_revs(PAGE_A)), workers * rounds)
        finally:
            store.close()


if __name__ == "__main__":
    unittest.main()
