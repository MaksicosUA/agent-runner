"""Opening public pages: no local addresses, robots.txt, redirects, limits. No network: a mock transport."""

import ipaddress
import unittest

import httpx2

from agent_runner.page_fetch import MAX_BYTES, PageFetcher, Robots, is_public

PUBLIC = "93.184.215.14"


class FetchTests(unittest.TestCase):
    def setUp(self):
        self.now = 0.0
        self.waits = []
        self.requests = []
        self.names = {}

    def fetcher(self, routes: dict, *, robots: object = httpx2.Response(404)) -> PageFetcher:
        def handler(request):
            url = f"{request.url.scheme}://{request.headers['host']}{request.url.raw_path.decode()}"
            self.requests.append((url, request))
            answer = robots if url.endswith("/robots.txt") and url not in routes else routes[url]
            if isinstance(answer, Exception):
                raise answer
            return httpx2.Response(answer.status_code, headers=answer.headers, content=answer.content)

        def sleep(seconds):
            self.waits.append(seconds)
            self.now += seconds
        return PageFetcher(resolve=lambda host: self.names.get(host, [PUBLIC]), transport=httpx2.MockTransport(handler),
                           sleep=sleep, monotonic=lambda: self.now)

    def html(self, text="<p>ok</p>", status=200, **headers):
        return httpx2.Response(status, headers={"content-type": "text/html; charset=utf-8"} | headers, content=text.encode())

    def test_a_page_is_read_from_the_checked_address(self):
        fetcher = self.fetcher({"https://a.example/1?x=2": self.html("<p>привіт</p>")})
        page = fetcher.get("https://a.example/1?x=2")
        self.assertEqual((page.status, page.text, page.problem), (200, "<p>привіт</p>", None))
        request = self.requests[-1][1]
        self.assertEqual((request.url.host, request.extensions["sni_hostname"]), (PUBLIC, "a.example"))
        self.assertNotIn("cookie", request.headers)
        self.assertIn("posting-check", request.headers["user-agent"])

    def test_local_addresses_are_never_opened(self):
        fetcher = self.fetcher({})
        # One address of each kind, taken from its network: loopback, private, link-local, shared, multicast.
        networks = ("127.0.0.0/8", "172.17.0.0/16", "169.254.0.0/16", "100.64.0.0/10", "224.0.0.0/8", "fe80::/64")
        local = [str(ipaddress.ip_network(network)[1]) for network in networks]
        for address in [*local, "::1", "0.0.0.0", "::ffff:127.0.0.1"]:
            self.names["inner.example"] = [PUBLIC, address]
            with self.subTest(address):
                self.assertFalse(is_public(address))
                self.assertIsNotNone(PageFetcher.get(fetcher, "http://inner.example/").problem)
                fetcher._robots.clear()
        self.assertEqual(self.requests, [])
        self.assertTrue(is_public(PUBLIC))
        self.assertTrue(is_public(f"::ffff:{PUBLIC}"))

    def test_a_redirect_into_the_local_network_is_refused(self):
        self.names["inner.example"] = ["127.0.0.1"]
        fetcher = self.fetcher({"https://a.example/1": self.html(status=302, location="http://inner.example/admin")})
        self.assertIsNotNone(fetcher.get("https://a.example/1").problem)
        self.assertFalse(any("inner" in url for url, _ in self.requests))

    def test_bad_addresses(self):
        fetcher = self.fetcher({})
        login = "user:" + "word"
        for url in ("ftp://a.example/", "file:///etc/passwd", f"https://{login}@a.example/", "https://user@a.example/", "https://a.example:8080/", "https://", "x", "http://[bad"):
            with self.subTest(url):
                self.assertEqual(fetcher.get(url).problem, "bad_url")
        self.assertEqual(self.requests, [])

    def test_redirects_are_followed_a_few_times(self):
        routes = {f"https://a.example/{n}": self.html(status=301, location=f"/{n + 1}") for n in range(9)}
        self.assertEqual(self.fetcher(routes).get("https://a.example/0").problem, "redirects")
        routes["https://a.example/2"] = self.html("<p>end</p>")
        page = self.fetcher(routes).get("https://a.example/0")
        self.assertEqual((page.status, page.url), (200, "https://a.example/2"))

    def test_robots_rules_are_respected(self):
        rules = httpx2.Response(200, content=b"User-agent: *\nDisallow: /jobs/\nAllow: /jobs/public\n")
        fetcher = self.fetcher({"https://a.example/jobs/public/1": self.html()}, robots=rules)
        self.assertEqual(fetcher.get("https://a.example/jobs/42").problem, "robots")
        self.assertEqual(fetcher.get("https://a.example/jobs/public/1").status, 200)
        self.assertEqual(sum(url.endswith("robots.txt") for url, _ in self.requests), 1)  # read once

    def test_unreadable_robots_leave_the_site_alone(self):
        for answer in (httpx2.Response(500), httpx2.Response(429), httpx2.ConnectError("down")):
            fetcher = self.fetcher({"https://a.example/1": self.html()}, robots=answer)
            self.assertEqual(fetcher.get("https://a.example/1").problem, "unreachable")
        self.assertEqual(self.fetcher({"https://a.example/1": self.html()}, robots=httpx2.Response(403)).get("https://a.example/1").status, 200)

    def test_requests_to_one_host_are_spaced(self):
        fetcher = self.fetcher({f"https://{host}.example/{n}": self.html() for host in "ab" for n in (1, 2)})
        for url in ("https://a.example/1", "https://a.example/2"):
            fetcher.get(url)
        self.assertEqual(self.waits, [2.0, 2.0])
        fetcher.get("https://b.example/1")
        self.assertEqual(self.waits, [2.0, 2.0, 2.0])  # only between its own robots.txt and page

    def test_limits_and_failures(self):
        routes = {"https://a.example/big": self.html("x" * (MAX_BYTES + 1)), "https://a.example/pdf": httpx2.Response(200, headers={"content-type": "application/pdf"}, content=b"%PDF"),
                  "https://a.example/down": httpx2.ReadTimeout("slow"), "https://a.example/no": self.html(status=403), "https://a.example/gone": self.html(status=404)}
        fetcher = self.fetcher(routes)
        self.assertEqual([fetcher.get(url).problem for url in routes], ["too_large", "not_html", "unreachable", None, None])
        self.assertEqual(fetcher.get("https://a.example/no").status, 403)

    def test_json_only_when_asked_for(self):
        address = "https://a.example/list"
        fetcher = self.fetcher({address: httpx2.Response(200, headers={"content-type": "application/json"}, content=b"[]")})
        self.assertEqual(fetcher.get(address).problem, "not_html")
        self.assertEqual(fetcher.get(address, json=True).text, "[]")

    def test_unknown_host(self):
        def fail(host):
            raise OSError
        self.assertEqual(PageFetcher(resolve=fail).get("https://a.example/").problem, "unreachable")


class RobotsTests(unittest.TestCase):
    def test_matching(self):
        robots = Robots("User-agent: other\nDisallow: /\n\nUser-agent: *\nUser-agent: x\nDisallow: /*?page=\nDisallow: /*.pdf$\n"
                        "Disallow: /private # note\nAllow: /private/open\nDisallow: /private/open/no\nDisallow:\nSitemap: https://a.example/s.xml\n")
        for target, expected in {"/": True, "/a?page=2": False, "/a.pdf": False, "/a.pdf?x": True, "/private/x": False,
                                 "/private/open/1": True, "/private/open/no": False}.items():
            with self.subTest(target):
                self.assertIs(robots.allows(target), expected)

    def test_an_own_group_replaces_the_general_one(self):
        robots = Robots("User-agent: *\nDisallow: /\nUser-agent: posting-check\nDisallow: /x\n")
        self.assertEqual((robots.allows("/a"), robots.allows("/x")), (True, False))
        self.assertTrue(Robots("").allows("/a"))
        self.assertTrue(Robots("Disallow: /").allows("/a"))  # a rule without a group


if __name__ == "__main__":
    unittest.main()
