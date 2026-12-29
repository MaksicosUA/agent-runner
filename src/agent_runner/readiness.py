"""Are the services a scheduled run needs answering right now?

A scheduled run that starts while the search service or the model server is down can only fail, and two
failures use up the slot. So `tick` asks first: `search_server.ready_url` in runner.yaml and `ready_url` of the
model profile name an address that answers 2xx once the service can work. A task whose services do not answer
is skipped without a run, and the next tick asks again. Without these settings nothing is checked.
"""

from collections.abc import Callable, Iterable, Mapping

import httpx2

PROBE_TIMEOUT = 3.0

Probe = Callable[[str], bool]


def answers(url: str, *, transport: httpx2.BaseTransport | None = None) -> bool:
    """True for a 2xx answer. A model server that is still loading says 503, so any other status is "not yet".

    No credentials are sent, proxies from the environment are ignored, redirects are not followed and the body
    is not read.
    """
    try:
        with httpx2.Client(timeout=PROBE_TIMEOUT, trust_env=False, follow_redirects=False,
                           transport=transport) as client, client.stream("GET", url) as response:
            return response.is_success
    except (httpx2.HTTPError, httpx2.InvalidURL):
        return False


def missing_services(services: Iterable[Mapping[str, str]], probe: Probe) -> list[list[str]]:
    """For each task's services (name to URL), the names that do not answer. Every address is asked once."""
    known: dict[str, bool] = {}
    result = []
    for wanted in services:
        for url in wanted.values():
            if url not in known:
                known[url] = probe(url)
        result.append([name for name, url in wanted.items() if not known[url]])
    return result
