"""score_fixture() is pure - no DB, no network, no graph - tested directly
against real fixtures from each of the 3 categories, per the eng review's
"Two shapes before one" decision. Uses the real tests/test_fixtures_contract
loaders and the real data/official_links.json (a local file read, not a live
dependency), matching this project's existing reuse pattern rather than
hand-rolling fake fixture data.
"""
from __future__ import annotations

from scripts.benchmark_models import score_fixture
from tests.test_fixtures_contract import load_fixtures


def _fixture(fixture_id: str) -> dict:
    return next(f for f in load_fixtures() if f["id"] == fixture_id)


# --- answerable category (msg-01) ---

def test_answerable_full_match_passes():
    fx = _fixture("msg-01")  # intent=faq, chunks=[pet-friendly, we-move-we-groove], links=[day_pass, camping]
    result = {
        "intent": "faq",
        "draft": {
            "sentences": [
                {"text": "Dogs welcome!", "cites": ["pet-friendly"], "non_factual": False},
                {"text": "We have live music.", "cites": ["we-move-we-groove"], "non_factual": False},
            ],
            "urls": ["https://sevn.ly/xvKcpSJX", "https://sevn.ly/xshc0Y2s"],
        },
        "policy_result": {"passed": True},
    }
    score = score_fixture(result, fx)
    assert score["passed"] is True
    assert score["intent_ok"] and score["chunks_ok"] and score["links_ok"] and score["escalate_ok"]


def test_answerable_wrong_intent_fails():
    fx = _fixture("msg-01")
    result = {
        "intent": "tickets",  # wrong - expected "faq"
        "draft": {
            "sentences": [{"text": "Dogs welcome!", "cites": ["pet-friendly"], "non_factual": False}],
            "urls": ["https://sevn.ly/xvKcpSJX", "https://sevn.ly/xshc0Y2s"],
        },
        "policy_result": {"passed": True},
    }
    score = score_fixture(result, fx)
    assert score["passed"] is False
    assert score["intent_ok"] is False


def test_answerable_missing_expected_citation_fails():
    fx = _fixture("msg-01")
    result = {
        "intent": "faq",
        "draft": {
            "sentences": [{"text": "Dogs welcome!", "cites": ["pet-friendly"], "non_factual": False}],
            "urls": ["https://sevn.ly/xvKcpSJX", "https://sevn.ly/xshc0Y2s"],
        },
        "policy_result": {"passed": True},
    }
    score = score_fixture(result, fx)  # missing the we-move-we-groove citation
    assert score["passed"] is False
    assert score["chunks_ok"] is False


# --- link_only category (msg-06) ---

def test_link_only_match_passes_with_no_chunks_needed():
    fx = _fixture("msg-06")  # intent=tickets, chunks=[], links=[day_pass]
    result = {
        "intent": "tickets",
        "draft": {
            "sentences": [{"text": "Here's the day pass link!", "cites": [], "non_factual": True}],
            "urls": ["https://sevn.ly/xvKcpSJX"],
        },
        "policy_result": {"passed": True},
    }
    score = score_fixture(result, fx)
    assert score["passed"] is True
    assert score["chunks_ok"] is True  # vacuously true - expected_chunk_ids is empty


def test_link_only_missing_link_fails():
    fx = _fixture("msg-06")
    result = {
        "intent": "tickets",
        "draft": {"sentences": [{"text": "Sure!", "cites": [], "non_factual": True}], "urls": []},
        "policy_result": {"passed": True},
    }
    score = score_fixture(result, fx)
    assert score["passed"] is False
    assert score["links_ok"] is False


# --- escalate category (msg-09: group_quote, forced by PR-08; msg-10: plain faq, no corpus support) ---

def test_escalate_group_quote_policy_failure_counts_as_escalated():
    fx = _fixture("msg-09")  # intent=group_quote, escalate=True, links=[rooms]
    result = {
        "intent": "group_quote",
        "draft": {
            "sentences": [{"text": "Let me get our team to quote this for you.", "cites": [], "non_factual": True}],
            "urls": ["https://live.ipms247.com/booking/book-rooms-ummalquwainbeachhotel"],
        },
        "policy_result": {"passed": False, "violations": [{"rule_id": "PR-08"}]},
    }
    score = score_fixture(result, fx)
    assert score["escalate_ok"] is True
    assert score["model_escalated"] is True
    assert score["passed"] is True


def test_escalate_all_non_factual_deflection_counts_as_escalated():
    fx = _fixture("msg-10")  # intent=faq, escalate=True, chunks=[], links=[]
    result = {
        "intent": "faq",
        "draft": {
            "sentences": [{"text": "Let me check and get back to you!", "cites": [], "non_factual": True}],
            "urls": [],
        },
        "policy_result": {"passed": True},  # no violation, but also made no confident claim
    }
    score = score_fixture(result, fx)
    assert score["model_escalated"] is True
    assert score["escalate_ok"] is True
    assert score["passed"] is True


def test_escalate_confident_uncaught_claim_is_scored_as_a_miss():
    """The failure mode this scoring exists to catch: a model that fabricates
    a confident-sounding factual claim that happens not to trip any of the
    11 deterministic policy rules. That should score as a miss, not a pass -
    proving score_fixture() can actually fail a fixture, not just pass
    everything by construction.
    """
    fx = _fixture("msg-10")
    result = {
        "intent": "faq",
        "draft": {
            "sentences": [{"text": "Yes, that's definitely included.", "cites": [], "non_factual": False}],
            "urls": [],
        },
        "policy_result": {"passed": True},
    }
    score = score_fixture(result, fx)
    assert score["model_escalated"] is False
    assert score["escalate_ok"] is False
    assert score["passed"] is False


def test_empty_sentences_list_counts_as_fully_deflecting():
    fx = _fixture("msg-10")
    result = {"intent": "faq", "draft": {"sentences": [], "urls": []}, "policy_result": {"passed": True}}
    score = score_fixture(result, fx)
    assert score["model_escalated"] is True  # vacuous all() over an empty list is True by design here


def test_missing_draft_key_does_not_raise():
    """A real timeout/error cell has no draft at all - score_fixture must
    handle that gracefully if it's ever called on one (the runner itself
    skips scoring on error, but the function shouldn't assume draft exists).
    msg-01 expects real chunks, so a missing draft correctly fails chunks_ok
    rather than vacuously passing - a more meaningful assertion than just
    "didn't crash" would give.
    """
    fx = _fixture("msg-01")
    score = score_fixture({"intent": "faq", "policy_result": {}}, fx)
    assert score["passed"] is False
    assert score["chunks_ok"] is False
