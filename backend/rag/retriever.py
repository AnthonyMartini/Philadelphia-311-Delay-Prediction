"""Policy passage retrieval over a small corpus of official City of Philadelphia pages.

Uses pure Python BM25 ranking and returns cited excerpts as a useful answer and generation fallback.
The optional generation step is implemented separately in backend/rag/generator.py.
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
    "status": "track", "tracking": "track", "lookup": "track", "check": "track", "checking": "track",
    "look": "track", "view": "track", "ticket": "track", "case": "track", "progress": "track",
    "escalate": "escalated", "escalation": "escalated",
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
    audience: str = "resident"
    scope: str = "Citywide public guidance"
    status: str = "current"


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
    assessment_hits: list[Hit] = field(default_factory=list)


class PolicyIndex:
    """Okapi BM25 over title + chunk text, with a small boost for chunks tagged to the ticket's category."""

    def __init__(self, corpus_path: Path = DEFAULT_CORPUS, k1: float = 1.4, b: float = 0.6,
                 min_score: float = 1.25, relative_cutoff: float = 0.35):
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
            if chunk.source.status == "archived":
                score *= 0.65
            elif chunk.source.status == "scope_limited":
                score *= 0.8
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
                result = PolicyResult("not_found", NOT_FOUND, closest=_unique_sources(hits)[:3],
                                      assessment_hits=hits[:3])
            else:
                answer = " ".join(_cite_each_sentence(hit.chunk.text, n)
                                   for n, hit in enumerate(relevant[:1], start=1))
                result = PolicyResult("answered", "Answered from indexed official sources.", answer, relevant)
            if result.answer and not citations_valid(result.answer, len(result.citations)):
                result = PolicyResult("not_found", NOT_FOUND, closest=_unique_sources(hits)[:3])
        log.info("policy_question status=%s sources=%s question=%r", result.status,
                 [hit.chunk.id for hit in result.citations], question[:200])
        return result


def citations_valid(answer: str, n_citations: int) -> bool:
    """Accept common citation placement while requiring valid citations on each sentence."""
    return citation_validation_error(answer, n_citations) is None


def normalize_citation_markers(answer: str) -> str:
    """Convert named and grouped passage markers to the UI's numbered citation syntax."""
    pattern = re.compile(r"\[(?:source\s*)?#?\s*(\d+(?:\s*,\s*#?\s*\d+)*)\]", re.I)
    return pattern.sub(lambda match: " ".join(
        f"[{number}]" for number in re.findall(r"\d+", match.group(1))), answer)


def cite_answer_from_hits(answer: str, hits: list[Hit]) -> str | None:
    """Attach a retrieved-passage citation to each sentence only when lexical support is strong."""
    text = normalize_citation_markers(answer.strip())
    text = re.sub(r"(?m)^\s*(?:[-*•]\s+|\d+[.)]\s+)", "", text)
    text = re.sub(r"\[(\d+)\]", "", text)
    sentences = [part.strip() for part in re.split(r"(?<=[.!?])\s+", text) if part.strip()]
    if not sentences or not hits:
        return None

    docs = [set(tokenize(f"{hit.chunk.source.title} {hit.chunk.text}")) for hit in hits]
    cited = []
    for sentence in sentences:
        terms = set(tokenize(sentence))
        if not terms:
            # Drop non-factual filler such as "Here's how."; it carries no sourceable claim.
            continue
        best = None
        for index, doc in enumerate(docs):
            shared = terms & doc
            coverage = len(shared) / len(terms)
            required = max(1, min(2, math.ceil(len(terms) * 0.2)))
            if len(shared) < required:
                continue
            candidate = (coverage, len(shared), hits[index].score, index)
            if best is None or candidate > best:
                best = candidate
        if best is None:
            return None
        citation = best[3] + 1
        ending = sentence[-1] if sentence[-1] in ".!?" else ""
        body = sentence[:-1].rstrip() if ending else sentence
        cited.append(f"{body} [{citation}]{ending}")
    return " ".join(cited) if cited else None


def citation_validation_error(answer: str, n_citations: int) -> str | None:
    """Return a safe reason when generated text fails the source citation checks."""
    normalized = normalize_citation_markers(answer.strip())
    cited = [int(number) for number in re.findall(r"\[(\d+)\]", normalized)]
    if not cited:
        return "missing_citation"
    if any(number < 1 or number > n_citations for number in cited):
        return "citation_out_of_range"

    normalized = re.sub(r"(?m)^\s*(?:[-*•]\s+|\d+[.)]\s+)", "", normalized)
    normalized = re.sub(r"[*`]", "", normalized)
    normalized = re.sub(r"([.!?])[\"'’”)]*\s*((?:\[\d+\]\s*)+)",
                        lambda match: f" {match.group(2).strip()}{match.group(1)}", normalized)
    sentences = [part.strip() for part in re.split(r"(?<=[.!?])\s+", normalized) if part.strip()]
    for sentence in sentences:
        sentence = sentence.rstrip("\"'’”)]} ")
        if not re.search(r"\[\d+\]\s*[.!?]?\s*$", sentence):
            return "sentence_missing_citation"
    return None


def _cite_each_sentence(text: str, citation: int) -> str:
    """Keep each sentence in a multi-sentence excerpt independently attributable."""
    parts = re.split(r"(?<=[.!?])\s+", text.strip())
    return " ".join(re.sub(r"([.!?])$", rf" [{citation}]\1", part) if re.search(r"[.!?]$", part)
                     else f"{part} [{citation}]" for part in parts if part)


def _unique_sources(hits: list[Hit]) -> list[Source]:
    seen, out = set(), []
    for hit in hits:
        if hit.chunk.source.id not in seen:
            seen.add(hit.chunk.source.id)
            out.append(hit.chunk.source)
    return out
