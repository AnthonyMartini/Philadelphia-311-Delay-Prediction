"""Retrieval-only policy guidance over a small corpus of official City of Philadelphia pages.

Implements the rules in backend/ml/prompts/policy_qa_prompt.md without a generative model:
the "answer" is the retrieved official excerpts themselves, each with a numbered citation.
Pure Python (no new dependencies) so it fits the existing Vercel container.
"""
from __future__ import annotations

import json
import logging
import math
import re
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path

log = logging.getLogger("phl311.policy")

DEFAULT_CORPUS = Path(__file__).resolve().parent / "corpus.json"
NOT_FOUND = "I can't find this in the indexed official sources."
OUT_OF_SCOPE = ("Policy guidance can't recommend deprioritizing requests or treat neighborhoods or ZIP codes "
                "as causes of delay. Use the review decision screen for human judgment on this ticket.")
UNSUPPORTED = ("Public City sources don't cover crew assignments, internal escalation rules, or guaranteed "
               "completion dates. The closest official guidance is shown below.")

_STOP = set("""a an the and or but if of to in on at by for with from as is are was were be been being it its
this that these those i we you he she they them our your their my me us do does did doing have has had having
can could should would will shall may might must what which who whom whose when where why how about into over
under again further then once there here all any both each few more most other some such no nor not only own
same so than too very s t just don now get gets got also please tell know need want ask asks asked
resident residents request requests city philadelphia philly""".split())

# Small, hand-written synonym map so everyday phrasing reaches the City's wording.
_SYNONYMS = {
    "car": "vehicle", "cars": "vehicle", "auto": "vehicle", "automobile": "vehicle", "truck": "vehicle",
    "tow": "towed", "towing": "towed", "garbage": "trash", "rubbish": "trash", "litter": "trash",
    "recyclable": "recycling", "pickup": "collection", "collect": "collection", "collected": "collection",
    "lamp": "light", "streetlight": "light", "streetlights": "light", "outage": "light",
    "signal": "traffic", "stoplight": "traffic", "pothole": "pothole", "potholes": "pothole",
    "sla": "sla", "deadline": "sla", "window": "sla", "timeline": "sla", "late": "sla", "overdue": "sla",
    "lni": "l&i", "inspector": "inspection", "inspect": "inspection", "heat": "heat", "heating": "heat",
    "status": "track", "tracking": "track", "lookup": "track", "escalate": "escalated", "escalation": "escalated",
    "supervisor": "escalated", "homeless": "homelessness", "encampment": "homelessness",
    "twice": "multiple", "duplicate": "multiple", "duplicates": "multiple", "repeat": "multiple",
    "resubmit": "multiple", "days": "day", "fix": "repair", "fixed": "repair", "fixing": "repair", "long": "day", "past": "pass", "passed": "pass", "apartment": "residence", "house": "residence",
    "home": "residence", "rental": "residence", "fast": "day", "quickly": "day", "soon": "day", "time": "day",
}

_OUT_OF_SCOPE = re.compile(
    r"\b(deprioriti[sz]e|de-prioriti[sz]e|lower (its )?priority|skip (this|these|it)|ignore (this|these|it)|"
    r"not worth|which (zip|neighbou?rhood|area)s?\b.*\b(slow|delay|worse|ignore|skip)|"
    r"(zip|neighbou?rhood|area|demographic|race|income)s?\b.*\b(cause|causes|caused|reason|because|blame))",
    re.I)
_UNSUPPORTED = re.compile(
    r"\b(guarantee[ds]?|exact (date|day|time)|which crew|what crew|crew (is )?assigned|assigned crew|"
    r"internal (rule|policy|escalation)|tomorrow|by friday|promise)\b", re.I)


def _stem(token: str) -> str:
    for suffix in ("ing", "ed", "es", "s"):
        if len(token) > len(suffix) + 3 and token.endswith(suffix):
            return token[: -len(suffix)]
    return token


def tokenize(text: str) -> list[str]:
    tokens = []
    for raw in re.findall(r"[a-z0-9&]+", text.lower()):
        if raw in _STOP or len(raw) < 2 and not raw.isdigit():
            continue
        tokens.append(_stem(_SYNONYMS.get(raw, raw)))
    return tokens


@dataclass(frozen=True)
class Source:
    id: str
    title: str
    publisher: str
    url: str
    retrieved: str


@dataclass(frozen=True)
class Chunk:
    id: str
    source: Source
    text: str
    services: tuple[str, ...] = ()
    departments: tuple[str, ...] = ()


@dataclass
class Hit:
    chunk: Chunk
    score: float


@dataclass
class PolicyResult:
    status: str  # answered | not_found | unsupported | out_of_scope
    message: str
    answer: str = ""
    citations: list[Hit] = field(default_factory=list)
    closest: list[Source] = field(default_factory=list)


class PolicyIndex:
    """Okapi BM25 over title + chunk text, with a small boost for chunks tagged to the ticket's category."""

    def __init__(self, corpus_path: Path = DEFAULT_CORPUS, k1: float = 1.4, b: float = 0.6,
                 min_score: float = 2.5, relative_cutoff: float = 0.55):
        data = json.loads(Path(corpus_path).read_text(encoding="utf-8"))
        sources = {s["id"]: Source(**s) for s in data["sources"]}
        self.version = data["version"]
        self.chunks = [Chunk(c["id"], sources[c["source"]], c["text"], tuple(c.get("services", ())),
                             tuple(c.get("departments", ()))) for c in data["chunks"]]
        if not self.chunks:
            raise ValueError("Policy corpus has no chunks")
        self.sources = list(sources.values())
        self.k1, self.b, self.min_score, self.relative_cutoff = k1, b, min_score, relative_cutoff
        self._docs = [Counter(tokenize(f"{c.source.title} {c.text}")) for c in self.chunks]
        self._lengths = [sum(doc.values()) for doc in self._docs]
        self._avg = sum(self._lengths) / len(self._lengths)
        df = Counter(term for doc in self._docs for term in doc)
        n = len(self._docs)
        self._idf = {term: math.log(1 + (n - freq + 0.5) / (freq + 0.5)) for term, freq in df.items()}

    def search(self, question: str, service_name: str | None = None,
               agency_responsible: str | None = None, k: int = 3) -> list[Hit]:
        terms = tokenize(question)
        unique_terms = set(terms)
        # A single shared word (e.g. "weather") is not enough evidence when the question has several.
        required = min(2, len(unique_terms))
        hits = []
        for chunk, doc, length in zip(self.chunks, self._docs, self._lengths):
            score = 0.0
            for term in terms:
                tf = doc.get(term, 0)
                if tf:
                    score += self._idf[term] * tf * (self.k1 + 1) / (
                        tf + self.k1 * (1 - self.b + self.b * length / self._avg))
            if score <= 0 or sum(term in doc for term in unique_terms) < required:
                continue
            # Ticket context only re-ranks chunks that already match the question.
            if service_name and service_name.casefold() in (s.casefold() for s in chunk.services):
                score *= 1.3
            elif agency_responsible and agency_responsible.casefold() in (d.casefold() for d in chunk.departments):
                score *= 1.1
            hits.append(Hit(chunk, score))
        hits.sort(key=lambda hit: hit.score, reverse=True)
        return hits[:k]

    def answer(self, question: str, service_name: str | None = None,
               agency_responsible: str | None = None, k: int = 3) -> PolicyResult:
        if _OUT_OF_SCOPE.search(question):
            result = PolicyResult("out_of_scope", OUT_OF_SCOPE)
        else:
            hits = self.search(question, service_name, agency_responsible, k=max(k, 5))
            relevant = [hit for hit in hits if hit.score >= self.min_score
                        and hit.score >= self.relative_cutoff * hits[0].score][:k]
            if _UNSUPPORTED.search(question):
                result = PolicyResult("unsupported", UNSUPPORTED, citations=relevant)
            elif not relevant:
                result = PolicyResult("not_found", NOT_FOUND, closest=_unique_sources(hits)[:3])
            else:
                answer = " ".join(f"{hit.chunk.text} [{n}]" for n, hit in enumerate(relevant[:1], start=1))
                result = PolicyResult("answered", "Answered from indexed official sources.", answer, relevant)
            if result.answer and not citations_valid(result.answer, len(result.citations)):
                result = PolicyResult("not_found", NOT_FOUND, closest=_unique_sources(hits)[:3])
        log.info("policy_question status=%s sources=%s question=%r", result.status,
                 [hit.chunk.id for hit in result.citations], question[:200])
        return result


def citations_valid(answer: str, n_citations: int) -> bool:
    """Every [n] must refer to a returned citation, and every sentence must carry one."""
    cited = [int(n) for n in re.findall(r"\[(\d+)\]", answer)]
    if not cited or any(n < 1 or n > n_citations for n in cited):
        return False
    return all(re.search(r"\[\d+\]", part) for part in re.split(r"(?<=\])\s+", answer.strip()) if part)


def _unique_sources(hits: list[Hit]) -> list[Source]:
    seen, out = set(), []
    for hit in hits:
        if hit.chunk.source.id not in seen:
            seen.add(hit.chunk.source.id)
            out.append(hit.chunk.source)
    return out
