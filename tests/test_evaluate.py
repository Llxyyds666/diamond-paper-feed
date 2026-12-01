from datetime import datetime, timezone
from decimal import Decimal
import json
from urllib.error import HTTPError

import pytest

from diamond_feed import summarize
from diamond_feed import evaluate
from diamond_feed.evaluate import balance_change, read_balance, run_evaluation
from diamond_feed.normalize import record_key
from diamond_feed.state import FeedState, save_state


def test_full_evaluation_preserves_production_queue_and_usage(
    tmp_path, configured_state_with_100_pending, app_config, fake_deepseek_client,
    monkeypatch,
):
    monkeypatch.setattr(
        summarize,
        "AbstractEnricher",
        lambda *args, **kwargs: (_ for _ in ()).throw(
            AssertionError("evaluation created enrichment service")
        ),
    )
    state_before = configured_state_with_100_pending.read_bytes()
    production_usage = tmp_path / "ai_usage.json"
    production_usage.write_text('[{"existing":"ledger"}]', encoding="utf-8")
    output = tmp_path / "evaluations" / "one"

    report = run_evaluation(
        app_config, configured_state_with_100_pending, fake_deepseek_client,
        datetime(2026, 9, 8, tzinfo=timezone.utc), output_dir=output,
    )

    assert report["stats"]["processed"] == 40
    assert report["stats"]["requests"] == 5
    assert report["stats"]["failed"] is False
    assert len(report["papers"]) == 40
    assert all(p["ai_relevant"] is True for p in report["papers"])
    assert (output / "ai_summary.html").exists()
    assert configured_state_with_100_pending.read_bytes() == state_before
    assert production_usage.read_text(encoding="utf-8") == '[{"existing":"ledger"}]'
    assert not (output / "state.json").exists()


def test_evaluation_refuses_reusing_a_run_directory_before_network(
    tmp_path, configured_state_with_100_pending, app_config, fake_deepseek_client
):
    with pytest.raises(FileExistsError):
        run_evaluation(
            app_config, configured_state_with_100_pending, fake_deepseek_client,
            datetime(2026, 9, 8, tzinfo=timezone.utc), output_dir=tmp_path,
        )
    assert fake_deepseek_client.requests == 0


def test_historical_baseline_replay_ignores_live_recency_without_changing_production(
    tmp_path, configured_state_with_100_pending, app_config, fake_deepseek_client,
    diamond_records,
):
    record = diamond_records[0]
    baseline = tmp_path / "historical-inputs.json"
    baseline.write_text(json.dumps({"papers": [{
        "key": "doi:" + record.doi,
        "title": record.title,
        "doi": record.doi,
        "url": record.url,
        "authors": record.authors,
        "published_at": "2016-09-01T00:00:00+00:00",
        "journal": record.journal,
        "input_abstract": record.abstract,
        "ai_relevant": False,
    }]}), encoding="utf-8")
    production_before = configured_state_with_100_pending.read_bytes()
    usage = tmp_path / "ai_usage.json"
    usage.write_text("[]\n", encoding="utf-8")
    usage_before = usage.read_bytes()

    report = run_evaluation(
        app_config, configured_state_with_100_pending, fake_deepseek_client,
        datetime(2026, 11, 17, tzinfo=timezone.utc),
        output_dir=tmp_path / "historical-replay", baseline_path=baseline,
    )

    assert report["stats"]["processed"] == 1
    assert report["stats"]["selected"] == 1
    assert report["papers"][0]["published_at"] == "2016-09-01T00:00:00+00:00"
    assert report["sample"] == "fixed baseline replay"
    assert configured_state_with_100_pending.read_bytes() == production_before
    assert usage.read_bytes() == usage_before


def test_failed_evaluation_keeps_diagnostics_and_usage(
    tmp_path, configured_state_with_100_pending, app_config, failing_deepseek_client
):
    output = tmp_path / "evaluation"
    report = run_evaluation(
        app_config, configured_state_with_100_pending, failing_deepseek_client,
        datetime(2026, 9, 8, tzinfo=timezone.utc), output_dir=output,
    )
    assert report["stats"]["failed"] is True
    assert report["stats"]["requests"] == 1
    assert json.loads((output / "ai_usage.json").read_text(encoding="utf-8"))[0]["requests"] == 1


@pytest.mark.parametrize("bad_batch", ["surrogate", "foreign-key"])
def test_evaluation_reports_only_reasons_from_validated_batches(
    tmp_path, diamond_records, app_config, monkeypatch, bad_batch
):
    keys = [record_key(paper) for paper in diamond_records]
    source = tmp_path / "source.json"
    save_state(source, FeedState(dict(zip(keys, diamond_records)), keys))
    source_before = source.read_bytes()
    valid_reason = "Diamond refers to the geometry, not the material."
    accepted = dict(key=keys[0], relevant=False, confidence=0.8, category="other-diamond",
                    matched_topics=[], summary_zh="A geometric structure.", reason=valid_reason)
    marker = "unvalidated-model-text"

    def transport(self, url, headers, payload, timeout):
        papers = json.loads(payload["messages"][-1]["content"])["papers"]
        if [p["key"] for p in papers] == keys[:1]:
            decisions = [accepted]
        else:
            # The second singleton even tries to overwrite the first paper's valid reason.
            decisions = [accepted | {"reason": marker}, accepted | {"key": keys[1], "reason": marker}]
            if bad_batch == "surrogate":
                decisions[1]["reason"] += "\ud800"
            else:
                decisions.append(accepted | {"key": "doi:10.1000/foreign", "reason": marker})
        return {"choices": [{"message": {"content": json.dumps({"decisions": decisions})}}],
                "usage": {"prompt_tokens": 2, "completion_tokens": 1}}

    monkeypatch.setattr(evaluate.DeepSeekClient, "_default_transport", transport)
    report = run_evaluation(
        app_config, source, evaluate.ObservedClient("fixture", app_config.ai),
        datetime(2026, 9, 8, tzinfo=timezone.utc), output_dir=tmp_path / "evaluation",
    )

    assert [paper["ai_relevant"] for paper in report["papers"]] == [False, None]
    assert [paper["reason"] for paper in report["papers"]] == [valid_reason, None]
    assert marker.encode() not in json.dumps(report, ensure_ascii=False).encode("utf-8")
    assert report["stats"]["processed"] == 1 and report["stats"]["selected"] == 0
    assert report["stats"]["failed"] is False
    assert report["stats"]["requests"] == len(report["calls"]) == 7
    assert report["stats"]["total_tokens"] == 21
    last_diagnostic = report["calls"][-1]["validation"]
    assert last_diagnostic["code"] == ("decision_types" if bad_batch == "surrogate" else "foreign_key")
    assert last_diagnostic["invalid_fields_at"] == ([1] if bad_batch == "surrogate" else [])
    assert source.read_bytes() == source_before


def test_balance_report_discloses_only_change_not_private_balances():
    delta = balance_change({"CNY": Decimal("15.999999")}, {"CNY": Decimal("15.940001")})
    assert delta == {"CNY": "0.059998"}
    assert balance_change(None, {"CNY": Decimal("15.94")}) is None
    assert balance_change({"CNY": Decimal("15.94")}, {"CNY": Decimal("16.00")}) is None


def test_balance_request_retries_transient_failures(monkeypatch):
    calls = []
    waits = []

    class Response:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def read(self):
            return b'{"balance_infos":[{"currency":"CNY","total_balance":"8.50"}]}'

    outcomes = iter([TimeoutError("temporary"), TimeoutError("temporary"), Response()])

    def fake_urlopen(request, timeout):
        calls.append((request, timeout))
        outcome = next(outcomes)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    monkeypatch.setattr(evaluate, "urlopen", fake_urlopen)

    assert read_balance(
        "private-key", "https://api.deepseek.com", wait=waits.append
    ) == {"CNY": Decimal("8.50")}
    assert len(calls) == 3
    assert waits == [1.0, 2.0]


def test_balance_request_does_not_retry_permanent_401(monkeypatch):
    calls = []
    waits = []

    def fake_urlopen(request, timeout):
        calls.append((request, timeout))
        raise HTTPError(request.full_url, 401, "private body", None, None)

    monkeypatch.setattr(evaluate, "urlopen", fake_urlopen)

    assert read_balance(
        "private-key", "https://api.deepseek.com", wait=waits.append
    ) is None
    assert len(calls) == 1
    assert waits == []
