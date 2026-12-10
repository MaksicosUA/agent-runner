import unittest

from agent_runner.bounds import ArgumentError, extract_arguments, search_arguments
from agent_runner.domain import SearchBounds, SearchHit, SearchResult
from agent_runner.ledger import UrlLedger

TASK = SearchBounds(
    time_range="week", topic="general", depth="basic", language="en", max_results=10,
    include_domains=("github.com", "arxiv.org"), exclude_domains=("pinterest.com",),
)


class SearchArgumentTests(unittest.TestCase):
    def test_model_cannot_widen(self):
        result = search_arguments(
            {
                "query": "  agent   frameworks ", "max_results": 50, "time_range": "year", "topic": "news",
                "depth": "advanced", "language": "de", "country": "us",
                "include_domains": ["evil.example", "docs.github.com"], "exclude_domains": ["Spam.example"],
                "include_raw_content": True,
            },
            TASK,
        )
        self.assertEqual(result, {
            "query": "agent frameworks",
            "max_results": 10,
            "time_range": "week",
            "topic": "general",
            "depth": "basic",
            "language": "en",
            "country": "us",
            "include_domains": ["docs.github.com"],
            "exclude_domains": ["pinterest.com", "spam.example"],
        })

    def test_model_can_narrow(self):
        result = search_arguments({"query": "q", "max_results": 3, "time_range": "day"}, TASK)
        self.assertEqual(result["max_results"], 3)
        self.assertEqual(result["time_range"], "day")

    def test_include_falls_back_to_task_list(self):
        result = search_arguments({"query": "q", "include_domains": ["evil.example"]}, TASK)
        self.assertEqual(result["include_domains"], ["github.com", "arxiv.org"])
        result = search_arguments({"query": "q"}, TASK)
        self.assertEqual(result["include_domains"], ["github.com", "arxiv.org"])

    def test_suffix_is_not_a_subdomain(self):
        result = search_arguments({"query": "q", "include_domains": ["evilgithub.com"]}, TASK)
        self.assertEqual(result["include_domains"], ["github.com", "arxiv.org"])

    def test_no_task_bounds(self):
        result = search_arguments(
            {"query": "q", "time_range": "month", "depth": "advanced", "include_domains": ["*.Example.org", "bad domain", 5]},
            SearchBounds(),
        )
        self.assertEqual(result, {
            "query": "q", "max_results": 5, "time_range": "month", "depth": "advanced",
            "include_domains": ["example.org"],
        })

    def test_defaults_and_ceiling(self):
        self.assertEqual(search_arguments({"query": "q"}, SearchBounds(max_results=3))["max_results"], 3)
        self.assertEqual(search_arguments({"query": "q"}, SearchBounds())["max_results"], 5)
        self.assertEqual(search_arguments({"query": "q", "max_results": 0}, SearchBounds())["max_results"], 1)
        self.assertEqual(search_arguments({"query": "q", "max_results": True}, SearchBounds())["max_results"], 5)

    def test_advanced_task_depth_is_a_ceiling(self):
        bounds = SearchBounds(depth="advanced")
        self.assertEqual(search_arguments({"query": "q"}, bounds)["depth"], "advanced")
        self.assertEqual(search_arguments({"query": "q", "depth": "basic"}, bounds)["depth"], "basic")

    def test_invalid_query(self):
        for arguments in ({}, {"query": ""}, {"query": "   "}, {"query": 5}, {"query": "x" * 401}):
            with self.assertRaises(ArgumentError):
                search_arguments(arguments, TASK)

    def test_error_does_not_echo_the_query(self):
        with self.assertRaises(ArgumentError) as ctx:
            search_arguments({"query": "secret " * 100}, TASK)
        self.assertNotIn("secret", str(ctx.exception))


class ExtractArgumentTests(unittest.TestCase):
    def setUp(self):
        self.ledger = UrlLedger()
        self.ledger.record_search(SearchResult(
            hits=(SearchHit(url="https://Example.org/a/", canonical_url="https://example.org/a", title="A"),), llm_text="",
        ))

    def test_only_ledger_urls_in_tool_spelling(self):
        result = extract_arguments({"urls": ["https://example.org/a", "http://EXAMPLE.org/a#x"]}, self.ledger)
        self.assertEqual(result, {"urls": ["https://Example.org/a/"], "max_chars_per_page": 4000})

    def test_unknown_url_is_refused(self):
        for urls in (["https://evil.example/?q=profile"], ["https://example.org/a", "https://evil.example/"], [5]):
            with self.assertRaises(ArgumentError) as ctx:
                extract_arguments({"urls": urls}, self.ledger)
            self.assertNotIn("evil", str(ctx.exception))

    def test_shape(self):
        self.assertEqual(extract_arguments({"urls": "https://example.org/a"}, self.ledger)["urls"], ["https://Example.org/a/"])
        for arguments in ({}, {"urls": []}, {"urls": ["https://example.org/a"] * 6}):
            with self.assertRaises(ArgumentError):
                extract_arguments(arguments, self.ledger)

    def test_page_chars_are_clamped(self):
        for asked, expected in ((100, 500), (99999, 8000), (6000, 6000), ("x", 4000)):
            result = extract_arguments({"urls": ["https://example.org/a"], "max_chars_per_page": asked}, self.ledger)
            self.assertEqual(result["max_chars_per_page"], expected)


if __name__ == "__main__":
    unittest.main()
