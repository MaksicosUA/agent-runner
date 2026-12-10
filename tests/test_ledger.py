"""A3-6: URL ledger of the run."""

import unittest

from agent_runner.domain import ExtractedPage, ExtractResult, SearchHit, SearchResult
from agent_runner.ledger import MAX_ENTRIES, UrlLedger, iso_date, match_key


def search(*hits: SearchHit) -> SearchResult:
    return SearchResult(hits=hits, llm_text="untrusted")


def hit(url: str, canonical: str | None = None, title: str = "T", published_at: str | None = None) -> SearchHit:
    return SearchHit(url=url, canonical_url=canonical or url, title=title, published_at=published_at)


class LedgerTests(unittest.TestCase):
    def setUp(self):
        self.ledger = UrlLedger()
        self.ledger.record_search(search(
            hit("https://Example.org/post/?utm_source=x", "https://example.org/post", "Post", "2026-12-05T10:00:00Z"),
            hit("http://docs.example.com:80/a/b/#intro", title="Docs"),
        ))

    def test_unknown_url(self):
        self.assertIsNone(self.ledger.lookup("https://example.org/other"))

    def test_lookup_by_returned_url_and_canonical_url(self):
        by_url = self.ledger.lookup("https://Example.org/post/?utm_source=x")
        by_canonical = self.ledger.lookup("https://example.org/post")
        self.assertIs(by_url, by_canonical)
        self.assertEqual(by_url.url, "https://Example.org/post/?utm_source=x")
        self.assertEqual(by_url.canonical_url, "https://example.org/post")
        self.assertEqual(by_url.published_at, "2026-12-05")

    def test_lenient_spellings_of_a_returned_url(self):
        for url in ("https://docs.example.com/a/b", "HTTP://DOCS.EXAMPLE.COM/a/b/", "http://docs.example.com:80/a/b#x"):
            with self.subTest(url=url):
                entry = self.ledger.lookup(url)
                self.assertIsNotNone(entry)
                self.assertEqual(entry.url, "http://docs.example.com:80/a/b/#intro")

    def test_path_case_and_query_matter(self):
        self.assertIsNone(self.ledger.lookup("https://docs.example.com/A/b"))
        self.assertIsNone(self.ledger.lookup("https://example.org/post?utm_source=y"))

    def test_extracted_pages_count_failed_urls_do_not(self):
        self.ledger.record_extract(ExtractResult(
            pages=(ExtractedPage(url="https://page.example/x", canonical_url="https://page.example/x"),),
            failed_urls=("https://failed.example/y",), llm_text="untrusted",
        ))
        self.assertIsNotNone(self.ledger.lookup("https://page.example/x"))
        self.assertIsNone(self.ledger.lookup("https://failed.example/y"))

    def test_non_web_urls_are_never_recorded(self):
        ledger = UrlLedger()
        ledger.record_search(search(
            hit("javascript:alert(1)"), hit("file:///etc/passwd"), hit("https://user:pw@evil.example/"),
            hit("https://bad host/"), hit("https://ok.example/\x00"), hit("https://" + "a" * 2050 + ".example/"),
        ))
        self.assertEqual(len(ledger), 0)

    def test_bad_canonical_url_falls_back_to_url(self):
        ledger = UrlLedger()
        ledger.record_search(search(hit("https://ok.example/x", canonical="javascript:x")))
        self.assertEqual(ledger.lookup("https://ok.example/x").canonical_url, "https://ok.example/x")
        self.assertIsNone(ledger.lookup("javascript:x"))

    def test_first_record_wins_and_duplicates_are_not_listed(self):
        self.ledger.record_search(search(hit("https://example.org/post", title="Other")))
        self.assertEqual(self.ledger.lookup("https://example.org/post").title, "Post")
        self.assertEqual(len(self.ledger), 2)

    def test_size_is_bounded(self):
        ledger = UrlLedger()
        ledger.record_search(search(*(hit(f"https://e.example/{n}") for n in range(MAX_ENTRIES + 5))))
        self.assertEqual(len(ledger), MAX_ENTRIES)


class HelperTests(unittest.TestCase):
    def test_match_key(self):
        self.assertEqual(match_key("https://Example.org:443/a/?q=1#f"), "example.org/a?q=1")
        self.assertEqual(match_key("http://example.org"), "example.org/")
        self.assertEqual(match_key("https://example.org:8443/"), "example.org:8443/")
        self.assertIsNone(match_key("https://example.org:99999/"))
        self.assertIsNone(match_key("ftp://example.org/"))

    def test_iso_date(self):
        self.assertEqual(iso_date("2026-12-05"), "2026-12-05")
        self.assertEqual(iso_date("2026-12-05 10:00"), "2026-12-05")
        self.assertIsNone(iso_date("2026-13-05"))
        self.assertIsNone(iso_date("05.12.2026"))
        self.assertIsNone(iso_date(None))


if __name__ == "__main__":
    unittest.main()
