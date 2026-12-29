"""Stage 1 of the posting check: is the page of a saved job still open? No language model takes part.

The rules, their sources and their limits are described in the Work Route repository, docs/vacancy-check. In short:

- closed: C1 the page is gone (404, 410), C2 `validThrough` has passed, C3 the visible text says so;
- doubtful: D1 the candidate pays, D2 the candidate forwards money, D3 the work is reshipping parcels;
- unknown: the page could not be read or is about something else, for example a list of jobs. A site that refuses
  is never a reason for doubt;
- open: none of these. It does not mean that the job is genuine.

Age, a hidden employer and the like are facts next to the verdict and never change it. Page text is untrusted
and leaves this module only as short quotes.
"""

from collections import Counter
from collections.abc import Callable, Iterable, Mapping
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timedelta, timezone
from html.parser import HTMLParser
import json
import re
from typing import Any, Literal
import unicodedata
from urllib.parse import urlsplit

from .page_fetch import Page

RULES = 1
QUOTE_LEN = 200
MAX_TEXT_BYTES = 20 * 1024
MIN_VISIBLE_CHARS = 200
Verdict = Literal["open", "closed", "doubtful", "unknown"]


@dataclass(frozen=True, slots=True)
class Reason:
    code: str
    quote: str = ""


@dataclass(frozen=True, slots=True)
class PostingCheck:
    verdict: Verdict
    url: str
    http: int | None = None
    problem: str | None = None
    reasons: tuple[Reason, ...] = ()
    facts: Mapping[str, Any] = field(default_factory=dict)
    text: str = ""  # of an open posting, for the local data set


# A whole sentence is matched, so that a quote makes sense and a negation next to the words is seen.
_CLOSED = re.compile(
    r"\b(?:job|position|vacancy|role|posting|listing|ad)\b[^.!?]{0,40}\b(?:is|has been|was)\s+(?:now\s+)?"
    r"(?:closed|filled(?! with)|expired|no longer (?:available|active|open|accepting))"
    r"|\bno longer (?:(?:accepting|reviewing|considering|taking) (?:new )?(?:applications|candidates)|available|active)\b"
    r"|\bapplications (?:are|have) (?:now )?closed\b"
    r"|вакансі[яюї]\b[^.!?]{0,30}(?:закрит|неактивн|не активн|неактуальн|більше не доступн|в архіві)"
    r"|ваканси[яюи]\b[^.!?]{0,30}(?:закрыт|неактивн|не активн|неактуальн|больше не доступн|в архиве)"
    r"|(?:stelle|stellenanzeige|position)\b[^.!?]{0,40}(?:nicht mehr (?:verfügbar|aktiv|ausgeschrieben)|bereits besetzt)",
    re.IGNORECASE)
_NOT_CLOSED = re.compile(r"\b(?:if|when|until|unless|once)\b|\b(?:якщо|коли|доки|если|когда|пока|falls|wenn|sobald)\b", re.IGNORECASE)
_DOUBTS = {
    "D1": re.compile(
        r"\b(?:registration|application|processing|training|onboarding|starter[- ]kit|background[- ]check) fee\b"
        r"|\byou (?:will )?(?:need|have|are required|must) (?:to )?(?:pay|purchase|buy)\b"
        r"|\b(?:refundable|security) deposit\b"
        r"|(?:реєстраційн|вступн|гарантійн)\w* внес|(?:потрібно|необхідно|треба) (?:буде )?(?:сплатити|оплатити|заплатити)"
        r"|(?:регистрационн|вступительн|гарантийн)\w* взнос|(?:нужно|необходимо|надо) (?:будет )?(?:оплатить|заплатить)"
        r"|\b(?:anmeldegebühr|bearbeitungsgebühr|vorkasse|kaution)\b", re.IGNORECASE),
    "D2": re.compile(
        r"\bdeposit (?:a|the|your) che(?:ck|que)\b|\b(?:forward|transfer|send) (?:the |part of the )?(?:money|funds)\b"
        r"|\bgift cards?\b[^.!?]{0,40}\b(?:buy|send|purchase|code)|\b(?:buy|purchase) gift cards?\b"
        r"|переказ\w* (?:кошт|грош)\w* (?:далі|іншим)|(?:перевод|пересыл)\w* (?:деньги|средства) (?:дальше|другим)", re.IGNORECASE),
    "D3": re.compile(
        r"\bre-?ship(?:ping)?\b[^.!?]{0,40}\b(?:packages?|parcels?|goods|items)\b"
        r"|\breceive (?:packages|parcels)\b[^.!?]{0,40}\b(?:at (?:your )?home|forward|resend)"
        r"|(?:пересила|пересыла|отправля|надсила)\w* (?:посилк|посылк)\w*", re.IGNORECASE),
}
_NEGATION = re.compile(
    r"\b(?:no|not|never|without|free|don't|doesn't|won't)\b|\b(?:не|без|ні|никогда|ніколи|безкоштовн\w*|бесплатн\w*)\b"
    r"|\b(?:kein\w*|nicht|nie|ohne|kostenlos\w*)\b", re.IGNORECASE)
_SENTENCE = re.compile(r"[^.!?\n]+[.!?]?")
_HIDDEN_TAGS = frozenset({"script", "style", "template", "noscript", "svg", "head"})
_VOID_TAGS = frozenset("area base br col embed hr img input link meta source track wbr".split())
_INLINE_TAGS = frozenset("a abbr b em font i mark small span strong sub sup u".split())
_HEADING = re.compile(r"<(title|h1)\b[^>]*>(.*?)</\1>", re.IGNORECASE | re.DOTALL)
_LD_JSON = re.compile(r"<script[^>]*application/ld\+json[^>]*>(.*?)</script>", re.IGNORECASE | re.DOTALL)


def check_page(page: Page, *, title: str, company: str, now: datetime) -> PostingCheck:
    """The verdict for one page. `title` and `company` come from the card."""
    if page.status in (404, 410):
        return PostingCheck("closed", page.url, page.status, reasons=(Reason("C1", f"HTTP {page.status}"),))
    if page.problem is not None or page.status is None:
        return PostingCheck("unknown", page.url, page.status, page.problem or "unreachable")
    if page.status != 200:
        return PostingCheck("unknown", page.url, page.status, "refused" if page.status in (401, 403, 429, 451) else "http_error")

    posting = _pick(job_postings(page.text), title)
    text = visible_text(page.text)
    if posting is None and len(text) < MIN_VISIBLE_CHARS:
        return PostingCheck("unknown", page.url, page.status, "unreadable")
    if posting is None and not _is_about(page.text, title):
        return PostingCheck("unknown", page.url, page.status, "another_page")

    facts = _facts(posting, company, now)
    until = _moment(posting.get("validThrough"), end_of_day=True) if posting else None
    if until is not None and until < now:
        return PostingCheck("closed", page.url, page.status, reasons=(Reason("C2", str(posting["validThrough"])[:40]),), facts=facts)
    quote = _find(_CLOSED, text, _NOT_CLOSED)
    if quote is not None:
        if until is None:
            return PostingCheck("closed", page.url, page.status, reasons=(Reason("C3", quote),), facts=facts)
        facts["closing_words"] = quote  # the machine-readable data says open: perhaps another job on the page

    body = _plain(str(posting.get("description") or "")) if posting else ""
    reasons = tuple(Reason(code, quote) for code, rule in _DOUBTS.items()
                    if (quote := _find(rule, body or text, _NEGATION)) is not None)
    kept = (body or text).encode("utf-8")[:MAX_TEXT_BYTES].decode("utf-8", errors="ignore")
    return PostingCheck("doubtful" if reasons else "open", page.url, page.status, reasons=reasons, facts=facts, text=kept)


def job_postings(source: str) -> list[dict[str, Any]]:
    """Every JobPosting object in the page's JSON-LD, also inside lists and @graph."""
    found: list[dict[str, Any]] = []
    for block in _LD_JSON.findall(source):
        try:
            queue: list[Any] = [json.loads(block.strip(), strict=False)]
        except (ValueError, RecursionError):
            continue
        while queue and len(found) < 100:
            item = queue.pop(0)
            if isinstance(item, list):
                queue += item
            elif isinstance(item, dict):
                kinds = item.get("@type")
                if "JobPosting" in (kinds if isinstance(kinds, list) else [kinds]):
                    found.append(item)
                else:
                    queue += [value for value in item.values() if isinstance(value, (dict, list))]
    return found


def visible_text(source: str) -> str:
    parser = _TextParser()
    try:
        parser.feed(source)
        parser.close()
    except (ValueError, AssertionError):
        pass  # a broken page: what was read so far
    lines = (" ".join(line.split()) for line in "".join(parser.parts).splitlines())
    return "\n".join(line for line in lines if line)


class _TextParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self._stack: list[tuple[str, bool]] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag not in _INLINE_TAGS:
            self.parts.append("\n")
        if tag in _VOID_TAGS:
            return
        given = dict(attrs)
        style = re.sub(r"\s+", "", given.get("style") or "").lower()
        hidden = (tag in _HIDDEN_TAGS or "hidden" in given or "display:none" in style
                  or (given.get("aria-hidden") or "").lower() == "true")
        self._stack.append((tag, hidden or self._hidden()))

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag not in _INLINE_TAGS:
            self.parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        if tag not in _INLINE_TAGS:
            self.parts.append("\n")
        for index in range(len(self._stack) - 1, -1, -1):
            if self._stack[index][0] == tag:
                del self._stack[index:]
                return

    def handle_data(self, data: str) -> None:
        if not self._hidden():
            self.parts.append(data)

    def _hidden(self) -> bool:
        return bool(self._stack) and self._stack[-1][1]


def _pick(postings: Iterable[dict[str, Any]], title: str) -> dict[str, Any] | None:
    """The posting the page is about. Several with none that fits the card's title mean a list of jobs."""
    postings = list(postings)
    if len(postings) <= 1:
        return postings[0] if postings else None
    wanted = _words(title)
    fitting = [item for item in postings if wanted and _words(_plain(str(item.get("title") or ""))) == wanted]
    return fitting[0] if len(fitting) == 1 else None


def _is_about(source: str, title: str) -> bool:
    """Without job data: at least half of the title's words stand in the page's title or main heading."""
    wanted = _words(title)
    headings = " ".join(visible_text(match[2]) for match in _HEADING.finditer(source))
    return bool(wanted) and 2 * len(wanted & _words(headings)) >= len(wanted)


def _facts(posting: Mapping[str, Any] | None, company: str, now: datetime) -> dict[str, Any]:
    if posting is None:
        return {}
    facts: dict[str, Any] = {}
    posted = _moment(posting.get("datePosted"))
    if posted is not None:
        facts["posted"] = posted.date().isoformat()
        facts["age_days"] = max(0, (now.date() - posted.date()).days)
    until = _moment(posting.get("validThrough"))
    if until is not None:
        facts["valid_through"] = until.date().isoformat()
    employer = posting.get("hiringOrganization")
    name = employer.get("name") if isinstance(employer, Mapping) else employer
    name = _short(_plain(name), 100) if isinstance(name, str) else ""
    if name:
        facts["employer"] = name
        known, shown = _words(company), _words(name)
        if known and shown and not (known <= shown or shown <= known):
            facts["employer_differs"] = True
    return facts


def _find(rule: re.Pattern[str], text: str, unless: re.Pattern[str]) -> str | None:
    """The first sentence the rule matches, unless the sentence also carries a word that turns its meaning."""
    for match in _SENTENCE.finditer(text):
        sentence = match[0].strip()
        found = rule.search(sentence)
        if found is None or unless.search(sentence):
            continue
        start = max(0, min(found.start() - QUOTE_LEN // 4, len(sentence) - QUOTE_LEN))
        return _short(sentence[start:start + QUOTE_LEN], QUOTE_LEN)
    return None


def _moment(value: Any, *, end_of_day: bool = False) -> datetime | None:
    """ISO 8601 date or date-time. A date alone or with midnight lasts until its end; without a zone it is UTC."""
    if not isinstance(value, str):
        return None
    value = value.strip()
    try:
        if len(value) == 10 or re.fullmatch(r"\d{4}-\d\d-\d\dT00:00(:00(\.0+)?)?(Z|[+-]00:?00)?", value):
            day = datetime.combine(date.fromisoformat(value[:10]), datetime.min.time(), timezone.utc)
            # The day ends last in UTC-12: a job is not called closed while its last day goes on somewhere.
            return day + timedelta(days=1, hours=12) if end_of_day else day
        moment = datetime.fromisoformat(value)
    except (ValueError, OverflowError):
        return None
    return moment if moment.tzinfo is not None else moment.replace(tzinfo=timezone.utc)


def _short(text: str, max_len: int) -> str:
    """One line without control and invisible characters. Not escaped: the app shows it as plain text."""
    text = "".join(" " if unicodedata.category(char).startswith("C") else char for char in text)
    return " ".join(text.split())[:max_len]


def _plain(source: str) -> str:
    return visible_text(source) if "<" in source else source


def _words(text: str) -> frozenset[str]:
    return frozenset(re.findall(r"\w+", text.casefold())) - {"не", "указано", "ltd", "llc", "inc", "gmbh"}


@dataclass(frozen=True, slots=True)
class SavedPosting:
    id: str
    title: str
    company: str
    url: str


def check_postings(cards: Iterable[SavedPosting], *, fetch: Callable[[str], Page], now: datetime,
                   among: Iterable[SavedPosting] | None = None, workers: int = 6) -> dict[str, PostingCheck]:
    """Check many cards: hosts in parallel, the pages of one host one after another. The result is by card id.

    A repeat is looked for among all cards in `among`, by default among the checked ones.
    """
    cards = list(cards)
    hosts: dict[str, list[SavedPosting]] = {}
    for card in cards:
        hosts.setdefault(urlsplit(card.url).netloc.lower(), []).append(card)

    def one_host(group: list[SavedPosting]) -> list[tuple[str, PostingCheck]]:
        return [(card.id, one(card)) for card in group]

    def one(card: SavedPosting) -> PostingCheck:
        if not card.url:
            return PostingCheck("unknown", "", problem="no_link")
        try:
            return check_page(fetch(card.url), title=card.title, company=card.company, now=now)
        except Exception:  # one strange page must not cost the other cards their result
            return PostingCheck("unknown", card.url, problem="check_failed")

    with ThreadPoolExecutor(max_workers=workers) as pool:
        results = dict(pair for pairs in pool.map(one_host, hosts.values()) for pair in pairs)
    twins = Counter(key for card in (cards if among is None else among) for key in _twin_keys(card))
    for card in cards:
        if any(twins[key] > 1 for key in _twin_keys(card)):
            check = results[card.id]
            results[card.id] = replace(check, facts={**check.facts, "repeated": True})
    return {card.id: results[card.id] for card in cards}


def _twin_keys(card: SavedPosting) -> list[tuple[object, ...]]:
    """Two cards are one job when the title is the same and so is the company or the link."""
    title, company = _words(card.title), _words(card.company)
    return ([("company", title, company)] if company else []) + ([("link", title, card.url)] if card.url else [])
