"""OpenAlex work-record adapter."""

from datetime import date, datetime, timezone
from hashlib import sha256
import json
from urllib.parse import parse_qs, urlencode, urlsplit

from diamond_feed.models import PaperRecord, ScholarlyPage
from diamond_feed.normalize import normalize_doi


WORKS_URL = "https://api.openalex.org/works"
_SELECT = "id,doi,title,display_name,type,publication_date,authorships,primary_location,abstract_inverted_index"
MAX_PAGE_SIZE = 100
# Without an API key OpenAlex rejects cursor paging after the first page
# (HTTP 401) but serves numbered pages within the first 10,000 matches.
PAGING_WINDOW = 10_000
_PAPER_TYPES = frozenset(
    {
        "article",
        "book-chapter",
        "conference-abstract",
        "dissertation",
        "letter",
        "preprint",
        "proceedings-article",
        "report",
        "review",
    }
)


def is_page_token(value: str) -> bool:
    """Whether a continuation is "*" or the count of results already examined."""
    return value == "*" or (
        1 <= len(value) <= 5 and value.isascii() and value.isdigit() and str(int(value)) == value
    )


def _search_value(query: str) -> str:
    # Commas separate OpenAlex filters, so they cannot appear inside the search value.
    return " ".join(query.replace(",", " ").split())


def checkpoint_prefix(query: str, keyed: bool) -> str:
    """Separate cursor/numbered walks and never reuse a cursor from a different search."""
    search = _search_value(query)
    if not keyed and search == "diamond":
        return ""  # Existing numbered diamond checkpoints are plain offsets.
    digest = sha256(search.encode()).hexdigest()[:16]
    return f"ta-v1:{digest}:{'cursor' if keyed else 'offset'}:"


def build_url(query: str, from_date: date, rows: int, cursor: str = "*", *, keyed: bool = False) -> str:
    """Build a credential-free URL using the transport's paging mode."""
    page_size = max(1, min(rows, MAX_PAGE_SIZE))
    params = {
        "filter": f"from_publication_date:{from_date.isoformat()},title_and_abstract.search:{_search_value(query)}",
        "per-page": page_size,
        "select": _SELECT,
    }
    if keyed:
        params["cursor"] = cursor
    else:
        if not is_page_token(cursor):
            raise ValueError("invalid OpenAlex page token")
        offset = 0 if cursor == "*" else int(cursor)
        if offset >= PAGING_WINDOW:
            raise ValueError("OpenAlex basic paging limit reached")
        # page * per-page must stay within 10,000. Pick the largest page starting
        # at the exact offset, even if this invocation's item budget has changed.
        max_size = min(page_size, PAGING_WINDOW - offset)
        size = next(n for n in range(max_size, 0, -1) if offset % n == 0)
        params.update({"per-page": size, "page": offset // size + 1})
    return f"{WORKS_URL}?{urlencode(params)}"


def reconstruct_abstract(index: dict[str, list[int]] | None) -> str:
    """Recreate an OpenAlex inverted-index abstract in position order."""
    if index is None:
        return ""
    if not isinstance(index, dict):
        raise ValueError("abstract inverted index must be an object")
    positions: list[tuple[int, str]] = []
    for word, offsets in index.items():
        if not isinstance(word, str) or not isinstance(offsets, list):
            raise ValueError("abstract inverted index has invalid entries")
        for position in offsets:
            if type(position) is not int or position < 0:
                raise ValueError("abstract inverted index has invalid offsets")
            positions.append((position, word))
    return " ".join(word for _, word in sorted(positions))


def _published_at(value: object) -> datetime:
    return datetime.fromisoformat(str(value)).replace(tzinfo=timezone.utc)


def _authors(value: object) -> list[str]:
    if not isinstance(value, list):
        return []
    result: list[str] = []
    for authorship in value:
        if not isinstance(authorship, dict):
            continue
        author = authorship.get("author")
        if isinstance(author, dict) and author.get("display_name"):
            result.append(str(author["display_name"]))
    return result


def _parse_payload(body: bytes) -> tuple[dict[str, object], list[object]]:
    payload = json.loads(body)
    if not isinstance(payload, dict) or not isinstance(payload.get("results"), list):
        raise ValueError("invalid OpenAlex response envelope")
    return payload, payload["results"]


def parse_response(body: bytes) -> list[PaperRecord]:
    """Parse OpenAlex JSON, ignoring individual incomplete records."""
    _, items = _parse_payload(body)
    records: list[PaperRecord] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        try:
            if item.get("type") not in _PAPER_TYPES:
                continue
            title = str(item.get("title") or item.get("display_name") or "").strip()
            publication_date = item.get("publication_date")
            source_id = str(item.get("id") or "").strip()
            if not title or not publication_date or not source_id:
                continue
            location = item.get("primary_location")
            location = location if isinstance(location, dict) else {}
            source = location.get("source")
            source = source if isinstance(source, dict) else {}
            records.append(
                PaperRecord(
                    title=title,
                    abstract=reconstruct_abstract(item.get("abstract_inverted_index")),
                    authors=_authors(item.get("authorships")),
                    journal=str(source.get("display_name") or ""),
                    published_at=_published_at(publication_date),
                    doi=normalize_doi(item.get("doi") if isinstance(item.get("doi"), str) else None),
                    url=str(location.get("landing_page_url") or source_id),
                    sources=["openalex"],
                    source_ids=[source_id],
                )
            )
        except (TypeError, ValueError):
            continue
    return records


def parse_page(body: bytes, *, keyed: bool = False, request_url: str | None = None) -> ScholarlyPage:
    """Parse the page, checking its position against the request when supplied."""
    payload, items = _parse_payload(body)
    meta = payload.get("meta")
    if not isinstance(meta, dict) or meta.get("timed_out"):
        raise ValueError("invalid OpenAlex pagination metadata")
    requested = parse_qs(urlsplit(request_url).query) if request_url is not None else {}
    if keyed:
        if "next_cursor" not in meta:
            raise ValueError("missing OpenAlex next cursor")
        cursor = meta["next_cursor"]
        if cursor is not None and (not isinstance(cursor, str) or not cursor or not items):
            raise ValueError("invalid OpenAlex next cursor")
        if cursor is None and requested.get("cursor", ["*"]) == ["*"]:
            count = meta.get("count")
            if type(count) is not int or count != len(items):
                raise ValueError("incomplete initial OpenAlex cursor page")
        return ScholarlyPage(parse_response(body), cursor, len(items))

    count, page, per_page = meta.get("count"), meta.get("page"), meta.get("per_page")
    if any(type(value) is not int for value in (count, page, per_page)) or count < 0 or page < 1 or per_page < 1:
        raise ValueError("invalid OpenAlex pagination metadata")
    if requested and (requested.get("page") != [str(page)] or
                      (page > 1 and requested.get("per-page") != [str(per_page)])):
        raise ValueError("OpenAlex response does not start at the requested page")
    examined = (page - 1) * per_page + len(items)
    if len(items) > per_page or (not items and examined < count):
        raise ValueError("incomplete OpenAlex page")
    return ScholarlyPage(parse_response(body), str(examined) if examined < count else None, len(items))
