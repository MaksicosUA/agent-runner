"""A4-8: the prompt-variant report. `build_report` is called directly; the CLI and the HTTP route are
exercised end to end on a sandbox."""

import contextlib
from datetime import date, datetime, timezone
import io
import json
import unittest

from agent_runner import cli
from agent_runner.errors import InvalidRequest
from agent_runner.journal import RunJournal
from agent_runner.report import build_report, parse_day
from tests.helpers import make_sandbox
from tests.test_server import ServerTestCase, TOKEN

NOW = datetime(2026, 12, 13, 18, 0, 0, tzinfo=timezone.utc)


def summary(**overrides) -> dict:
    base = {"items_proposed": 7, "items_accepted": 6, "items_rejected": 1, "duration_s": 276,
            "tokens_in": 26900, "tokens_out": 5980, "searches": 9, "turns": 4}
    base.update(overrides)
    return base


def detail(**overrides) -> dict:
    base = {"rejected": [{"reason": "duplicate"}], "accepted": [{"title": "Qwen4"}], "warnings": []}
    base.update(overrides)
    return base


def record(**overrides) -> dict:
    """One finished dry run of `tech-radar` on the task's main prompt."""
    base = {
        "run_id": "r-20261213-1002-tech-radar",
        "task": "tech-radar",
        "status": "succeeded",
        "dry_run": True,
        "created_at": "2026-12-13T10:02:11+02:00",
        "prompt": {"variant": None, "sha256": "a" * 64},
        "summary": summary(),
        "detail": detail(),
    }
    base.update(overrides)
    return base


class GroupingTests(unittest.TestCase):
    def test_one_group_per_prompt_text(self):
        records = [
            record(run_id="r-1"),
            record(run_id="r-2", created_at="2026-12-13T11:02:11+02:00",
                   prompt={"variant": "v3.3", "sha256": "b" * 64}),
            record(run_id="r-3", created_at="2026-12-13T12:02:11+02:00",
                   prompt={"variant": "v3.3", "sha256": "c" * 64}),
        ]
        groups = build_report(records, now=NOW)["groups"]
        self.assertEqual([group["variant"] for group in groups], [None, "v3.3", "v3.3"])
        self.assertEqual([group["prompt_sha256"] for group in groups], ["a" * 64, "b" * 64, "c" * 64])
        self.assertEqual([group["runs"] for group in groups], [1, 1, 1])

    def test_a_journal_older_than_the_prompt_field_lands_in_a_null_group(self):
        old = record(run_id="r-1")
        del old["prompt"]
        group = build_report([old], now=NOW)["groups"][0]
        self.assertIsNone(group["variant"])
        self.assertIsNone(group["prompt_sha256"])


class FilterTests(unittest.TestCase):
    def test_write_runs_are_left_out_unless_asked_for(self):
        records = [record(run_id="r-1"), record(run_id="r-2", dry_run=False)]
        self.assertEqual(build_report(records, now=NOW)["groups"][0]["runs"], 1)
        both = build_report(records, now=NOW, write_runs=True)["groups"][0]["runs"]
        self.assertEqual(both, 2)

    def test_unfinished_runs_never_count(self):
        records = [record(run_id="r-1"), record(run_id="r-2", status="queued"),
                   record(run_id="r-3", status="running")]
        self.assertEqual(build_report(records, now=NOW)["groups"][0]["runs"], 1)

    def test_task_keeps_one_task(self):
        records = [record(run_id="r-1"), record(run_id="r-2", task="jobs")]
        groups = build_report(records, now=NOW, task="tech-radar")["groups"]
        self.assertEqual([group["task"] for group in groups], ["tech-radar"])

    def test_since_and_until_use_the_records_own_offset_and_include_both_days(self):
        records = [record(run_id="r-1", created_at="2026-12-13T00:30:00+02:00")]  # 12 December in UTC
        self.assertEqual(build_report(records, now=NOW, since=date(2026, 12, 13))["groups"][0]["runs"], 1)
        self.assertEqual(build_report(records, now=NOW, until=date(2026, 12, 13))["groups"][0]["runs"], 1)
        self.assertEqual(build_report(records, now=NOW, since=date(2026, 12, 14))["groups"], [])
        self.assertEqual(build_report(records, now=NOW, until=date(2026, 12, 12))["groups"], [])


class MetricTests(unittest.TestCase):
    def test_metrics_come_from_completed_runs_only(self):
        records = [
            record(run_id="r-1", created_at="2026-12-13T10:00:00+02:00", status="failed",
                   error="model_http_error", summary=summary(items_accepted=0), detail=detail()),
            record(run_id="r-2", created_at="2026-12-13T11:00:00+02:00",
                   summary=summary(duration_s=276, tokens_in=26900)),
            record(run_id="r-3", created_at="2026-12-13T12:00:00+02:00",
                   summary=summary(duration_s=300, tokens_in=27340)),
        ]
        group = build_report(records, now=NOW)["groups"][0]
        self.assertEqual(group["runs"], 3)
        self.assertEqual(group["completed"], 2)
        self.assertEqual(group["errors"], {"model_http_error": 1})
        self.assertEqual(group["statuses"], {"succeeded": 2, "partial": 0, "failed": 1, "cancelled": 0})
        self.assertEqual(group["items"], {"proposed": 14, "accepted": 12, "rejected": 2, "accepted_per_run": 6.0})
        self.assertEqual(group["duration_s"], {"mean": 288.0, "median": 288, "max": 300})
        self.assertEqual(group["tokens_in"], {"mean": 27120.0, "median": 27120})
        self.assertEqual(group["run_ids"], ["r-1", "r-2", "r-3"])
        self.assertEqual(group["first_run"], "2026-12-13T10:00:00+02:00")
        self.assertEqual(group["last_run"], "2026-12-13T12:00:00+02:00")

    def test_a_median_between_two_runs_keeps_its_fraction(self):
        records = [record(run_id="r-1", summary=summary(duration_s=1)),
                   record(run_id="r-2", created_at="2026-12-13T11:00:00+02:00", summary=summary(duration_s=2))]
        self.assertEqual(build_report(records, now=NOW)["groups"][0]["duration_s"]["median"], 1.5)

    def test_rejected_by_reason_is_ordered_by_count_then_name(self):
        records = [
            record(run_id="r-1", detail=detail(rejected=[{"reason": "stale"}, {"reason": "duplicate"}])),
            record(run_id="r-2", created_at="2026-12-13T11:00:00+02:00",
                   detail=detail(rejected=[{"reason": "duplicate"}])),
        ]
        group = build_report(records, now=NOW)["groups"][0]
        self.assertEqual(list(group["rejected_by_reason"]), ["duplicate", "stale"])
        self.assertEqual(group["rejected_by_reason"], {"duplicate": 2, "stale": 1})

    def test_fewer_than_min_items_counts_runs(self):
        records = [
            record(run_id="r-1", detail=detail(warnings=["fewer accepted items than min_items: 1 < 3"])),
            record(run_id="r-2", created_at="2026-12-13T11:00:00+02:00", detail=detail(warnings=["other"])),
            record(run_id="r-3", created_at="2026-12-13T12:00:00+02:00",
                   detail=detail(warnings=["fewer accepted items than min_items"])),
        ]
        self.assertEqual(build_report(records, now=NOW)["groups"][0]["fewer_than_min_items"], 2)

    def test_accepted_titles_are_compared_case_insensitively_once_per_run(self):
        records = [
            record(run_id="r-1", created_at="2026-12-13T10:00:00+02:00",
                   detail=detail(accepted=[{"title": "Qwen4 "}, {"title": "qwen4"}, {"title": "Other"}])),
            record(run_id="r-2", created_at="2026-12-13T11:00:00+02:00",
                   detail=detail(accepted=[{"title": "qwen4"}])),
        ]
        titles = build_report(records, now=NOW)["groups"][0]["accepted_titles"]
        self.assertEqual(titles, [{"title": "Qwen4", "runs": 2}, {"title": "Other", "runs": 1}])


class EmptyGroupTests(unittest.TestCase):
    def test_a_group_of_only_failed_runs_has_null_metrics(self):
        records = [record(run_id="r-1", status="failed", error="model_http_error",
                          detail=detail(accepted=[{"title": "Qwen4"}]))]
        group = build_report(records, now=NOW)["groups"][0]
        self.assertEqual(group["completed"], 0)
        self.assertEqual(group["items"], {"proposed": None, "accepted": None, "rejected": None,
                                          "accepted_per_run": None})
        self.assertEqual(group["duration_s"], {"mean": None, "median": None, "max": None})
        self.assertEqual(group["tokens_in"], {"mean": None, "median": None})
        self.assertEqual(group["tokens_out"], {"mean": None, "median": None})
        self.assertIsNone(group["searches_mean"])
        self.assertIsNone(group["turns_mean"])
        self.assertEqual(group["rejected_by_reason"], {})
        self.assertEqual(group["fewer_than_min_items"], 0)
        self.assertEqual(group["accepted_titles"], [])


class MalformedTests(unittest.TestCase):
    def test_records_without_a_usable_identity_are_skipped(self):
        skipped = [
            ["not", "a", "record"],
            record(run_id=7),
            record(run_id="r-1", task=7),
            record(run_id="r-2", created_at="yesterday"),
            record(run_id="r-3", created_at="2026-12-13T10:00:00"),  # no offset
        ]
        self.assertEqual(build_report(skipped, now=NOW)["groups"], [])

    def test_a_field_of_the_wrong_type_counts_as_missing(self):
        records = [
            record(run_id="r-1", summary="nope", detail={"rejected": {"reason": "duplicate"}}),
            record(run_id="r-2", created_at="2026-12-13T11:00:00+02:00",
                   summary={"items_accepted": True}, detail={"accepted": "Qwen4"}),
        ]
        group = build_report(records, now=NOW)["groups"][0]
        self.assertEqual(group["runs"], 2)
        self.assertEqual(group["items"], {"proposed": 0, "accepted": 0, "rejected": 0, "accepted_per_run": 0.0})
        self.assertEqual(group["duration_s"], {"mean": None, "median": None, "max": None})
        self.assertEqual(group["rejected_by_reason"], {})
        self.assertEqual(group["accepted_titles"], [])


class DocumentTests(unittest.TestCase):
    def test_document_keys_and_empty_input(self):
        document = build_report([], now=NOW)
        self.assertEqual(list(document), ["generated_at", "filters", "untrusted", "groups"])
        self.assertEqual(document["generated_at"], NOW.isoformat(timespec="seconds"))
        self.assertEqual(document["filters"], {"task": None, "since": None, "until": None, "write_runs": False})
        self.assertEqual(document["untrusted"], ["groups[].accepted_titles"])
        self.assertEqual(document["groups"], [])

    def test_filters_are_reported_as_strings(self):
        document = build_report([record()], now=NOW, task="tech-radar", since=date(2026, 12, 1),
                                until=date(2026, 12, 31), write_runs=True)
        self.assertEqual(document["filters"], {"task": "tech-radar", "since": "2026-12-01",
                                               "until": "2026-12-31", "write_runs": True})

    def test_groups_are_ordered_by_task_then_first_run_then_variant(self):
        records = [
            record(run_id="r-1", task="jobs", created_at="2026-12-13T10:00:00+02:00"),
            record(run_id="r-2", created_at="2026-12-13T11:00:00+02:00",
                   prompt={"variant": "v3.3", "sha256": "b" * 64}),
            record(run_id="r-3", created_at="2026-12-13T11:00:00+02:00"),
        ]
        groups = build_report(records, now=NOW)["groups"]
        self.assertEqual([(group["task"], group["variant"]) for group in groups],
                         [("jobs", None), ("tech-radar", None), ("tech-radar", "v3.3")])


class ParseDayTests(unittest.TestCase):
    def test_a_plain_date(self):
        self.assertEqual(parse_day("2026-12-13", "since"), date(2026, 12, 13))

    def test_anything_else_is_refused(self):
        for text in ("13.12.2026", "2026-12-13T10:00", "", "2026-2-3", "2026-13-45"):
            with self.assertRaises(InvalidRequest) as caught:
                parse_day(text, "since")
        self.assertEqual(caught.exception.message, "since must be a date YYYY-MM-DD")


class ReportCliTests(unittest.TestCase):
    def setUp(self):
        self.sandbox = make_sandbox(self)
        self.paths = self.sandbox.paths
        self.runs = self.paths.runs_dir
        self.runs.mkdir(parents=True, exist_ok=True)

    def write(self, **overrides) -> None:
        RunJournal(self.runs).write(record(**overrides))

    def report(self, *argv: str) -> tuple[int, str]:
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.main(["--config-dir", str(self.paths.config_dir), "--state-dir", str(self.paths.state_dir),
                             "report", *argv])
        return code, out.getvalue()

    def test_one_group_from_the_journal(self):
        self.write(run_id="r-20261213-1002-tech-radar")
        code, text = self.report()
        self.assertEqual(code, 0)
        document = json.loads(text)
        self.assertEqual(len(document["groups"]), 1)
        group = document["groups"][0]
        self.assertEqual(group["task"], "tech-radar")
        self.assertEqual(group["runs"], 1)
        self.assertEqual(group["completed"], 1)
        self.assertEqual(group["items"]["accepted"], 6)

    def test_since_after_until_is_refused(self):
        code, _ = self.report("--since", "2026-12-14", "--until", "2026-12-13")
        self.assertEqual(code, 2)

    def test_a_bad_date_is_refused(self):
        code, _ = self.report("--since", "bad")
        self.assertEqual(code, 2)


class ReportHttpTests(ServerTestCase):
    def test_report_lists_groups(self):
        RunJournal(self.sandbox.paths.runs_dir).write(record(run_id="r-20261213-1002-tech-radar"))
        status, body = self.request("GET", "/report", token=TOKEN)
        self.assertEqual(status, 200)
        self.assertEqual(len(body["groups"]), 1)
        self.assertEqual(body["groups"][0]["task"], "tech-radar")

    def test_report_needs_a_token(self):
        self.assertEqual(self.request("GET", "/report", token=None)[0], 401)

    def test_bad_query_values_are_refused(self):
        for query in ("?write_runs=yes", "?since=bad", "?foo=1", "?task=Bad%20Id",
                      "?since=2026-12-14&until=2026-12-13"):
            self.assertEqual(self.request("GET", "/report" + query, token=TOKEN)[0], 400)

    def test_known_query_values_are_accepted(self):
        for query in ("?write_runs=true", "?write_runs=false", "?task=tech-radar", "?since=2026-12-01"):
            self.assertEqual(self.request("GET", "/report" + query, token=TOKEN)[0], 200)

    def test_other_methods_are_refused(self):
        self.assertEqual(self.request("POST", "/report", token=TOKEN)[0], 405)
