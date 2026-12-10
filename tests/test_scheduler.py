"""A3-10: which slot is due for tick and status."""

import dataclasses
from datetime import datetime
import unittest
from zoneinfo import ZoneInfo

from agent_runner.domain import RunReason
from agent_runner.scheduler import slot_state, task_status
from tests.fakes import example_task

KYIV = ZoneInfo("Europe/Kyiv")
SLOT = datetime(2026, 12, 10, 9, 0, tzinfo=KYIV)  # tech-radar: "0 9 * * *"


def at(hour: int, minute: int = 0, day: int = 10) -> datetime:
    return datetime(2026, 12, day, hour, minute, tzinfo=KYIV)


def run(status: str, *, reason: str = "schedule", slot: datetime = SLOT, run_id: str = "r-1") -> dict:
    return {"run_id": run_id, "status": status, "reason": reason, "slot": slot.isoformat(), "finished_at": "x"}


class SlotStateTests(unittest.TestCase):
    def setUp(self):
        self.task = example_task()

    def test_slot_due_right_after_it_passed(self):
        state = slot_state(self.task, [], at(9, 10))
        self.assertTrue(state.due)
        self.assertEqual(state.reason, RunReason.SCHEDULE)
        self.assertEqual(state.slot, SLOT)
        self.assertEqual(state.next_slot, at(9, day=11))

    def test_late_run_is_a_catch_up_of_the_latest_slot_only(self):
        state = slot_state(self.task, [], at(8, day=12))  # PC was off for two slots
        self.assertEqual(state.reason, RunReason.CATCH_UP)
        self.assertEqual(state.slot, at(9, day=11))

    def test_done_after_success_or_partial(self):
        for status in ("succeeded", "partial"):
            with self.subTest(status):
                state = slot_state(self.task, [run(status)], at(10))
                self.assertEqual((state.due, state.skip), (False, "already_done"))

    def test_one_failure_retries_two_do_not(self):
        self.assertTrue(slot_state(self.task, [run("failed")], at(10)).due)
        state = slot_state(self.task, [run("failed", run_id="r-2"), run("failed")], at(10))
        self.assertEqual(state.skip, "already_done")

    def test_manual_runs_and_other_slots_do_not_count(self):
        records = [run("succeeded", reason="manual"), run("succeeded", slot=at(9, day=9))]
        self.assertTrue(slot_state(self.task, records, at(10)).due)

    def test_running_slot_is_skipped(self):
        self.assertEqual(slot_state(self.task, [run("running")], at(10)).skip, "already_running")

    def test_disabled_and_not_due(self):
        disabled = dataclasses.replace(self.task, enabled=False)
        self.assertEqual(slot_state(disabled, [], at(10)).skip, "disabled")
        never = dataclasses.replace(self.task, schedule="0 9 30 2 *")  # 30 February never comes
        self.assertEqual(slot_state(never, [], at(10)).skip, "not_due")

    def test_slot_compared_as_instant_not_text(self):
        utc_slot = run("succeeded")
        utc_slot["slot"] = SLOT.astimezone(ZoneInfo("UTC")).isoformat()
        self.assertEqual(slot_state(self.task, [utc_slot], at(10)).skip, "already_done")

    def test_task_status_shape(self):
        status = task_status(self.task, [run("failed")], at(10))
        self.assertEqual(status, {
            "id": "tech-radar", "title": self.task.title, "enabled": True, "schedule": "0 9 * * *",
            "timezone": "Europe/Kyiv", "model": "local-qwen", "next_slot": "2026-12-11T09:00:00+02:00",
            "missed_slot": "2026-12-10T09:00:00+02:00",
            "last_run": {"id": "r-1", "status": "failed", "finished_at": "x"},
        })
        self.assertIsNone(task_status(self.task, [run("succeeded")], at(10))["missed_slot"])


if __name__ == "__main__":
    unittest.main()
