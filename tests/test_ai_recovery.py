"""Typed model-response diagnostics and batch recovery with the real client."""

from datetime import datetime, timezone
import json
import traceback
from urllib.error import HTTPError

import pytest

import diamond_feed.ai as ai
from diamond_feed.ai import DeepSeekClient, RequestCounter, screen_batch
from diamond_feed.models import PaperRecord
from diamond_feed.normalize import record_key
from diamond_feed.notification import load_notification_plan
from diamond_feed.state import FeedState, load_state, save_state
from diamond_feed.summarize import run_summary


NOW = datetime(2026, 9, 6, tzinfo=timezone.utc)


def _paper(index: int) -> PaperRecord:
    return PaperRecord(
        title=f"Nanocrystalline diamond film study {index}",
        abstract="Diamond film growth and characterization.",
        authors=["A. Author"],
        journal="Diamond Journal",
        published_at=datetime(2026, 8, 15, tzinfo=timezone.utc),
        doi=f"10.1000/recovery.{index}",
        url=f"https://doi.org/10.1000/recovery.{index}",
        sources=["crossref"],
        source_ids=[f"crossref:{index}"],
    )


def _decision(key: str, **changes) -> dict:
    return {
        "key": key,
        "relevant": True,
        "confidence": 0.9,
        "category": "films-membranes",
        "matched_topics": [],
        "summary_zh": "研究了纳米晶金刚石薄膜。",
        "reason": "研究对象是金刚石薄膜。",
    } | changes


def _envelope(content: object) -> dict:
    text = content if isinstance(content, str) else json.dumps(content, ensure_ascii=False)
    return {
        "choices": [{"message": {"content": text}}],
        "usage": {"prompt_tokens": 30, "completion_tokens": 20},
    }


@pytest.mark.parametrize("code,raw,attempts", [
    ("json_syntax", "{broken", 3),
    ("json_duplicate_key", '{"decisions":[],"decisions":[]}', 3),
    ("api_envelope", None, 3),
    ("response_envelope", "42", 3),
    ("response_envelope", {"wrong": []}, 3),
    ("decision_fields", {"extra": True}, 3),
    ("decision_types", {"relevant": "true"}, 3),
    ("decision_types", {"summary_zh": None}, 3),
    pytest.param("decision_types", {"summary_zh": "摘要\ud800"}, 3, id="unpaired-high-surrogate-summary"),
    pytest.param("decision_types", {"reason": "理由\udfff"}, 3, id="unpaired-low-surrogate-reason"),
    ("confidence", {"confidence": 1.5}, 3),
    pytest.param("confidence", {"confidence": 10**1000}, 3, id="oversized-integer-confidence"),
    ("category", {"category": "unknown"}, 3),
    ("topics", {"matched_topics": "diamond-thermal-management"}, 3),
    ("topics", {"relevant": False, "matched_topics": ["diamond-thermal-management"]}, 3),
    ("contradictory_scope", {"reason": "与金刚石材料无关"}, 3),
    ("missing_key", [], 3),
    ("duplicate_key", "duplicate", 3),
    ("foreign_key", {"key": "doi:10.1000/foreign"}, 3),
])
def test_invalid_responses_raise_typed_codes_with_full_attempt_accounting(
    ai_config, code, raw, attempts
):
    record = _paper(1)
    key = record_key(record)
    if raw is None:
        envelope = _envelope("")
        envelope["choices"] = []
    elif raw == "duplicate":
        envelope = _envelope({"decisions": [_decision(key), _decision(key)]})
    elif isinstance(raw, list):
        envelope = _envelope({"decisions": raw})
    elif isinstance(raw, dict) and code == "response_envelope":
        envelope = _envelope(raw)
    elif isinstance(raw, dict):
        envelope = _envelope(json.dumps({"decisions": [_decision(key) | raw]}))
    else:
        envelope = _envelope(raw)
    client = DeepSeekClient("test-key", ai_config, transport=lambda *args: envelope, wait=lambda _: None)
    counter = RequestCounter()

    with pytest.raises(ai.InvalidModelResponse) as caught:
        screen_batch([record], client, ai_config, counter)

    assert caught.value.code == code
    assert str(caught.value) == f"invalid model response: {code}"
    assert counter.used == attempts
    assert client.total_tokens == 50 * attempts


def test_diagnostic_traceback_never_contains_model_output_or_credential(ai_config):
    credential = "fixture-credential-never-log"
    raw_output = "fixture-raw-output-never-log"
    envelope = _envelope(raw_output + credential)
    client = DeepSeekClient(credential, ai_config, transport=lambda *args: envelope, wait=lambda _: None)

    with pytest.raises(ai.InvalidModelResponse) as caught:
        screen_batch([_paper(1)], client, ai_config, RequestCounter())

    rendered = "".join(traceback.format_exception(caught.value))
    assert credential not in rendered and raw_output not in rendered
    assert caught.value.__cause__ is None


def test_screening_shares_attempts_across_json_schema_and_transport(ai_config):
    record = _paper(1)
    replies = iter([_envelope("{"), _envelope({"decisions": []}), TimeoutError(),
                    _envelope({"decisions": [_decision(record_key(record))]})])
    def transport(*_args):
        reply = next(replies)
        if isinstance(reply, Exception):
            raise reply
        return reply

    client = DeepSeekClient("fixture", ai_config, transport=transport, wait=lambda _: None)
    counter = RequestCounter()
    with pytest.raises(RuntimeError, match="TimeoutError"):
        screen_batch([record], client, ai_config, counter)
    assert counter.used == 3
    assert not client.token_usage_complete
    assert len(screen_batch([record], client, ai_config, counter)) == 1
    assert counter.used == 4


def test_unknown_diagnostic_code_is_rejected_without_echoing_it():
    with pytest.raises(ValueError) as caught:
        ai.InvalidModelResponse("fixture-untrusted-output")
    assert "fixture-untrusted-output" not in str(caught.value)


class Provider:
    """A DeepSeek transport that fails selected batches deterministically."""

    def __init__(self, *, maximum_batch=None, bad_key=None, fatal_key=None, all_invalid=False):
        self.maximum_batch = maximum_batch
        self.bad_key = bad_key
        self.fatal_key = fatal_key
        self.all_invalid = all_invalid
        self.calls: list[list[str]] = []

    def transport(self, url, headers, payload, timeout):
        data = json.loads(payload["messages"][-1]["content"])
        if "papers" not in data:
            return _envelope({"html": "<section><h2>模型概览</h2></section>"})
        keys = [paper["key"] for paper in data["papers"]]
        self.calls.append(keys)
        if self.fatal_key in keys:
            raise HTTPError(url, 401, "unauthorized", None, None)
        too_large = self.maximum_batch is not None and len(keys) > self.maximum_batch
        if self.all_invalid or too_large or self.bad_key in keys:
            return _envelope({"decisions": []})
        return _envelope({"decisions": [_decision(key) for key in keys]})

    def client(self, ai_config):
        return DeepSeekClient("test-key", ai_config, transport=self.transport, wait=lambda _: None)


def _queue(tmp_path, count):
    records = [_paper(index) for index in range(count)]
    keys = [record_key(record) for record in records]
    path = tmp_path / "state.json"
    save_state(path, FeedState(dict(zip(keys, records)), list(keys), {}))
    return path, keys


def test_invalid_batches_split_and_charge_each_candidate_once(tmp_path, app_config, capsys):
    path, keys = _queue(tmp_path, 20)
    provider = Provider(maximum_batch=5)

    stats = run_summary(app_config, path, provider.client(app_config.ai), NOW, output_dir=tmp_path)

    assert (stats.candidates, stats.processed, stats.selected, stats.failed) == (20, 20, 20, False)
    assert load_state(path).pending_ai == []
    # Each ten-paper batch: three invalid attempts, then two valid halves.
    assert [len(call) for call in provider.calls] == [10, 10, 10, 5, 5] * 2
    usage = json.loads((tmp_path / "ai_usage.json").read_text(encoding="utf-8"))[0]
    assert (usage["candidates"], usage["requests"]) == (20, 11)
    assert "AI screening split batch_size=10: invalid model response: missing_key" in capsys.readouterr().err


def test_single_invalid_paper_is_deferred_without_blocking_the_daily_report(tmp_path, app_config, capsys):
    path, keys = _queue(tmp_path, 12)
    plan_path = tmp_path / "plan.json"
    provider = Provider(bad_key=keys[2])

    stats = run_summary(
        app_config, path, provider.client(app_config.ai), NOW, output_dir=tmp_path,
        bark_enabled=True, notification_plan_path=plan_path,
    )

    assert (stats.candidates, stats.processed, stats.selected, stats.failed) == (12, 11, 11, False)
    state = load_state(path)
    assert state.pending_ai == [keys[2]]
    assert state.papers[keys[2]].ai_relevant is None
    assert all(state.papers[key].ai_relevant is True for key in keys if key != keys[2])
    report = load_notification_plan(plan_path).messages[0]
    assert "今日候选：12 篇" in report.body and "完成筛选：11 篇" in report.body
    assert "AI screening deferred batch_size=1: invalid model response: missing_key" in capsys.readouterr().err


def test_transport_failure_stops_without_splitting_or_charging_unsent_candidates(tmp_path, app_config):
    path, keys = _queue(tmp_path, 30)
    provider = Provider(fatal_key=keys[10])

    stats = run_summary(app_config, path, provider.client(app_config.ai), NOW, output_dir=tmp_path)

    assert (stats.candidates, stats.processed, stats.failed) == (20, 10, True)
    assert provider.calls == [keys[:10], keys[10:20]]
    assert load_state(path).pending_ai == keys[10:]


def test_systemic_invalid_output_stops_after_one_batch(tmp_path, app_config):
    path, keys = _queue(tmp_path, 30)
    provider = Provider(all_invalid=True)

    stats = run_summary(app_config, path, provider.client(app_config.ai), NOW, output_dir=tmp_path)

    assert (stats.candidates, stats.processed, stats.failed) == (10, 0, True)
    assert {key for call in provider.calls for key in call} == set(keys[:10])
    assert load_state(path).pending_ai == keys


def test_only_paper_still_invalid_is_not_a_successful_digest(tmp_path, app_config):
    path, keys = _queue(tmp_path, 1)
    provider = Provider(all_invalid=True)
    stats = run_summary(app_config, path, provider.client(app_config.ai), NOW, output_dir=tmp_path)
    assert (stats.candidates, stats.processed, stats.failed) == (1, 0, True)
    assert load_state(path).pending_ai == keys
