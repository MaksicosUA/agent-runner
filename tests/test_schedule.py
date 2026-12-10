import unittest
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from agent_runner.schedule import parse_cron, last_slot, next_slot

K = ZoneInfo("Europe/Kyiv")


def k(*args, fold=0):
    return datetime(*args, tzinfo=K, fold=fold)


class ScheduleTests(unittest.TestCase):
    def test_table_cases(self):
        cases = [
            ("0 9 * * *", k(2026, 12, 10, 10, 0), k(2026, 12, 10, 9, 0), k(2026, 12, 11, 9, 0)),
            ("0 9 * * *", k(2026, 12, 10, 9, 0), k(2026, 12, 10, 9, 0), k(2026, 12, 11, 9, 0)),
            ("30 9 * * 1-5", k(2026, 12, 12, 12, 0), k(2026, 12, 11, 9, 30), k(2026, 12, 14, 9, 30)),
            ("*/15 * * * *", k(2026, 12, 10, 10, 7), k(2026, 12, 10, 10, 0), k(2026, 12, 10, 10, 15)),
            ("0 0 1 * 1", k(2026, 12, 2, 12, 0), k(2026, 12, 1, 0, 0), k(2026, 12, 7, 0, 0)),
            ("0 0 29 2 *", k(2026, 12, 10, 12, 0), k(2024, 2, 29, 0, 0), k(2028, 2, 29, 0, 0)),
            ("30 3 * * *", k(2026, 3, 29, 12, 0), k(2026, 3, 28, 3, 30), k(2026, 3, 30, 3, 30)),
            ("30 3 * * *", k(2026, 3, 28, 12, 0), k(2026, 3, 28, 3, 30), k(2026, 3, 30, 3, 30)),
            ("30 3 * * *", k(2026, 10, 25, 3, 45, fold=1), k(2026, 10, 25, 3, 30), k(2026, 10, 26, 3, 30)),
            ("30 3 * * *", k(2026, 10, 25, 3, 31), k(2026, 10, 25, 3, 30), k(2026, 10, 26, 3, 30)),
            ("30 3 * * *", k(2026, 10, 25, 3, 20, fold=1), k(2026, 10, 25, 3, 30), k(2026, 10, 26, 3, 30)),
            ("30 3 * * *", k(2026, 10, 25, 3, 20), k(2026, 10, 24, 3, 30), k(2026, 10, 25, 3, 30)),
        ]
        for expr, now, exp_last, exp_next in cases:
            with self.subTest(expr=expr, now=now):
                spec = parse_cron(expr)
                last = last_slot(spec, now, K)
                next_ = next_slot(spec, now, K)
                self.assertEqual(last, exp_last)
                self.assertEqual(last.utcoffset(), exp_last.utcoffset())
                self.assertEqual(next_, exp_next)
                self.assertEqual(next_.utcoffset(), exp_next.utcoffset())

    def test_no_slot_for_impossible_date(self):
        spec = parse_cron("0 0 31 2 *")
        self.assertIsNone(last_slot(spec, k(2026, 12, 10, 12, 0), K))
        self.assertIsNone(next_slot(spec, k(2026, 12, 10, 12, 0), K))

    def test_dow_7_equals_0(self):
        self.assertEqual(parse_cron("0 8 * * 7"), parse_cron("0 8 * * 0"))

    def test_parse_complex_fields(self):
        spec = parse_cron("0,30 9-17/4 * * *")
        self.assertEqual(spec.minutes, frozenset({0, 30}))
        self.assertEqual(spec.hours, frozenset({9, 13, 17}))

    def test_parse_step_from_value(self):
        spec = parse_cron("5/20 * * * *")
        self.assertEqual(spec.minutes, frozenset({5, 25, 45}))
        self.assertEqual(parse_cron("55/1 * * * *").minutes, frozenset(range(55, 60)))
        self.assertEqual(parse_cron("0 22/1 * * *").hours, frozenset({22, 23}))
        self.assertEqual(parse_cron("7 * * * *").minutes, frozenset({7}))

    def test_restricted_flags(self):
        self.assertFalse(parse_cron("0 9 * * *").dom_restricted)
        self.assertFalse(parse_cron("0 9 * * *").dow_restricted)
        self.assertTrue(parse_cron("0 0 1 * *").dom_restricted)
        self.assertFalse(parse_cron("0 0 1 * *").dow_restricted)
        self.assertFalse(parse_cron("30 9 * * 1-5").dom_restricted)
        self.assertTrue(parse_cron("30 9 * * 1-5").dow_restricted)

    def test_invalid_expressions(self):
        invalids = [
            "", "* * * *", "* * * * * *", "@daily",
            "60 * * * *", "* 24 * * *", "* * 0 * *", "* * 32 * *",
            "* * * 0 *", "* * * 13 *", "* * * * 8",
            "*/0 * * * *", "5-1 * * * *", "1,,2 * * * *", "1, * * * *",
            "-1 * * * *", "1.5 * * * *", "* * * * MON", "* * * JAN *",
            "０ * * * *",
        ]
        for expr in invalids:
            with self.subTest(expr=expr):
                with self.assertRaises(ValueError):
                    parse_cron(expr)

    def test_naive_now_raises(self):
        naive = datetime(2026, 12, 10, 10, 0)
        spec = parse_cron("0 9 * * *")
        with self.assertRaises(ValueError):
            last_slot(spec, naive, K)
        with self.assertRaises(ValueError):
            next_slot(spec, naive, K)

    def test_slot_properties(self):
        spec = parse_cron("0 9 * * *")
        now = k(2026, 12, 10, 10, 0)
        last = last_slot(spec, now, K)
        next_ = next_slot(spec, now, K)
        for dt in (last, next_):
            self.assertIs(dt.tzinfo, K)
            self.assertEqual(dt.second, 0)
            self.assertEqual(dt.microsecond, 0)
            self.assertEqual(dt.fold, 0)

    def test_utc_now_works(self):
        spec = parse_cron("0 9 * * *")
        now_utc = datetime(2026, 12, 10, 8, 0, tzinfo=timezone.utc)
        self.assertEqual(last_slot(spec, now_utc, K), k(2026, 12, 10, 9, 0))

    def test_next_slot_is_never_in_the_past(self):
        spec = parse_cron("*/10 * * * *")
        base = k(2026, 10, 25, 2, 50).astimezone(timezone.utc)
        for i in range(140):
            now = base + timedelta(minutes=i)
            with self.subTest(i=i, now=now):
                next_ = next_slot(spec, now, K)
                last = last_slot(spec, now, K)
                self.assertGreater(next_.astimezone(timezone.utc), now)
                self.assertLessEqual(last.astimezone(timezone.utc), now)
