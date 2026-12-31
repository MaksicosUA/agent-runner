"""What a found link leads to: a single job, a list of jobs or a page about a person.

The prompt asks the model for links to a single job, and it does not always listen: a freelancer's profile and
lists of a job board became cards. These rules look only at the address and the titles, so they are cheap and the
same every time. They name a kind only on a clear sign; everything else is `unknown` and is not rejected.
"""

from enum import StrEnum
import re
from urllib.parse import parse_qsl, unquote, urlsplit


class LinkKind(StrEnum):
    PERSON = "person"  # a résumé, a candidate or a freelancer who looks for work
    JOB_LIST = "job_list"
    UNKNOWN = "unknown"


# A path segment that holds pages about people; the page itself follows it: /resumes/123/, /freelancer/42-name
_PEOPLE = frozenset({
    "resume", "resumes", "cv", "cvs", "freelancer", "freelancers", "candidate", "candidates", "rezume", "lebenslauf",
})
# Below one of these a word such as "candidate" is a part of a job address.
_JOBS = frozenset({
    "job", "jobs", "vacancy", "vacancies", "career", "careers", "position", "positions", "opening", "openings",
    "stellenangebote", "projekte", "project", "projects", "vakansii", "vakansiyi",
})
_PERSON_TITLE = re.compile(
    r"^\s*(?:резюме|curriculum vitae|lebenslauf)\b|\b(?:шукає|ищет) (?:роботу|работу)\b", re.IGNORECASE
)
# Search and filter fields of a list. Any other field may name one job (?gh_jid=4012345), so it decides nothing.
_FILTERS = frozenset({
    "search", "q", "query", "keyword", "keywords", "category", "categories", "exp", "experience", "remote", "city",
    "location", "country", "page", "sort", "tag", "tags", "skill", "skills", "level", "seniority", "type", "descr",
    "salary", "employment", "from", "utm_source", "utm_medium", "utm_campaign",
})
_LIST_SLUG = re.compile(r"-(?:jobs|vacancies)(?:-in-[a-z-]+)?$")
_LIST_SLUG_WORDS = 6  # a longer one is a job whose company is called "… Jobs"


def link_kind(url: str, *titles: str) -> LinkKind:
    parts = urlsplit(url)
    path = [unquote(segment).casefold() for segment in parts.path.split("/") if segment]
    below_jobs = False
    for number, segment in enumerate(path):
        if segment in _PEOPLE and not below_jobs and number + 1 < len(path):
            return LinkKind.PERSON
        below_jobs = below_jobs or segment in _JOBS
    if any(_PERSON_TITLE.search(title) for title in titles):
        return LinkKind.PERSON

    fields = {key.casefold() for key, _ in parse_qsl(parts.query, keep_blank_values=True)}
    if path and fields <= _FILTERS and not parts.fragment:
        last = path[-1]
        if last in _JOBS or _is_list_slug(last):
            return LinkKind.JOB_LIST
    return LinkKind.UNKNOWN


def _is_list_slug(slug: str) -> bool:
    if len(slug.split("-")) > _LIST_SLUG_WORDS or any(ch.isdigit() for ch in slug):
        return False
    return _LIST_SLUG.search(slug) is not None
