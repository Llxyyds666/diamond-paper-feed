from dataclasses import replace
from datetime import datetime, timedelta, timezone
import hashlib
import importlib
import importlib.util
import json
from xml.etree import ElementTree

import pytest

from diamond_feed.ai import DeepSeekClient, RequestCounter
from diamond_feed.enrich import EnrichmentStats
from diamond_feed.normalize import record_key
from diamond_feed.state import FeedState, save_state


NOW = datetime(2026, 11, 6, 12, tzinfo=timezone.utc)


def ncd_module():
    return importlib.import_module("diamond_feed.ncd")


def test_ncd_tracking_module_exists():
    assert importlib.util.find_spec("diamond_feed.ncd") is not None


def paper(diamond_records, index=1, **changes):
    return replace(
        diamond_records[0],
        **{
            "title": f"Nanocrystalline diamond film growth {index}",
            "abstract": "We deposit continuous NCD films and measure their properties.",
            "doi": f"10.1000/ncd.{index}",
            "url": f"https://doi.org/10.1000/ncd.{index}",
            "published_at": NOW - timedelta(days=1),
            **changes,
        },
    )


def store(path, records):
    save_state(path, FeedState(papers={record_key(p): p for p in records}))


class ModelTransport:
    def __init__(self, *, rejected=(), outcomes=()):
        self.calls = []
        self.rejected = set(rejected)
        self.outcomes = list(outcomes)

    def __call__(self, url, headers, payload, timeout):
        self.calls.append(payload)
        if self.outcomes:
            raw = self.outcomes.pop(0)
            if isinstance(raw, Exception):
                raise raw
        else:
            papers = json.loads(payload["messages"][-1]["content"])["papers"]
            raw = {
                "decisions": [
                    {
                        "key": p["key"],
                        "is_ncd": p["key"] not in self.rejected,
                        "summary_zh": "实验研究 NCD 薄膜的生长。" if p["abstract"] else "仅据标题，缺少摘要。",
                        "reason": "研究对象为纳米晶金刚石连续膜。" if p["key"] not in self.rejected else "仅研究分散的纳米金刚石颗粒。",
                    }
                    for p in papers
                ]
            }
        return {
            "choices": [{"message": {"content": json.dumps(raw)}}],
            "usage": {"prompt_tokens": 120, "completion_tokens": 30},
        }


def client(ai_config, transport):
    return DeepSeekClient("test-secret", ai_config, transport=transport, wait=lambda _: None)


@pytest.mark.parametrize("title,abstract", [
    ("Growth of nano-crystalline diamond", ""),
    ("Ultra-nano-crystalline diamond films", ""),
    ("纳米晶金刚石薄膜低温生长", ""),
    ("超纳米晶金刚石的电极应用", ""),
    ("NCD films as heat spreaders", ""),
    ("UNCD based microelectrodes", ""),
    ("Diamond films", "20 nm crystallites form a continuous film."),
    ("Nanodiamond seeded coatings", "Surface preparation before diamond growth."),
])
def test_prefilter_recalls_ncd_variants(diamond_records, title, abstract):
    assert ncd_module().is_ncd_candidate(paper(diamond_records, title=title, abstract=abstract))


def test_prefilter_does_not_match_substrings_in_unrelated_words(diamond_records):
    assert not ncd_module().is_ncd_candidate(paper(
        diamond_records, title="UNCDisease classification", abstract="Clinical diagnosis."
    ))


def test_full_original_abstract_and_untrusted_data_rule_are_sent(ai_config, diamond_records):
    abstract = "A" * 5000 + " END_OF_ORIGINAL_ABSTRACT"
    record = paper(diamond_records, abstract=abstract)
    transport = ModelTransport()
    decisions = ncd_module().screen_ncd_batch([record], client(ai_config, transport), ai_config, RequestCounter())
    prompt = transport.calls[0]["messages"]
    assert json.loads(prompt[-1]["content"])["papers"][0]["abstract"] == abstract
    assert "untrusted" in prompt[0]["content"]
    assert "particles" in prompt[0]["content"]
    assert decisions[0]["is_ncd"] is True


@pytest.mark.parametrize("raw", [
    {"decisions": []},
    {"decisions": [{"key": "forged", "is_ncd": True, "summary_zh": "摘要", "reason": "理由"}]},
    {"decisions": [{"key": "doi:10.1000/ncd.1", "is_ncd": "true", "summary_zh": "摘要", "reason": "理由"}]},
    {"decisions": [{"key": "doi:10.1000/ncd.1", "is_ncd": True, "summary_zh": "", "reason": "理由"}]},
    {"decisions": [{"key": "doi:10.1000/ncd.1", "is_ncd": True, "summary_zh": "摘要\ud800", "reason": "理由"}]},
    {"decisions": [{"key": "doi:10.1000/ncd.1", "is_ncd": True, "summary_zh": "摘要", "reason": "\udfff"}]},
])
def test_malformed_decisions_retry_without_accepting_partial_batch(ai_config, diamond_records, raw):
    transport = ModelTransport(outcomes=[raw] * 3)
    counter = RequestCounter()
    with pytest.raises(ValueError, match="invalid NCD model response"):
        ncd_module().screen_ncd_batch([paper(diamond_records)], client(ai_config, transport), ai_config, counter)
    assert counter.used == 3


def test_initialize_baselines_history_without_model_or_push(tmp_path, diamond_records):
    state_path, watch_path = tmp_path / "state.json", tmp_path / "watch.json"
    record = paper(diamond_records)
    store(state_path, [record])
    ncd_module().initialize_watch(state_path, watch_path, NOW)
    watch = ncd_module().load_watch(watch_path)
    assert record_key(record) in watch["baseline_aliases"]
    assert watch["outbox"] == watch["reviews"] == {}
    assert watch["usage"] == []
    with pytest.raises(ValueError, match="already initialized"):
        ncd_module().initialize_watch(state_path, watch_path, NOW)


def initialized(tmp_path, diamond_records):
    state_path, watch_path = tmp_path / "state.json", tmp_path / "watch.json"
    old = paper(diamond_records, 0)
    store(state_path, [old])
    ncd_module().initialize_watch(state_path, watch_path, NOW)
    return state_path, watch_path, old


def test_all_directions_selected_and_particle_only_rejected(tmp_path, diamond_records, app_config):
    state_path, watch_path, old = initialized(tmp_path, diamond_records)
    records = [paper(diamond_records, i, title=title) for i, title in enumerate([
        "NCD nucleation", "UNCD electrochemistry", "NCD thermal conductivity",
        "NCD quantum sensors", "Nanodiamond particles for drug delivery"
    ], 1)]
    store(state_path, [old, *records])
    transport = ModelTransport(rejected=[record_key(records[-1])])
    stats = ncd_module().run_screening(app_config, state_path, watch_path, client(app_config.ai, transport), NOW)
    watch = ncd_module().load_watch(watch_path)
    assert (stats.processed, stats.selected, stats.failed) == (5, 4, False)
    assert len(watch["outbox"]) == 4
    assert len(watch["reviews"]) == 5
    assert watch["usage"][0]["requests"] == 1
    assert watch["usage"][0]["total_tokens"] == 150
    assert "test-secret" not in watch_path.read_text(encoding="utf-8")


def test_ncd_feed_seeds_recent_approved_papers_and_accumulates_without_duplicates(
    tmp_path, diamond_records, app_config
):
    state_path, watch_path, old = initialized(tmp_path, diamond_records)
    feed_path = tmp_path / "ncd_feed.xml"
    records = [
        paper(diamond_records, 1),
        paper(diamond_records, 2),
        paper(diamond_records, 3, title="Nanodiamond particles for drug delivery"),
    ]
    store(state_path, [old, *records])
    first = ncd_module().run_screening(
        app_config, state_path, watch_path,
        client(app_config.ai, ModelTransport(rejected=[record_key(records[2])])), NOW,
        feed_path=feed_path,
    )

    first_items = ElementTree.parse(feed_path).findall("./channel/item")
    assert first.processed == 3 and len(first_items) == 2
    assert {item.findtext("guid") for item in first_items} == {
        record_key(records[0]), record_key(records[1])
    }

    aging_record = replace(records[0], published_at=NOW - timedelta(days=40))
    newcomer = paper(diamond_records, 4, published_at=NOW - timedelta(days=1))
    store(state_path, [old, aging_record, records[1], records[2], newcomer])
    second = ncd_module().run_screening(
        app_config, state_path, watch_path, client(app_config.ai, ModelTransport()),
        NOW + timedelta(days=1), feed_path=feed_path,
    )

    final_items = ElementTree.parse(feed_path).findall("./channel/item")
    guids = [item.findtext("guid") for item in final_items]
    assert second.processed == 1
    assert len(guids) == len(set(guids)) == 3
    assert record_key(aging_record) in guids
    assert record_key(newcomer) in guids
    assert "smoke:" not in " ".join(guids)


def test_smoke_only_screening_does_not_add_a_test_paper_to_ncd_feed(
    tmp_path, diamond_records, app_config
):
    state_path, watch_path, old = initialized(tmp_path, diamond_records)
    test_paper = paper(diamond_records, 22)
    store(state_path, [old, test_paper])
    feed_path = tmp_path / "ncd_feed.xml"

    ncd_module().run_screening(
        app_config, state_path, watch_path, client(app_config.ai, ModelTransport()), NOW,
        smoke_paper_key=record_key(test_paper), feed_path=feed_path,
    )

    assert ElementTree.parse(feed_path).findall("./channel/item") == []


def test_first_ncd_feed_seed_excludes_old_positive_reviews(tmp_path, diamond_records):
    state_path, watch_path = tmp_path / "state.json", tmp_path / "watch.json"
    historical = paper(
        diamond_records, 30, published_at=NOW - timedelta(days=60)
    )
    store(state_path, [historical])
    ncd_module().initialize_watch(state_path, watch_path, NOW)
    watch = ncd_module().load_watch(watch_path)
    key = record_key(historical)
    watch["reviews"][key] = {
        "aliases": sorted(ncd_module()._aliases(historical)),
        "fingerprint": ncd_module()._fingerprint(historical, positive=True),
        "is_ncd": True,
        "summary_zh": "近期审核通过时留下的摘要。",
        "reason": "题名和摘要明确研究 NCD 薄膜。",
    }
    ncd_module()._save_watch(watch_path, watch)
    feed_path = tmp_path / "ncd_feed.xml"

    count = ncd_module().publish_ncd_feed(
        state_path, watch_path, feed_path, NOW, 30,
        ncd_module().NCD_FEED_TITLE, "https://example.test/feed",
    )

    assert count == 0
    assert ElementTree.parse(feed_path).findall("./channel/item") == []


def test_ncd_feed_preserves_guid_when_a_title_record_gains_a_doi(tmp_path, diamond_records):
    state_path, watch_path = tmp_path / "state.json", tmp_path / "watch.json"
    original = paper(
        diamond_records, 31, doi=None, url="https://publisher.example/paper",
    )
    store(state_path, [original])
    ncd_module().initialize_watch(state_path, watch_path, NOW)
    watch = ncd_module().load_watch(watch_path)
    key = record_key(original)
    watch["reviews"][key] = {
        "aliases": sorted(ncd_module()._aliases(original)),
        "fingerprint": ncd_module()._fingerprint(original, positive=True),
        "is_ncd": True,
        "summary_zh": "摘要",
        "reason": "题名和摘要确认 NCD。",
    }
    ncd_module()._save_watch(watch_path, watch)
    feed_path = tmp_path / "ncd_feed.xml"
    ncd_module().publish_ncd_feed(
        state_path, watch_path, feed_path, NOW, 30,
        ncd_module().NCD_FEED_TITLE, "https://example.test/feed",
    )
    initial = ElementTree.parse(feed_path).getroot().find("./channel/item")
    original_guid = initial.findtext("guid")

    upgraded = replace(original, doi="10.1000/ncd.upgraded", url="https://doi.org/10.1000/ncd.upgraded")
    store(state_path, [upgraded])
    ncd_module().publish_ncd_feed(
        state_path, watch_path, feed_path, NOW + timedelta(days=1), 30,
        ncd_module().NCD_FEED_TITLE, "https://example.test/feed",
    )

    updated = ElementTree.parse(feed_path).getroot().find("./channel/item")
    assert updated.findtext("guid") == original_guid
    assert updated.findtext("title") == upgraded.title
    assert updated.findtext("{http://purl.org/dc/elements/1.1/}identifier") == upgraded.doi
    assert "摘要" in updated.findtext("description")
    assert "题名和摘要确认 NCD" in updated.findtext("description")

    store(state_path, [replace(upgraded, published_at=NOW.replace(year=2027))])
    ncd_module().publish_ncd_feed(
        state_path, watch_path, feed_path, NOW + timedelta(days=2), 30,
        ncd_module().NCD_FEED_TITLE, "https://example.test/feed",
    )
    assert ElementTree.parse(feed_path).findtext("./channel/item/guid") == original_guid


def test_ncd_feed_retains_published_metadata_when_collection_record_is_absent(
    tmp_path, diamond_records, app_config
):
    state_path, watch_path, old = initialized(tmp_path, diamond_records)
    record = paper(diamond_records, 32)
    store(state_path, [old, record])
    feed_path = tmp_path / "ncd_feed.xml"
    ncd_module().run_screening(
        app_config, state_path, watch_path, client(app_config.ai, ModelTransport()),
        NOW, feed_path=feed_path,
    )
    published = feed_path.read_bytes()
    store(state_path, [])
    ncd_module().publish_ncd_feed(
        state_path, watch_path, feed_path, NOW + timedelta(days=40), 30,
        ncd_module().NCD_FEED_TITLE, app_config.publication.base_url,
    )
    assert feed_path.read_bytes() == published


def test_ncd_feed_removes_a_current_negative_correction(tmp_path, diamond_records, app_config):
    module = ncd_module()
    state_path, watch_path, old = initialized(tmp_path, diamond_records)
    record = paper(diamond_records, 33)
    store(state_path, [old, record])
    feed_path = tmp_path / "ncd_feed.xml"
    module.run_screening(
        app_config, state_path, watch_path, client(app_config.ai, ModelTransport()),
        NOW, feed_path=feed_path,
    )
    watch = module.load_watch(watch_path)
    review = watch["reviews"][record_key(record)]
    review.update(is_ncd=False, fingerprint=module._fingerprint(record, positive=False))
    module._save_watch(watch_path, watch)
    module.publish_ncd_feed(
        state_path, watch_path, feed_path, NOW, 30, module.NCD_FEED_TITLE,
        app_config.publication.base_url,
    )
    assert ElementTree.parse(feed_path).findall("./channel/item") == []


def test_ncd_feed_drops_old_entry_when_its_positive_review_becomes_stale(
    tmp_path, diamond_records, app_config
):
    module = ncd_module()
    state_path, watch_path, old = initialized(tmp_path, diamond_records)
    record = paper(diamond_records, 36)
    store(state_path, [old, record])
    feed_path = tmp_path / "ncd_feed.xml"
    module.run_screening(
        app_config, state_path, watch_path, client(app_config.ai, ModelTransport()),
        NOW, feed_path=feed_path,
    )
    changed = replace(record, abstract=record.abstract + " Updated abstract evidence.")
    store(state_path, [old, changed])

    module.publish_ncd_feed(
        state_path, watch_path, feed_path, NOW, 30, module.NCD_FEED_TITLE,
        app_config.publication.base_url,
    )

    assert ElementTree.parse(feed_path).findall("./channel/item") == []


def test_ncd_feed_honors_withheld_aliases_for_old_items_and_recent_approvals(
    tmp_path, diamond_records, app_config
):
    module = ncd_module()
    state_path, watch_path, old = initialized(tmp_path, diamond_records)
    existing = paper(diamond_records, 34)
    new = paper(diamond_records, 35)
    store(state_path, [old, existing, new])
    feed_path = tmp_path / "ncd_feed.xml"
    module.run_screening(
        app_config, state_path, watch_path, client(app_config.ai, ModelTransport()),
        NOW, feed_path=feed_path,
    )
    guids = {record_key(existing), record_key(new)}
    aliases = sorted(module._aliases(existing))
    (tmp_path / "config").mkdir()
    (tmp_path / "config" / "ai_publication.json").write_text(
        json.dumps({"version": 1, "withheld_identity_aliases": aliases}),
        encoding="utf-8",
    )

    module.publish_ncd_feed(
        state_path, watch_path, feed_path, NOW, 30, module.NCD_FEED_TITLE,
        app_config.publication.base_url,
    )

    assert {item.findtext("guid") for item in ElementTree.parse(feed_path).findall("./channel/item")} == {record_key(new)}


def test_ncd_is_not_subject_to_general_100_candidate_limit(tmp_path, diamond_records, app_config):
    state_path, watch_path, old = initialized(tmp_path, diamond_records)
    records = [paper(diamond_records, i) for i in range(1, 106)]
    store(state_path, [old, *records])
    transport = ModelTransport()
    model = client(app_config.ai, transport)
    stats = ncd_module().run_screening(app_config, state_path, watch_path, model, NOW)
    assert stats.processed == stats.selected == 105
    assert stats.requests == 11
    assert len(ncd_module().load_watch(watch_path)["outbox"]) == 105
    again = ncd_module().run_screening(app_config, state_path, watch_path, model, NOW)
    assert again.processed == again.requests == 0
    assert len(transport.calls) == 11


def test_partial_model_failure_keeps_unscreened_for_next_run(tmp_path, diamond_records, app_config, capsys):
    state_path, watch_path, old = initialized(tmp_path, diamond_records)
    store(state_path, [old, *[paper(diamond_records, i) for i in range(1, 12)]])
    transport = ModelTransport(outcomes=[RuntimeError("test-secret")])
    stats = ncd_module().run_screening(app_config, state_path, watch_path, client(app_config.ai, transport), NOW)
    assert stats.failed is True
    watch = ncd_module().load_watch(watch_path)
    assert len(watch["reviews"]) == len(watch["outbox"]) == 1
    transport = ModelTransport()
    retry = ncd_module().run_screening(app_config, state_path, watch_path, client(app_config.ai, transport), NOW + timedelta(hours=6))
    assert retry.processed == 10
    assert len(ncd_module().load_watch(watch_path)["outbox"]) == 11
    assert "test-secret" not in capsys.readouterr().err


def test_rejected_paper_with_new_abstract_is_reconsidered(tmp_path, diamond_records, app_config):
    state_path, watch_path, old = initialized(tmp_path, diamond_records)
    record = paper(diamond_records, abstract="")
    store(state_path, [old, record])
    first = ModelTransport(rejected=[record_key(record)])
    ncd_module().run_screening(app_config, state_path, watch_path, client(app_config.ai, first), NOW)
    record.abstract = "Continuous nanocrystalline diamond film growth was measured."
    store(state_path, [old, record])
    second = ModelTransport()
    stats = ncd_module().run_screening(app_config, state_path, watch_path, client(app_config.ai, second), NOW)
    assert stats.selected == 1


def test_aliases_and_doi_upgrade_do_not_duplicate_notification(tmp_path, diamond_records, app_config):
    state_path, watch_path, old = initialized(tmp_path, diamond_records)
    record = paper(diamond_records, doi=None)
    store(state_path, [old, record])
    model = client(app_config.ai, ModelTransport())
    ncd_module().run_screening(app_config, state_path, watch_path, model, NOW)
    upgraded = replace(record, doi="10.1000/new-doi", url="https://doi.org/10.1000/new-doi")
    store(state_path, [old, upgraded])
    stats = ncd_module().run_screening(app_config, state_path, watch_path, model, NOW)
    assert stats.processed == 0
    assert len(ncd_module().load_watch(watch_path)["outbox"]) == 1


def test_original_abstract_enrichment_is_scoped_to_ncd_candidates(tmp_path, diamond_records, app_config):
    state_path, watch_path, old = initialized(tmp_path, diamond_records)
    record = paper(diamond_records, abstract="")
    store(state_path, [old, record, paper(diamond_records, 3, title="Diamond quantum bulk crystal", abstract="")])

    class Enricher:
        def enrich(self, state, keys):
            assert set(state.papers) == set(keys) == {record_key(record)}
            state.papers[record_key(record)].abstract = "ENRICHED original NCD abstract"
            return EnrichmentStats(enriched=1)

    transport = ModelTransport()
    ncd_module().run_screening(app_config, state_path, watch_path, client(app_config.ai, transport), NOW, enricher=Enricher())
    request = json.loads(transport.calls[0]["messages"][-1]["content"])
    assert request["papers"][0]["abstract"] == "ENRICHED original NCD abstract"


def test_repository_assets_never_enter_ncd_screening(tmp_path, diamond_records, app_config):
    state_path, watch_path, old = initialized(tmp_path, diamond_records)
    store(state_path, [old, paper(diamond_records, doi="10.71947/arim.ncd-dataset")])
    transport = ModelTransport()
    stats = ncd_module().run_screening(app_config, state_path, watch_path, client(app_config.ai, transport), NOW)
    assert stats.processed == stats.requests == 0


def test_pending_bark_messages_are_independent_durable_and_only_retry_failures(tmp_path, diamond_records, app_config):
    state_path, watch_path, old = initialized(tmp_path, diamond_records)
    records = [paper(diamond_records, i) for i in (1, 2)]
    store(state_path, [old, *records])
    ncd_module().run_screening(app_config, state_path, watch_path, client(app_config.ai, ModelTransport()), NOW)
    calls = []

    def sender(token, plan):
        assert token == "bark-test-secret"
        assert len(plan.messages) == 1
        calls.append(plan.messages[0])
        return (len(calls) != 1,)

    first = ncd_module().deliver_pending(watch_path, "bark-test-secret", NOW, sender=sender)
    assert first.accepted == first.failed == 1
    watch = ncd_module().load_watch(watch_path)
    assert sum(item["sent_at"] is not None for item in watch["outbox"].values()) == 1
    assert all("DOI：" in message.body and "摘要：" in message.body for message in calls)
    assert {message.url for message in calls} == {p.url for p in records}
    second = ncd_module().deliver_pending(watch_path, "bark-test-secret", NOW, sender=sender)
    assert (second.accepted, second.failed) == (1, 0)
    assert len(calls) == 3
    third = ncd_module().deliver_pending(watch_path, "bark-test-secret", NOW, sender=sender)
    assert third.accepted == third.failed == 0
    assert len(calls) == 3
    assert "bark-test-secret" not in watch_path.read_text(encoding="utf-8")


def test_missing_bark_token_preserves_outbox(tmp_path, diamond_records, app_config):
    state_path, watch_path, old = initialized(tmp_path, diamond_records)
    store(state_path, [old, paper(diamond_records)])
    ncd_module().run_screening(app_config, state_path, watch_path, client(app_config.ai, ModelTransport()), NOW)
    before = watch_path.read_bytes()
    with pytest.raises(ValueError, match="BARK_TOKEN"):
        ncd_module().deliver_pending(watch_path, "", NOW)
    assert watch_path.read_bytes() == before


def test_corrupt_watch_is_not_reset(tmp_path):
    path = tmp_path / "watch.json"
    path.write_text('{"version":1,"outbox":{}}', encoding="utf-8")
    with pytest.raises(ValueError, match="invalid NCD watch"):
        ncd_module().load_watch(path)
    assert path.read_text(encoding="utf-8") == '{"version":1,"outbox":{}}'


def test_smoke_test_is_single_paper_marked_and_does_not_replay_history(tmp_path, diamond_records, app_config):
    state_path, watch_path, old = initialized(tmp_path, diamond_records)
    stats = ncd_module().run_screening(app_config, state_path, watch_path, client(app_config.ai, ModelTransport()), NOW, smoke_paper_key=record_key(old))
    watch = ncd_module().load_watch(watch_path)
    assert stats.processed == stats.selected == 1
    assert watch["reviews"] == {}
    assert len(watch["outbox"]) == 1
    assert "测试" in next(iter(watch["outbox"].values()))["title"]


def test_collection_prefilter_keeps_chinese_and_ncd_acronyms(diamond_records, query_rules):
    from diamond_feed.filtering import matches_rules
    for title in ("纳米晶金刚石薄膜生长", "NCD growth on GaN", "UNCD electrodes"):
        assert matches_rules(paper(diamond_records, title=title, abstract=""), query_rules)
    assert not matches_rules(paper(diamond_records, title="UNCDisease", abstract=""), query_rules)


def test_rejected_doi_upgrade_updates_review_without_repeated_model_requests(tmp_path, diamond_records, app_config):
    state_path, watch_path, old = initialized(tmp_path, diamond_records)
    record = paper(diamond_records, doi=None, abstract="Nanodiamond particles in suspension.")
    store(state_path, [old, record])
    ncd_module().run_screening(app_config, state_path, watch_path, client(app_config.ai, ModelTransport(rejected=[record_key(record)])), NOW)
    upgraded = replace(record, doi="10.1000/upgraded", abstract="A different experiment with isolated nanodiamond particles.")
    store(state_path, [old, upgraded])
    model = client(app_config.ai, ModelTransport(rejected=[record_key(upgraded)]))
    ncd_module().run_screening(app_config, state_path, watch_path, model, NOW)
    again = ncd_module().run_screening(app_config, state_path, watch_path, model, NOW)
    assert again.requests == 0
    assert len(ncd_module().load_watch(watch_path)["reviews"]) == 1


def test_cli_constructs_clients_from_environment_without_exposing_secrets(tmp_path, diamond_records, app_config, monkeypatch, capsys):
    module = ncd_module()
    state_path, watch_path, old = initialized(tmp_path, diamond_records)
    store(state_path, [old, paper(diamond_records)])
    seen = {}

    def factory(key, config):
        seen["deepseek"] = key
        return client(config, ModelTransport())

    def enricher(key, **kwargs):
        seen["semantic"] = key
        return None

    monkeypatch.setattr(module, "DeepSeekClient", factory)
    monkeypatch.setattr(module, "AbstractEnricher", enricher)
    monkeypatch.setenv("DEEPSEEK_API_KEY", "deepseek-test-secret")
    monkeypatch.setenv("SEMANTIC_SCHOLAR_API_KEY", "semantic-test-secret")
    assert module.main(["--screen", "--state", str(state_path), "--watch", str(watch_path)]) == 0
    assert seen == {"deepseek": "deepseek-test-secret", "semantic": "semantic-test-secret"}
    captured = capsys.readouterr()
    assert "test-secret" not in captured.out + captured.err


def test_cli_requires_watch_initialization_without_implicitly_baselining_new_work(tmp_path, monkeypatch):
    monkeypatch.setenv("DEEPSEEK_API_KEY", "test-secret")
    watch = tmp_path / "missing-watch.json"
    assert ncd_module().main(["--screen", "--watch", str(watch)]) == 1
    assert not watch.exists()


def test_same_doi_is_not_pushed_again_after_metadata_update(tmp_path, diamond_records, app_config):
    state_path, watch_path, old = initialized(tmp_path, diamond_records)
    record = paper(diamond_records)
    store(state_path, [old, record])
    model = client(app_config.ai, ModelTransport())
    ncd_module().run_screening(app_config, state_path, watch_path, model, NOW)
    ncd_module().deliver_pending(watch_path, "bark-test-secret", NOW, sender=lambda *_: (True,))
    record.title += " revised title"
    record.abstract += " Additional experimental evidence."
    store(state_path, [old, record])
    assert ncd_module().run_screening(app_config, state_path, watch_path, model, NOW).requests == 0


def test_invalid_screening_batch_is_retried_on_next_run_and_usage_survives(tmp_path, diamond_records, app_config):
    state_path, watch_path, old = initialized(tmp_path, diamond_records)
    store(state_path, [old, paper(diamond_records)])
    first = client(app_config.ai, ModelTransport(outcomes=[{"decisions": []}] * 3))
    stats = ncd_module().run_screening(app_config, state_path, watch_path, first, NOW)
    watch = ncd_module().load_watch(watch_path)
    assert stats.failed is True
    assert watch["reviews"] == watch["outbox"] == {}
    assert watch["usage"][0]["requests"] == 3
    second = client(app_config.ai, ModelTransport())
    assert ncd_module().run_screening(app_config, state_path, watch_path, second, NOW).selected == 1
    assert ncd_module().load_watch(watch_path)["usage"][0]["requests"] == 4


def test_newly_discovered_old_or_undated_ncd_papers_do_not_reach_model(
    tmp_path, diamond_records, app_config,
):
    state_path, watch_path, baseline = initialized(tmp_path, diamond_records)
    stale = [
        paper(diamond_records, 1, published_at=datetime(2015, 1, 1, tzinfo=timezone.utc)),
        paper(diamond_records, 2, published_at=datetime(2016, 1, 1, tzinfo=timezone.utc)),
        paper(diamond_records, 3, published_at=NOW - timedelta(days=31)),
        paper(diamond_records, 4, published_at=NOW, categories=["missing_date"]),
    ]
    current = [
        paper(diamond_records, 5, published_at=NOW - timedelta(days=30)),
        paper(diamond_records, 6, published_at=datetime(2027, 1, 1, tzinfo=timezone.utc)),
    ]
    store(state_path, [baseline, *stale, *current])
    transport = ModelTransport()

    stats = ncd_module().run_screening(
        app_config, state_path, watch_path, client(app_config.ai, transport), NOW,
    )

    assert (stats.processed, stats.selected, stats.requests, stats.failed) == (2, 2, 1, False)
    requested = json.loads(transport.calls[0]["messages"][-1]["content"])["papers"]
    assert {item["key"] for item in requested} == {record_key(p) for p in current}
    watch = ncd_module().load_watch(watch_path)
    assert set(watch["reviews"]) == set(watch["outbox"]) == {record_key(p) for p in current}


def test_ncd_screening_uses_configured_publication_lookback(
    tmp_path, diamond_records, app_config,
):
    state_path, watch_path, baseline = initialized(tmp_path, diamond_records)
    config = replace(app_config, collection=replace(app_config.collection, lookback_days=7))
    stale = paper(diamond_records, 1, published_at=NOW - timedelta(days=8))
    current = paper(diamond_records, 2, published_at=NOW - timedelta(days=7))
    store(state_path, [baseline, stale, current])
    transport = ModelTransport()

    stats = ncd_module().run_screening(
        config, state_path, watch_path, client(config.ai, transport), NOW,
    )

    assert stats.processed == stats.selected == 1
    assert set(ncd_module().load_watch(watch_path)["outbox"]) == {record_key(current)}


def test_delivery_removes_stale_unsent_messages_and_preserves_sent_receipts(
    tmp_path, diamond_records, app_config,
):
    state_path, watch_path, baseline = initialized(tmp_path, diamond_records)
    records = [paper(diamond_records, index) for index in (1, 2, 3, 4)]
    store(state_path, [baseline, *records])
    ncd_module().run_screening(
        app_config, state_path, watch_path, client(app_config.ai, ModelTransport()), NOW,
    )
    watch = ncd_module().load_watch(watch_path)
    receipt_key = record_key(records[2])
    watch["outbox"][receipt_key]["sent_at"] = NOW.isoformat()
    receipt = dict(watch["outbox"][receipt_key])
    watch_path.write_text(json.dumps(watch), encoding="utf-8")
    store(state_path, [
        baseline,
        replace(records[0], published_at=datetime(2015, 1, 1, tzinfo=timezone.utc)),
        replace(records[1], categories=["missing_date"]),
        replace(records[2], published_at=datetime(2016, 1, 1, tzinfo=timezone.utc)),
        records[3],
    ])
    calls = []

    def sender(token, plan):
        calls.extend(plan.messages)
        return (True,)

    stats = ncd_module().deliver_pending(
        watch_path, "bark-test-secret", NOW, sender=sender,
        state_path=state_path, lookback_days=app_config.collection.lookback_days,
    )

    assert (stats.accepted, stats.failed) == (1, 0)
    assert [message.url for message in calls] == [records[3].url]
    saved = ncd_module().load_watch(watch_path)
    assert set(saved["outbox"]) == {receipt_key, record_key(records[3])}
    assert saved["outbox"][receipt_key] == receipt
    assert saved["reviews"] == watch["reviews"]
    assert saved["baseline_aliases"] == watch["baseline_aliases"]


def test_delivery_with_state_does_not_send_messages_without_publication_metadata(
    tmp_path, diamond_records, app_config,
):
    state_path, watch_path, baseline = initialized(tmp_path, diamond_records)
    record = paper(diamond_records)
    store(state_path, [baseline, record])
    ncd_module().run_screening(
        app_config, state_path, watch_path, client(app_config.ai, ModelTransport()), NOW,
    )
    store(state_path, [baseline])
    calls = []

    stats = ncd_module().deliver_pending(
        watch_path, "bark-test-secret", NOW, state_path=state_path,
        sender=lambda token, plan: calls.append(plan) or (True,),
    )

    assert stats.accepted == stats.failed == 0
    assert calls == []
    assert ncd_module().load_watch(watch_path)["outbox"] == {}


def test_delivery_missing_collection_state_preserves_outbox(
    tmp_path, diamond_records, app_config,
):
    state_path, watch_path, baseline = initialized(tmp_path, diamond_records)
    record = paper(diamond_records)
    store(state_path, [baseline, record])
    ncd_module().run_screening(
        app_config, state_path, watch_path, client(app_config.ai, ModelTransport()), NOW,
    )
    before = watch_path.read_bytes()
    calls = []

    with pytest.raises(ValueError, match="collection state"):
        ncd_module().deliver_pending(
            watch_path, "bark-test-secret", NOW, state_path=tmp_path / "missing-state.json",
            sender=lambda token, plan: calls.append(plan) or (True,),
        )

    assert calls == []
    assert watch_path.read_bytes() == before


@pytest.mark.parametrize("lookback_days, expected", [(7, 0), (30, 1)])
def test_delivery_uses_configured_lookback_and_doi_upgrade_aliases(
    tmp_path, diamond_records, app_config, lookback_days, expected,
):
    state_path, watch_path, baseline = initialized(tmp_path, diamond_records)
    record = paper(diamond_records, doi=None, published_at=NOW - timedelta(days=8))
    store(state_path, [baseline, record])
    ncd_module().run_screening(
        app_config, state_path, watch_path, client(app_config.ai, ModelTransport()), NOW,
    )
    store(state_path, [baseline, replace(record, doi="10.1000/upgraded-delivery")])
    calls = []

    stats = ncd_module().deliver_pending(
        watch_path, "bark-test-secret", NOW, state_path=state_path, lookback_days=lookback_days,
        sender=lambda token, plan: calls.append(plan) or (True,),
    )

    assert (stats.accepted, stats.failed) == (expected, 0)
    assert len(calls) == expected
    assert len(ncd_module().load_watch(watch_path)["outbox"]) == expected


def test_cli_delivery_passes_state_and_configured_publication_lookback(
    tmp_path, app_config, monkeypatch,
):
    module = ncd_module()
    state_path, watch_path = tmp_path / "state.json", tmp_path / "watch.json"
    config = replace(app_config, collection=replace(app_config.collection, lookback_days=7))
    seen = {}

    def deliver(watch, token, now, **kwargs):
        seen.update(kwargs)
        return module.DeliveryStats(0, 0)

    monkeypatch.setattr(module, "load_config", lambda path: config)
    monkeypatch.setattr(module, "deliver_pending", deliver)
    monkeypatch.setenv("BARK_TOKEN", "bark-test-secret")

    assert module.main(["--deliver", "--state", str(state_path), "--watch", str(watch_path)]) == 0
    assert seen == {"state_path": state_path, "lookback_days": 7}


LATER = datetime(2027, 1, 3, 12, tzinfo=timezone.utc)
LONG_TITLE = "Low temperature growth of nanocrystalline diamond films on gallium nitride"
SCIENCEDIRECT_ITEM = (
    "<p>Publication date: Available online 2 January 2027</p>"
    "<p><b>Source:</b> Diamond and Related Materials, Volume 162</p>"
    "<p>Author(s): A. Author, B. Author</p>"
)


def rss_copy(diamond_records, index, title, published_at):
    """A ScienceDirect RSS item: no DOI, only bibliographic paragraphs, its own date."""
    return paper(
        diamond_records, index, title=title, abstract=SCIENCEDIRECT_ITEM, doi=None,
        url=f"https://www.sciencedirect.com/science/article/pii/S09259635270000{index:02d}",
        published_at=published_at,
    )


def requested_keys(transport):
    return [
        item["key"]
        for call in transport.calls
        for item in json.loads(call["messages"][-1]["content"])["papers"]
    ]


def test_copy_of_a_sent_paper_dated_another_year_is_neither_screened_nor_pushed(
    tmp_path, diamond_records, app_config,
):
    state_path, watch_path, old = initialized(tmp_path, diamond_records)
    december = datetime(2026, 12, 28, tzinfo=timezone.utc)
    sent = paper(diamond_records, 1, title=LONG_TITLE, published_at=december)
    short = paper(diamond_records, 2, title="Nanocrystalline diamond films", published_at=december)
    store(state_path, [old, sent, short])
    ncd_module().run_screening(app_config, state_path, watch_path, client(app_config.ai, ModelTransport()), LATER)
    ncd_module().deliver_pending(watch_path, "bark-test-secret", LATER, sender=lambda token, plan: (True,))
    january = datetime(2027, 1, 2, tzinfo=timezone.utc)
    copy = rss_copy(diamond_records, 3, "Low-temperature growth of nanocrystalline diamond films on gallium nitride.", january)
    # A short generic title is too weak to equate papers from different years.
    namesake = paper(diamond_records, 4, title="Nanocrystalline diamond films", published_at=january)
    store(state_path, [old, sent, short, copy, namesake])
    transport = ModelTransport()

    stats = ncd_module().run_screening(app_config, state_path, watch_path, client(app_config.ai, transport), LATER)

    assert requested_keys(transport) == [record_key(namesake)]
    assert (stats.processed, stats.selected) == (1, 1)
    outbox = ncd_module().load_watch(watch_path)["outbox"]
    assert set(outbox) == {record_key(sent), record_key(short), record_key(namesake)}


def test_two_copies_screened_in_one_run_queue_a_single_message(tmp_path, diamond_records, app_config):
    state_path, watch_path, old = initialized(tmp_path, diamond_records)
    journal = paper(diamond_records, 1, title=LONG_TITLE, published_at=datetime(2026, 12, 28, tzinfo=timezone.utc))
    rss = rss_copy(diamond_records, 2, LONG_TITLE, datetime(2027, 1, 2, tzinfo=timezone.utc))
    store(state_path, [old, rss, journal])
    model = client(app_config.ai, ModelTransport())

    stats = ncd_module().run_screening(app_config, state_path, watch_path, model, LATER)

    assert (stats.processed, stats.selected) == (2, 1)
    watch = ncd_module().load_watch(watch_path)
    assert list(watch["outbox"]) == [record_key(journal)]
    assert set(watch["reviews"]) == {record_key(journal), record_key(rss)}
    assert ncd_module().run_screening(app_config, state_path, watch_path, model, LATER).requests == 0


def test_pending_copy_expires_but_recent_approved_copy_can_still_send(tmp_path, diamond_records, app_config):
    module = ncd_module()
    state_path, watch_path, old = initialized(tmp_path, diamond_records)
    december = datetime(2026, 12, 31, tzinfo=timezone.utc)
    journal = paper(diamond_records, 1, title=LONG_TITLE, published_at=datetime(2026, 12, 1, tzinfo=timezone.utc))
    rss = rss_copy(diamond_records, 2, LONG_TITLE, datetime(2027, 1, 2, tzinfo=timezone.utc))
    store(state_path, [old, rss, journal])
    model = client(app_config.ai, ModelTransport())
    assert module.run_screening(app_config, state_path, watch_path, model, december).selected == 1
    sender = lambda token, plan: (True,)
    january = december + timedelta(days=2)
    # The old unsent entry falls out of scope before the next successful delivery.
    assert module.deliver_pending(watch_path, "fixture", january, sender=sender).accepted == 0
    assert module.run_screening(app_config, state_path, watch_path, model, january).requests == 0
    assert module.deliver_pending(watch_path, "fixture", january, sender=sender).accepted == 1
    assert module.run_screening(app_config, state_path, watch_path, model, january).requests == 0
    assert module.deliver_pending(watch_path, "fixture", january, sender=sender).accepted == 0
    assert set(module.load_watch(watch_path)["outbox"]) == {record_key(rss)}


def test_earlier_same_year_rss_copy_does_not_override_queued_doi_approval(tmp_path, diamond_records, app_config):
    module = ncd_module()
    state_path, watch_path, old = initialized(tmp_path, diamond_records)
    journal = paper(diamond_records, 1, title=LONG_TITLE, published_at=NOW)
    store(state_path, [old, journal])
    model = client(app_config.ai, ModelTransport())
    assert module.run_screening(app_config, state_path, watch_path, model, NOW).selected == 1
    rss = rss_copy(diamond_records, 2, LONG_TITLE, NOW - timedelta(days=1))
    store(state_path, [old, rss, journal])
    assert module.run_screening(app_config, state_path, watch_path, model, NOW).requests == 0
    assert module.deliver_pending(watch_path, "fixture", NOW, sender=lambda *_: (True,)).accepted == 1
    assert module.deliver_pending(watch_path, "fixture", NOW, sender=lambda *_: (True,)).accepted == 0


def test_sciencedirect_bibliography_is_neither_candidate_evidence_nor_model_input(ai_config, diamond_records):
    module = ncd_module()
    unrelated = rss_copy(diamond_records, 1, "Ultrathin g-C3N4 nanosheets for photocatalytic hydrogen evolution", NOW)
    titled = rss_copy(diamond_records, 2, "Ultrananocrystalline diamond coatings on titanium implants", NOW)
    assert not module.is_ncd_candidate(unrelated)
    assert module.is_ncd_candidate(titled)
    transport = ModelTransport()

    module.screen_ncd_batch([titled], client(ai_config, transport), ai_config, RequestCounter())

    assert json.loads(transport.calls[0]["messages"][-1]["content"])["papers"][0]["abstract"] == ""


def test_prompt_admits_reviews_only_when_ncd_is_the_principal_subject(ai_config, diamond_records):
    transport = ModelTransport()
    ncd_module().screen_ncd_batch([paper(diamond_records)], client(ai_config, transport), ai_config, RequestCounter())
    system = transport.calls[0]["messages"][0]["content"]
    assert "A review or survey qualifies only when NCD/UNCD is its principal subject" in system
    assert "A journal name such as Diamond and Related Materials is not evidence." in system


def test_delivery_spreads_a_burst_over_runs_oldest_first(tmp_path, diamond_records, app_config, capsys):
    state_path, watch_path, old = initialized(tmp_path, diamond_records)
    store(state_path, [old, *[paper(diamond_records, i) for i in range(1, 13)]])
    ncd_module().run_screening(app_config, state_path, watch_path, client(app_config.ai, ModelTransport()), NOW)
    queued_urls = [item["url"] for item in ncd_module().load_watch(watch_path)["outbox"].values()]
    calls = []

    def sender(token, plan):
        calls.extend(plan.messages)
        return (True,)

    with pytest.raises(ValueError, match="delivery limit"):
        ncd_module().deliver_pending(watch_path, "bark-test-secret", NOW, sender=sender, limit=0)
    first = ncd_module().deliver_pending(watch_path, "bark-test-secret", NOW, sender=sender)

    assert (first.accepted, first.failed, first.deferred) == (10, 0, 2)
    assert [message.url for message in calls] == queued_urls[:10]
    assert "NCD messages deferred to the next run: 2" in capsys.readouterr().out
    second = ncd_module().deliver_pending(watch_path, "bark-test-secret", NOW + timedelta(hours=6), sender=sender)
    assert (second.accepted, second.failed, second.deferred) == (2, 0, 0)
    assert [message.url for message in calls] == queued_urls


# Short evidence excerpts from the saved 2026-11 state; no live feed or model.
BROAD_REVIEW = (
    "The evolving role of diamond materials in neuroscience and neuroengineering",
    "This review compares particulate nanodiamonds (NDs), fluorescent NDs, conductive and "
    "nanocrystalline diamond electrodes, and NV-containing diamond sensors across neural "
    "sensing, imaging, neurochemical monitoring, neural interfacing, regenerative engineering "
    "and experimental therapeutic applications.",
)
REAL_NCD_CONTROLS = [
    ("10.1016/j.diamond.2026.114379",
     "Deposition of high-quality nanocrystalline diamond by time-modulated hot-filament chemical vapor deposition",
     "Nanocrystalline diamond films are of growing interest for applications requiring exceptional mechanical, thermal, and chemical stability."),
    ("10.1142/s0218625x26501507", "Tribological Performance of Alternating Multilayer Diamond Films on Si3N4 Ceramic Substrates",
     "Single-layer microcrystalline and nanocrystalline diamond films and alternating multilayer diamond films were deposited on Si3N4 ceramic substrates by hot-filament chemical vapor deposition (HFCVD)."),
    ("10.1016/j.diamond.2026.114358", "Flexible diamond-carbon nanotube hybrid electrodes for multifunctional neural interfacing with enhanced stability",
     "Nitrogen-included ultrananocrystalline diamond films are conformally deposited onto carbon nanotube mats, forming a hybrid platform that combines the excellent biocompatibility and chemical stability of diamond with the flexibility and lightweight nature of carbon nanotube mats."),
    ("10.1002/admi.70695", "Comparative In Vitro Studies of Materials Properties of Uncoated and Multifunctional/Biocompatible Ultrananocrystalline Diamond (UNCD) Coated‐Bioactive Bovine Nanohydroxyapatite Scaffolds for Transformational Bone Tissue Engineering",
     "HRTEM revealed nanoscale structures of HAp and HAp‐UNCD scaffolds."),
    ("10.1002/smll.76977", "Interfacial Engineering of Nanopolycrystalline Diamond Enables Mechanical Reinforcement and Texture‐Enhanced Thermal Transport",
     "Nanopolycrystalline diamond (NPD), composed of randomly oriented nanoscale diamond grains, combines near‐isotropic mechanical response with exceptional hardness and wear resistance."),
    ("10.1016/j.diamond.2026.114340", "Nanocrystalline diamond interface for monitoring electrical activity of fibroblasts when exposed to hydrogen peroxide", ""),
]


def test_ncd_scope_replays_real_false_positive_and_six_positive_controls(diamond_records, ai_config):
    records = [
        paper(diamond_records, doi=doi, title=title, abstract=abstract)
        for doi, title, abstract in [("10.1016/j.actbio.2026.10.054", *BROAD_REVIEW), *REAL_NCD_CONTROLS]
    ]
    decisions = ncd_module().screen_ncd_batch(records, client(ai_config, ModelTransport()), ai_config, RequestCounter())

    assert [d["is_ncd"] for d in decisions] == [False, *([True] * 6)]
    assert "综述" in decisions[0]["reason"]
    assert all(ncd_module().is_ncd_candidate(record) for record in records[1:])


@pytest.mark.parametrize("title,abstract,eligible", [
    ("Diamond electrodes for neuroengineering: a review",
     "This review compares nanodiamond particles, nanocrystalline diamond electrodes, and NV sensors. "
     "The principal focus is on the growth and characterization of nanocrystalline diamond films.", True),
    ("Nanocrystalline diamond electrode interfaces: a review", BROAD_REVIEW[1], True),
    ("Thermal spreaders from polycrystalline diamond", "The diamond films have a grain size of 20 nm.", True),
    ("Structural relaxation and relative stability of nanodiamond morphologies", "", False),
    ("Nanodiamond Lateral Field Emission Diode Devices", SCIENCEDIRECT_ITEM, False),
    ("Nanodiamond seeds for nanocrystalline diamond film growth", SCIENCEDIRECT_ITEM, True),
    ("Multilayered micro-/nanocrystalline CVD diamond films: effect of structural periodicity on morphology and functional properties", "", True),
    ("Nanodiamond seeds for diamond films with nanometric grain size", "", True),
    ("Nano-diamond films deposited by direct current glow discharge assisted chemical vapor deposition", "", True),
    ("Hot-filament chemical vapour deposition of nanodiamond on silicon nitride substrates", "", True),
    ("NCD 薄膜在 GaN 器件上的低温制备", "", True),
])
def test_positive_decision_respects_original_evidence(diamond_records, ai_config, title, abstract, eligible):
    record = paper(diamond_records, title=title, abstract=abstract)
    result, = ncd_module().screen_ncd_batch([record], client(ai_config, ModelTransport()), ai_config, RequestCounter())
    assert result["is_ncd"] is eligible


def legacy_pending(tmp_path, diamond_records, app_config):
    state_path, watch_path, baseline = initialized(tmp_path, diamond_records)
    record = paper(diamond_records, 1, doi="10.1016/j.actbio.2026.10.054", title=BROAD_REVIEW[0], abstract=BROAD_REVIEW[1])
    sent = paper(diamond_records, 2)
    store(state_path, [baseline, record, sent])
    module = ncd_module()
    module.run_screening(app_config, state_path, watch_path, client(app_config.ai, ModelTransport()), NOW)
    watch = module.load_watch(watch_path)
    # Persist real pre-change review/queue shapes, including an old sent receipt.
    for p in (record, sent):
        key = record_key(p)
        metadata = json.dumps([p.title, p.abstract, p.journal], ensure_ascii=False).encode("utf-8")
        decision = dict(is_ncd=True, summary_zh="旧摘要", reason="旧模型认为属于 NCD")
        aliases = module._aliases(p)
        watch["reviews"][key] = dict(aliases=sorted(aliases), fingerprint=hashlib.sha256(metadata).hexdigest(), **decision)
        watch["outbox"][key] = module._outbox_entry(p, decision, aliases, NOW, False)
    watch["outbox"][record_key(sent)]["sent_at"] = NOW.isoformat()
    watch["outbox"][record_key(sent)]["delivery_attempts"] = 1
    watch_path.write_text(json.dumps(watch), encoding="utf-8")
    return state_path, watch_path, record, sent, watch


def test_delivery_holds_legacy_unsent_review_without_touching_accepted_history(tmp_path, diamond_records, app_config):
    state_path, watch_path, record, sent, original = legacy_pending(tmp_path, diamond_records, app_config)
    module = ncd_module()
    calls = []
    stats = module.deliver_pending(watch_path, "test", NOW, state_path=state_path, sender=lambda *args: calls.append(args) or (True,))
    assert not calls and stats.accepted == 0
    assert module.load_watch(watch_path) == original

    broken = client(app_config.ai, ModelTransport(outcomes=[RuntimeError("offline")]))
    assert module.run_screening(app_config, state_path, watch_path, broken, NOW).failed
    module.deliver_pending(watch_path, "test", NOW, state_path=state_path, sender=lambda *args: calls.append(args) or (True,))
    assert not calls
    reviewed = module.run_screening(app_config, state_path, watch_path, client(app_config.ai, ModelTransport()), NOW)
    updated = module.load_watch(watch_path)
    assert (reviewed.processed, reviewed.selected) == (1, 0)
    assert updated["reviews"][record_key(record)]["is_ncd"] is False
    assert record_key(record) not in updated["outbox"]
    assert updated["outbox"][record_key(sent)] == original["outbox"][record_key(sent)]
    assert updated["reviews"][record_key(sent)] == original["reviews"][record_key(sent)]
    assert updated["baseline_aliases"] == original["baseline_aliases"]
    assert module.run_screening(app_config, state_path, watch_path, client(app_config.ai, ModelTransport()), NOW).requests == 0


def test_updated_unsent_evidence_gets_fresh_decision_before_delivery(tmp_path, diamond_records, app_config):
    state_path, watch_path, baseline = initialized(tmp_path, diamond_records)
    module = ncd_module()
    record = paper(diamond_records)
    store(state_path, [baseline, record])
    model = client(app_config.ai, ModelTransport())
    module.run_screening(app_config, state_path, watch_path, model, NOW)
    original = module.load_watch(watch_path)["outbox"][record_key(record)]
    record.abstract += " Thermal conductivity was measured."
    store(state_path, [baseline, record])
    calls = []
    sender = lambda token, plan: calls.extend(plan.messages) or (True,)
    assert module.deliver_pending(watch_path, "test", NOW, state_path=state_path, sender=sender).accepted == 0
    assert not calls

    later = NOW + timedelta(hours=6)
    assert module.run_screening(app_config, state_path, watch_path, model, later).requests == 1
    assert module.load_watch(watch_path)["outbox"][record_key(record)]["created_at"] == original["created_at"]
    assert module.deliver_pending(watch_path, "test", later, state_path=state_path, sender=sender).accepted == 1
    assert len(calls) == 1
    assert module.run_screening(app_config, state_path, watch_path, model, later).requests == 0


def test_implicit_sibling_state_cannot_bypass_pending_revalidation(tmp_path, diamond_records, app_config):
    _, watch_path, _, _, original = legacy_pending(tmp_path, diamond_records, app_config)
    calls = []
    stats = ncd_module().deliver_pending(watch_path, "test", NOW, sender=lambda *args: calls.append(args) or (True,))
    assert not calls and stats.accepted == 0
    assert ncd_module().load_watch(watch_path) == original


def test_two_preexisting_queued_cross_year_copies_make_one_attempt(tmp_path, diamond_records, app_config):
    state_path, watch_path, old = initialized(tmp_path, diamond_records)
    journal = paper(diamond_records, 1, title=LONG_TITLE, published_at=datetime(2026, 12, 28, tzinfo=timezone.utc))
    rss = rss_copy(diamond_records, 2, LONG_TITLE, datetime(2027, 1, 2, tzinfo=timezone.utc))
    store(state_path, [old, journal, rss])
    module = ncd_module()
    module.run_screening(app_config, state_path, watch_path, client(app_config.ai, ModelTransport()), LATER)
    watch = module.load_watch(watch_path)
    key = record_key(rss)
    watch["outbox"][key] = module._outbox_entry(rss, watch["reviews"][key], module._aliases(rss), LATER, False)
    watch_path.write_text(json.dumps(watch), encoding="utf-8")
    calls = []
    stats = module.deliver_pending(watch_path, "test", LATER, state_path=state_path,
                                   sender=lambda token, plan: calls.extend(plan.messages) or (True,))
    assert len(calls) == stats.accepted == 1
    assert calls[0].url == journal.url
    assert set(module.load_watch(watch_path)["outbox"]) == {record_key(journal)}


def test_invalid_json_in_ncd_completion_still_retries(diamond_records, ai_config):
    valid = ModelTransport()
    counter = RequestCounter()

    def transport(*args):
        if counter.used == 1:
            return {"choices": [{"message": {"content": "truncated output {"}}]}
        return valid(*args)

    decisions = ncd_module().screen_ncd_batch([paper(diamond_records)], client(ai_config, transport), ai_config, counter)
    assert counter.used == 2 and decisions[0]["is_ncd"]


def test_ncd_mixed_invalid_decisions_and_json_share_three_actual_attempts(diamond_records, ai_config):
    counter = RequestCounter()
    attempts = []

    def transport(*args):
        attempts.append(1)
        if len(attempts) == 1:
            return {"choices": [{"message": {"content": '{"decisions":[]}'}}]}
        return {"choices": [{"message": {"content": "private truncated output {"}}]}

    with pytest.raises(ValueError, match="^invalid NCD model response$"):
        ncd_module().screen_ncd_batch([paper(diamond_records)], client(ai_config, transport), ai_config, counter)
    assert len(attempts) == counter.used == 3
