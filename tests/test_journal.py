"""A3-10: run journals and the runner lock."""

from datetime import datetime, timedelta, timezone
import os
import stat
import unittest

from agent_runner.errors import RunnerBusy
from agent_runner.journal import RunJournal, runner_lock
from tests.helpers import make_sandbox

NOW = datetime(2026, 12, 10, 9, 0, tzinfo=timezone.utc)


def record(run_id: str, created: str, status: str = "succeeded", task: str = "tech-radar") -> dict:
    return {"run_id": run_id, "task": task, "status": status, "created_at": created, "finished_at": None, "error": None}


class JournalTests(unittest.TestCase):
    def setUp(self):
        self.sandbox = make_sandbox(self)
        self.journal = RunJournal(self.sandbox.paths.runs_dir)

    def test_reserve_gives_unique_ids_within_a_minute(self):
        ids = [self.journal.reserve("tech-radar", NOW) for _ in range(3)]
        self.assertEqual(ids, ["r-20261210-0900-tech-radar", "r-20261210-0900-tech-radar-2", "r-20261210-0900-tech-radar-3"])
        self.assertEqual(stat.S_IMODE(self.sandbox.paths.runs_dir.stat().st_mode), 0o700)
        self.assertEqual(self.journal.records(), [])  # reserved, not yet written

    def test_write_is_private_and_readable(self):
        self.journal.write(record("r-20261210-0900-tech-radar", NOW.isoformat()))
        path = self.sandbox.paths.runs_dir / "r-20261210-0900-tech-radar.json"
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        self.assertEqual(self.journal.read("r-20261210-0900-tech-radar")["status"], "succeeded")
        self.assertIsNone(self.journal.read("../../etc/passwd"))
        self.assertEqual([p.name for p in self.sandbox.paths.runs_dir.iterdir()], [path.name])  # no temp files left

    def test_records_newest_first_filtered_and_skipping_junk(self):
        self.journal.write(record("r-20261209-0900-tech-radar", "2026-12-09T09:00:00+00:00"))
        self.journal.write(record("r-20261210-0900-tech-radar", "2026-12-10T11:00:00+02:00"))
        self.journal.write(record("r-20261210-0905-jobs", "2026-12-10T09:05:00+00:00", task="jobs"))
        runs = self.sandbox.paths.runs_dir
        (runs / "r-20261210-1000-tech-radar.json").write_text("{broken", encoding="utf-8")
        (runs / "notes.json").write_text("{}", encoding="utf-8")
        (runs / "r-20261210-1100-tech-radar.json").write_text('{"run_id": "r-other"}', encoding="utf-8")
        os.symlink("/etc/hostname", runs / "r-20261210-1200-tech-radar.json")
        self.assertEqual([r["run_id"] for r in self.journal.records()],
                         ["r-20261210-0905-jobs", "r-20261210-0900-tech-radar", "r-20261209-0900-tech-radar"])
        self.assertEqual([r["run_id"] for r in self.journal.records("jobs")], ["r-20261210-0905-jobs"])

    def test_prune_removes_journals_older_than_90_days(self):
        self.journal.write(record("r-20260901-0900-tech-radar", "2026-09-01T09:00:00+00:00"))
        self.journal.write(record("r-20261201-0900-tech-radar", "2026-12-01T09:00:00+00:00"))
        old = self.sandbox.paths.runs_dir / "r-20260901-0900-tech-radar.json"
        stamp = (NOW - timedelta(days=91)).timestamp()
        os.utime(old, (stamp, stamp))
        self.assertEqual(self.journal.prune(NOW), 1)
        self.assertEqual([r["run_id"] for r in self.journal.records()], ["r-20261201-0900-tech-radar"])

    def test_close_unfinished(self):
        self.journal.write(record("r-20261210-0800-tech-radar", "2026-12-10T08:00:00+00:00", status="running"))
        self.journal.write(record("r-20261210-0700-tech-radar", "2026-12-10T07:00:00+00:00"))
        self.assertEqual(self.journal.close_unfinished(NOW), ["r-20261210-0800-tech-radar"])
        closed = self.journal.read("r-20261210-0800-tech-radar")
        self.assertEqual((closed["status"], closed["error"], closed["finished_at"]),
                         ("failed", "interrupted", "2026-12-10T09:00:00+00:00"))
        self.assertEqual(self.journal.read("r-20261210-0700-tech-radar")["status"], "succeeded")


class LockTests(unittest.TestCase):
    def test_second_holder_is_refused_and_lock_is_released(self):
        paths = make_sandbox(self).paths
        with runner_lock(paths):
            with self.assertRaises(RunnerBusy), runner_lock(paths):
                pass
        with runner_lock(paths):
            pass
        self.assertEqual(stat.S_IMODE((paths.locks_dir / "runner.lock").stat().st_mode), 0o600)


if __name__ == "__main__":
    unittest.main()
