"""Collection orchestration and command-line entry point."""

import argparse
import csv
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
import io
from pathlib import Path
import sys
from typing import Callable, Iterable

from diamond_feed.atomic import CommitResult, atomic_write_text, commit_staged, discard_staged, raise_with_cleanup, stage_text, validate_output_layout
from diamond_feed.config import load_config
from diamond_feed.filtering import QueryRules, load_rules, matches_rules
from diamond_feed.http import FetchError, fetch_bytes, openalex_key_configured
from diamond_feed.models import PaperRecord, SourceFailure
from diamond_feed.normalize import group_records, merge_records, record_key
from diamond_feed.publication import is_repository_artifact
from diamond_feed.recency import is_recent_publication, prune_stale_pending
from diamond_feed.render import render_rss
from diamond_feed.sources import arxiv, crossref, openalex
from diamond_feed.sources.rss import collect_rss
from diamond_feed.state import FeedState, SourceContinuation, load_state, stage_state


@dataclass(frozen=True, slots=True)
class CollectionStats:
    added: int = 0
    merged: int = 0
    filtered: int = 0


@dataclass(frozen=True, slots=True)
class ScholarlyHarvest:
    source_name: str
    records: list[PaperRecord]
    failure: SourceFailure | None
    continuation: SourceContinuation | None
    complete: bool
    pages_fetched: int


def merge_into_state(
    state: FeedState,
    incoming: Iterable[PaperRecord],
    rules: QueryRules,
    *,
    now: datetime | None = None,
    lookback_days: int = 30,
) -> CollectionStats:
    """Filter and merge records while preserving the oldest-first AI work queue.

    Production collection supplies ``now`` to reject historical reindexing and
    prune stale pending work; callers importing history can omit it explicitly.
    """
    added = merged = filtered = 0
    explicit_requeue = set(state.pending_ai)
    for record in incoming:
        if (is_repository_artifact(record) or not matches_rules(record, rules)
                or (now is not None and not is_recent_publication(record, now, lookback_days))):
            filtered += 1
            continue
        key = record_key(record)
        current = state.papers.get(key)
        if current is None:
            state.papers[key] = record
            added += 1
            if key not in state.pending_ai:
                state.pending_ai.append(key)
            continue

        was_empty = not current.abstract.strip()
        state.papers[key] = merge_records(current, record)
        if "missing_date" in current.categories and "missing_date" not in record.categories:
            # A verified adapter date replaces an old RSS fetch-time fallback.
            state.papers[key].published_at = record.published_at
            state.papers[key].categories = [
                category for category in state.papers[key].categories if category != "missing_date"
            ]
            if current.ai_relevant is None and key not in state.pending_ai:
                # Missing-date work may have been pruned before its true date arrived.
                state.pending_ai.append(key)
        merged += 1
        is_processed = current.ai_relevant is not None
        if is_processed and was_empty and state.papers[key].abstract.strip() and key not in state.pending_ai:
            state.pending_ai.append(key)
            explicit_requeue.add(key)

    groups = group_records(list(state.papers.values()))
    pending = set(state.pending_ai)
    new_pending = []
    for key, (record, aliases) in groups.items():
        judgments = {state.papers[alias].ai_relevant for alias in aliases} - {None}
        if len(judgments) > 1:
            record.ai_relevant = record.ai_confidence = record.summary_zh = None
            record.categories = []
        enriched = bool(record.abstract.strip()) and any(
            state.papers[alias].ai_relevant is not None and not state.papers[alias].abstract.strip()
            for alias in aliases
        )
        if (explicit_requeue.intersection(aliases) or len(judgments) > 1 or enriched
                or (not judgments and pending.intersection(aliases))):
            new_pending.append(key)
    state.papers = {key: record for key, (record, _) in groups.items()}
    state.pending_ai = sorted(new_pending, key=lambda key: (state.papers[key].published_at, key))
    if now is not None:
        prune_stale_pending(state, now, lookback_days)
    return CollectionStats(added=added, merged=merged, filtered=filtered)


def _read_sources(path: Path) -> list[dict[str, str]]:
    with path.open(encoding="utf-8-sig", newline="") as handle:
        reader = csv.DictReader(handle, delimiter="\t")
        if reader.fieldnames is None or "url" not in reader.fieldnames:
            raise ValueError("RSS source TSV must include a url column")
        return [dict(row) for row in reader if row.get("url", "").strip()]


def _watermark_date(state: FeedState, source: str, now: datetime, lookback_days: int) -> date:
    """Reopen the lookback window to recover records indexed after publication."""
    value = state.source_watermarks.get(source)
    if value:
        try:
            watermark = datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(timezone.utc)
            return watermark.date() - timedelta(days=lookback_days)
        except ValueError:
            pass
    return (now - timedelta(days=lookback_days)).date()


def _failure(name: str, error: Exception) -> SourceFailure:
    category = error.category if isinstance(error, FetchError) else "network_error"
    detail = error.detail if isinstance(error, FetchError) else str(error)
    return SourceFailure(datetime.now(timezone.utc), category, name, detail)


def _collect_scholarly(
    name: str,
    query: str,
    from_date: date,
    fetcher: Callable[[str], object],
    rows: int,
    continuation: SourceContinuation | None = None,
) -> ScholarlyHarvest:
    module = {"openalex": openalex, "crossref": crossref, "arxiv": arxiv}[name]
    limit = min(rows, 2000)
    original_from_date = continuation.from_date if continuation is not None else from_date
    cursor = continuation.cursor if continuation is not None else "*"
    keyed = name == "openalex" and openalex_key_configured()
    prefix = openalex.checkpoint_prefix(query, keyed) if name == "openalex" else ""
    if name == "openalex":
        if prefix and cursor.startswith(prefix):
            cursor = cursor[len(prefix):]
        elif prefix or not openalex.is_page_token(cursor):
            # Legacy full-text cursors and other mode/query checkpoints are not interchangeable.
            cursor = "*"
        if not keyed and not openalex.is_page_token(cursor):
            cursor = "*"
    records: list[PaperRecord] = []
    examined_items = 0
    pages_fetched = 0

    if name == "arxiv":
        url = module.build_url(query, original_from_date, limit)
        try:
            result = fetcher(url)
            status = getattr(result, "status")
            if not 200 <= status < 300:
                failure = SourceFailure(datetime.now(timezone.utc), f"http_{status}", url, f"HTTP {status}")
                return ScholarlyHarvest(name, [], failure, None, False, 0)
            return ScholarlyHarvest(name, module.parse_response(getattr(result, "body")), None, None, True, 1)
        except Exception as error:
            return ScholarlyHarvest(name, [], _failure(url, error), None, False, 0)

    def checkpoint() -> SourceContinuation:
        return SourceContinuation(original_from_date, prefix + cursor)

    def window_exhausted() -> ScholarlyHarvest:
        failure = SourceFailure(
            datetime.now(timezone.utc), "paging_limit", openalex.WORKS_URL,
            "More than 10,000 matches; configure OPENALEX_API_KEY to finish this window.",
        )
        return ScholarlyHarvest(name, records, failure, checkpoint(), False, pages_fetched)

    if name == "openalex" and not keyed and cursor != "*" and int(cursor) >= openalex.PAGING_WINDOW:
        return window_exhausted()
    page_limit = {"openalex": openalex.MAX_PAGE_SIZE, "crossref": 1000}[name]
    while len(records) < limit and examined_items < limit:
        requested_rows = min(limit - examined_items, page_limit)
        url = (openalex.build_url(query, original_from_date, requested_rows, cursor, keyed=keyed)
               if name == "openalex" else module.build_url(query, original_from_date, requested_rows, cursor))
        try:
            result = fetcher(url)
            status = getattr(result, "status")
            if not 200 <= status < 300:
                raise FetchError(status=status, category=f"http_{status}", detail=f"HTTP {status}")
            body = getattr(result, "body")
            page = (openalex.parse_page(body, keyed=keyed, request_url=url)
                    if name == "openalex" else module.parse_page(body))
        except Exception as error:
            if name != "openalex":
                failure = _failure(url, error)
            else:
                # Never persist arbitrary transport exception text, provider payloads or cursor URLs.
                if isinstance(error, FetchError):
                    category = error.category
                    detail = f"HTTP {error.status}" if error.status else category
                    if error.status in {401, 403}:
                        action = "check the configured" if keyed else "configure"
                        detail = f"{detail}; {action} OPENALEX_API_KEY."
                else:
                    category = "parse_error" if isinstance(error, ValueError) else "network_error"
                    detail = "Invalid OpenAlex response." if category == "parse_error" else "OpenAlex request failed."
                failure = SourceFailure(datetime.now(timezone.utc), category, openalex.WORKS_URL, detail)
            return ScholarlyHarvest(name, records, failure, checkpoint(), False, pages_fetched)

        pages_fetched += 1
        examined_items += page.item_count
        records.extend(page.records)
        if page.next_cursor is None or (name == "crossref" and page.item_count < requested_rows):
            return ScholarlyHarvest(name, records, None, None, True, pages_fetched)
        if page.next_cursor == cursor:
            failure = SourceFailure(
                datetime.now(timezone.utc),
                "parse_error",
                openalex.WORKS_URL if name == "openalex" else url,
                "pagination cursor did not advance",
            )
            return ScholarlyHarvest(
                name,
                records,
                failure,
                checkpoint(),
                False,
                pages_fetched,
            )
        cursor = page.next_cursor
        if name == "openalex" and not keyed and int(cursor) >= openalex.PAGING_WINDOW:
            return window_exhausted()

    return ScholarlyHarvest(
        name,
        records,
        None,
        checkpoint(),
        False,
        pages_fetched,
    )


def _write_failures(path: Path, failures: list[SourceFailure]) -> CommitResult:
    output = io.StringIO(newline="")
    writer = csv.writer(output, delimiter="\t", lineterminator="\n")
    writer.writerow(["timestamp", "category", "url", "detail"])
    for failure in failures:
        writer.writerow([failure.timestamp.astimezone(timezone.utc).isoformat(), failure.category, failure.url, failure.detail])
    return atomic_write_text(path, output.getvalue())


def _report_cleanup_debt(result: CommitResult) -> None:
    if not result.cleanup_pending:
        return
    print(f"publication status: {result.status}", file=sys.stderr)
    for error in result.cleanup_errors:
        print(f"publication cleanup debt: {error}", file=sys.stderr)


def main(argv: list[str] | None = None, *, now: Callable[[], datetime] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Collect diamond literature into a raw RSS feed.")
    parser.add_argument("--config", type=Path, default=Path("paper_feed_config.json"))
    parser.add_argument("--state", type=Path, default=Path("state.json"))
    parser.add_argument("--sources", type=Path, default=Path("config/rss_sources.tsv"))
    parser.add_argument("--queries", type=Path, default=Path("config/queries.json"))
    parser.add_argument("--feed", type=Path, default=Path("filtered_feed.xml"))
    parser.add_argument("--failures", type=Path, default=Path("fetch_failures.tsv"))
    args = parser.parse_args(argv)
    validate_output_layout((args.state, args.feed, args.failures))
    config = load_config(args.config)
    rules = load_rules(args.queries)
    state = load_state(args.state)
    current_time = (now or (lambda: datetime.now(timezone.utc)))().astimezone(timezone.utc)
    fetcher = lambda url: fetch_bytes(url, config.collection.http_timeout_seconds, config.collection.http_attempts)
    records: list[PaperRecord] = []
    failures: list[SourceFailure] = []
    successful_sources: list[str] = []
    scholarly_progress = False

    for row in _read_sources(args.sources):
        url = row["url"].strip()
        collected, failure = collect_rss(url, fetcher)
        source_name = f"rss:{url}"
        if failure is None:
            records.extend(collected)
            successful_sources.append(source_name)
        else:
            failures.append(failure)

    query = rules.include_any[0] if rules.include_any else "diamond"
    for name in ("openalex", "crossref", "arxiv"):
        continuation = state.source_continuations.get(name)
        from_date = continuation.from_date if continuation is not None else _watermark_date(
            state, name, current_time, config.collection.lookback_days
        )
        source_fetcher = fetcher
        if name == "openalex" and openalex_key_configured():
            source_fetcher = lambda url: fetch_bytes(
                url, config.collection.http_timeout_seconds, config.collection.http_attempts, openalex_auth=True
            )
        harvest = _collect_scholarly(
            name,
            query,
            from_date,
            source_fetcher,
            config.collection.raw_feed_max_items,
            continuation,
        )
        records.extend(harvest.records)
        if harvest.failure is not None:
            failures.append(harvest.failure)
        if harvest.complete:
            state.source_continuations.pop(name, None)
            successful_sources.append(name)
            scholarly_progress = True
        elif harvest.pages_fetched:
            if harvest.continuation is None:
                raise RuntimeError(f"{name} pagination stopped without a continuation")
            state.source_continuations[name] = harvest.continuation
            state.source_watermarks.pop(name, None)
            scholarly_progress = True

    failure_result = _write_failures(args.failures, failures)
    _report_cleanup_debt(failure_result)
    if not successful_sources and not scholarly_progress:
        return 2

    merge_into_state(
        state, records, rules,
        now=current_time, lookback_days=config.collection.lookback_days,
    )
    for source_name in successful_sources:
        state.source_watermarks[source_name] = current_time.isoformat()
    xml = render_rss(list(state.papers.values()), config.publication.title, config.publication.base_url, config.collection.raw_feed_max_items)
    staged = []
    try:
        staged.append(stage_state(args.state, state))
        staged.append(stage_text(args.feed, xml))
    except Exception as staging_error:
        raise_with_cleanup(
            staging_error,
            "stage collection outputs",
            discard_staged(staged),
        )
    publication_result = commit_staged(staged)
    _report_cleanup_debt(publication_result)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
