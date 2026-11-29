"""Retriever behaviour without FastAPI: ranking, guardrails, citation validation, corpus integrity."""
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from backend.rag.retriever import DEFAULT_CORPUS, NOT_FOUND, PolicyIndex, citations_valid  # noqa: E402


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
