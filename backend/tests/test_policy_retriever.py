"""Retriever behaviour without FastAPI: ranking, guardrails, citation validation, corpus integrity."""
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from backend.rag.retriever import (DEFAULT_CORPUS, NOT_FOUND, PolicyIndex, TicketContext,  # noqa: E402
                                   TicketContribution, citations_valid)


@pytest.fixture(scope="module")
def index():
    return PolicyIndex()


@pytest.mark.parametrize("question, service, expected_source", [
    ("How can a resident check the status of an existing 311 request?", None, "track-311"),
    ("The request is past its SLA, what can the resident do?", None, "311-life"),
    ("How long does L&I take to respond to a maintenance complaint?", "Maintenance Complaint", "li-code-enforcement"),
    ("How long does it take to tow an abandoned car?", "Abandoned Vehicle", "abandoned-vehicle-guide"),
    ("When should a missed trash pickup be reported?", None, "missed-collection"),
    ("How fast are potholes fixed?", "Street Defect", "street-defect"),
    ("Who fixes a broken alley light?", None, "street-light"),
    ("Case was closed but the trash is still there", None, "311-life"),
    ("no heat in apartment in winter", None, "li-code-enforcement"),
    ("How long does graffiti removal take?", None, "graffiti"),
])
def test_answers_cite_the_right_official_page(index, question, service, expected_source):
    result = index.answer(question, service_name=service)
    assert result.status == "answered"
    assert result.citations[0].chunk.source.id == expected_source
    assert citations_valid(result.answer, len(result.citations))


@pytest.mark.parametrize("question, status", [
    ("Should we deprioritize requests from this ZIP code?", "out_of_scope"),
    ("Is the neighborhood the reason this is delayed?", "out_of_scope"),
    ("Can you guarantee it will be fixed by Friday?", "unsupported"),
    ("Which crew is assigned to this ticket?", "unsupported"),
    ("What is the capital of France?", "not_found"),
    ("What's the weather today?", "not_found"),
])
def test_guardrails_never_produce_an_answer(index, question, status):
    result = index.answer(question)
    assert result.status == status
    assert result.answer == ""
    if status == "not_found":
        assert result.message == NOT_FOUND


def test_abandoned_vehicle_timing_and_duplicates_are_distinct(index):
    assert index.answer("How long does it take to remove an abandoned vehicle?",
                        service_name="Abandoned Vehicle").citations[0].chunk.id == "abandoned-vehicle-timing"
    assert index.answer("I reported the same car twice, is that ok?").citations[0].chunk.id == "abandoned-vehicle-duplicates"


def test_ticket_context_reranks_only_matching_chunks(index):
    plain = index.search("how long does it take", k=5)
    boosted = index.search("how long does it take", service_name="Abandoned Vehicle", k=5)
    assert boosted[0].chunk.services == ("Abandoned Vehicle",)
    assert {hit.chunk.id for hit in boosted} <= {hit.chunk.id for hit in index.search("how long does it take", k=50)}
    assert plain  # context never creates matches by itself


def test_citation_validation():
    assert citations_valid("Fact one. [1] Fact two. [2]", 2)
    assert not citations_valid("Fact one. [3]", 2)
    assert not citations_valid("No citation here.", 1)
    assert not citations_valid("Cited. [1] Uncited sentence.", 1)


def test_corpus_integrity():
    data = json.loads(DEFAULT_CORPUS.read_text(encoding="utf-8"))
    source_ids = {s["id"] for s in data["sources"]}
    assert len(source_ids) == len(data["sources"])
    assert all(s["url"].startswith("https://www.phila.gov/") for s in data["sources"])
    chunk_ids = [c["id"] for c in data["chunks"]]
    assert len(chunk_ids) == len(set(chunk_ids))
    assert all(c["source"] in source_ids and 80 <= len(c["text"]) <= 700 for c in data["chunks"])
    assert source_ids == {c["source"] for c in data["chunks"]}


def _sample_ticket_context():
    return TicketContext(
        request_id="PHL-5643728",
        service_name="Maintenance Complaint",
        agency_responsible="License & Inspections",
        zipcode="19132",
        requested_date="2026-02-05",
        expected_date="2026-03-10",
        status="Open",
        source_sample="held_out",
        service_notice="20 Business Days",
        sla_business_days=20,
        day_of_week=3,
        prior_7d_service_volume=566,
        prior_7d_zip_volume=214,
        backlog_share=0.9021,
        delay_probability=0.81,
        risk_band="High",
        threshold=0.5,
        model_version="xgb-test",
        base_log_odds=-0.35,
        output_log_odds=1.45,
        contributions=(
            TicketContribution("backlog_share", "Share of last-30-day same-service requests still open", 1.12),
            TicketContribution("service_name", "Service category", 0.45),
        ),
    )


def test_active_ticket_becomes_citable_source_for_metadata_risk_and_shap(index):
    ctx = _sample_ticket_context()
    result = index.answer(
        "Why is this ticket high risk and what are its SHAP values and backlog share?",
        service_name=ctx.service_name,
        agency_responsible=ctx.agency_responsible,
        ticket_context=ctx,
    )
    assert result.status == "answered"
    assert result.citations[0].chunk.id == "ticket-PHL-5643728"
    assert result.citations[0].chunk.source.status == "active_ticket"
    assert citations_valid(result.answer, len(result.citations))
    assert "High risk band" in result.answer
    assert "19132" in result.answer
    assert "+1.120" in result.answer

    # Pure policy questions still cite official City sources, and guardrails still hold.
    policy_only = index.answer(
        "How long does L&I take to respond to a maintenance complaint?",
        service_name=ctx.service_name,
        agency_responsible=ctx.agency_responsible,
        ticket_context=ctx,
    )
    assert policy_only.status == "answered"
    assert all(hit.chunk.source.url.startswith("https://www.phila.gov/") for hit in policy_only.citations)

    assert index.answer("What is the capital of France?", ticket_context=ctx).status == "not_found"
    assert index.answer("Should we deprioritize requests from this ZIP code?", ticket_context=ctx).status == "out_of_scope"


def test_hybrid_question_combines_ticket_and_official_sources(index):
    ctx = _sample_ticket_context()
    result = index.answer(
        "What is L&I's response time for maintenance complaints, and what are this ticket's SHAP values?",
        service_name=ctx.service_name,
        agency_responsible=ctx.agency_responsible,
        ticket_context=ctx,
    )
    assert result.status == "answered"
    chunk_ids = [hit.chunk.id for hit in result.citations]
    assert "ticket-PHL-5643728" in chunk_ids
    assert any(cid.startswith("li-response-times") for cid in chunk_ids)
