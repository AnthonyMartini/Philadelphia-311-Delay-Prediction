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
from datetime import date
from pathlib import Path
from urllib.parse import quote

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

_WEEKDAYS = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")

_TICKET_DIRECT_REF = re.compile(
    r"\b(?:this|the\s+pulled[- ]?up|current|selected|active)\s+"
    r"(?:ticket|request|case|record|prediction|estimate|score)\b|\bticket\b",
    re.I,
)
_TICKET_ANALYSIS_TERMS = re.compile(
    r"\b(?:shap|log[- ]?odds?|risk(?:\s+(?:band|factor|factors|score|level))?|"
    r"delay\s+(?:probabilit\w*|risk|estimate|score)|probabilit\w*|predict\w*|estimat\w*|"
    r"threshold|model(?:\s+version)?|base\s+log|output\s+log|contribut\w*|driver\w*|factor\w*|"
    r"breakdown|explain\w*|meta\s*data|feature\w*|backlog(?:\s+share)?|volume|prior\s+7|7[- ]?day|"
    r"summar\w*|overview|details?|"
    r"zip\s*code|zipcode|due(?:\s+date)?|past\s+due|expected\s+date|requested\s+date|"
    r"submitted|closed\s+date|days\s+to\s+close|day\s+of\s+week|weekday|warning\w*|score\w*)\b",
    re.I,
)
_TICKET_IMPLICIT_WHY = re.compile(
    r"\b(?:why\b.*\b(?:delay\w*|late|high|elevated|standard|flagged)|"
    r"(?:its|this)\s+(?:status|category|department|agency|zip|window|sla|due|date|outcome))\b",
    re.I,
)
_POLICY_ORIENTED_HINT = re.compile(
    r"\b(?:how|resident|check|track|escalat\w*|policy|policies|guidance|rule|rules)\b",
    re.I,
)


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


@dataclass(frozen=True)
class TicketContribution:
    """One TreeSHAP log-odds feature contribution for the pulled-up ticket."""

    feature: str
    label: str
    value: float


@dataclass(frozen=True)
class TicketContext:
    """Metadata, model features, risk estimate, and SHAP explanation for a pulled-up ticket."""

    request_id: str | None = None
    service_name: str | None = None
    agency_responsible: str | None = None
    zipcode: str | None = None
    requested_date: str | None = None
    expected_date: str | None = None
    closed_date: str | None = None
    days_to_close: int | None = None
    status: str | None = None
    source_sample: str | None = None
    service_notice: str | None = None
    sla_business_days: int | None = None
    day_of_week: int | None = None
    prior_7d_service_volume: int | None = None
    prior_7d_zip_volume: int | None = None
    backlog_share: float | None = None
    delay_probability: float | None = None
    risk_band: str | None = None
    threshold: float | None = None
    model_version: str | None = None
    warnings: tuple[str, ...] = ()
    base_log_odds: float | None = None
    output_log_odds: float | None = None
    contributions: tuple[TicketContribution, ...] = ()
    prediction_error: str | None = None

    @classmethod
    def from_record_and_prediction(cls, record, prediction=None, prediction_error: str | None = None):
        ticket = record.ticket
        explanation = prediction.explanation if prediction is not None else None
        closed = record.closed_date.isoformat() if record.closed_date else None
        days = (record.closed_date - record.requested_date).days if record.closed_date else None
        return cls(
            request_id=ticket.request_id,
            service_name=ticket.service_name,
            agency_responsible=ticket.agency_responsible,
            zipcode=ticket.zipcode or "Missing",
            requested_date=record.requested_date.isoformat(),
            expected_date=record.expected_date.isoformat() if record.expected_date else None,
            closed_date=closed,
            days_to_close=days,
            status=record.status,
            source_sample=record.source,
            service_notice=record.service_notice,
            sla_business_days=ticket.sla_business_days,
            day_of_week=ticket.day_of_week,
            prior_7d_service_volume=ticket.prior_7d_service_volume,
            prior_7d_zip_volume=ticket.prior_7d_zip_volume,
            backlog_share=ticket.backlog_share,
            delay_probability=prediction.delay_probability if prediction is not None else None,
            risk_band=prediction.risk_band if prediction is not None else None,
            threshold=prediction.threshold if prediction is not None else None,
            model_version=prediction.model_version if prediction is not None else None,
            warnings=tuple(prediction.warnings) if prediction is not None else (),
            base_log_odds=explanation.base_log_odds if explanation is not None else None,
            output_log_odds=explanation.output_log_odds if explanation is not None else None,
            contributions=tuple(
                TicketContribution(c.feature, c.label, c.value) for c in explanation.contributions
            ) if explanation is not None else (),
            prediction_error=prediction_error,
        )


def format_ticket_summary(ctx: TicketContext) -> str:
    """Render a pulled-up ticket's metadata, risk factors, prediction, and SHAP values as prose sentences."""
    request_id = ctx.request_id or "Active ticket"
    sample_label = {
        "held_out": "held-out evaluation sample",
        "training_reference": "training reference sample",
    }.get(ctx.source_sample)
    sample_clause = f" ({sample_label})" if sample_label else ""
    status_label = ctx.status or "Unknown status"
    service_label = ctx.service_name or "Unspecified service"
    dept_label = ctx.agency_responsible or "Unspecified department"
    zip_label = "Not recorded" if not ctx.zipcode or ctx.zipcode == "Missing" else ctx.zipcode
    sentences = [
        f"Ticket {request_id}{sample_clause} is a {status_label} {service_label} request "
        f"assigned to {dept_label} in ZIP {zip_label}."
    ]

    day_label = (
        f"{ctx.day_of_week} ({_WEEKDAYS[ctx.day_of_week]})"
        if ctx.day_of_week is not None and 0 <= ctx.day_of_week <= 6
        else "Not recorded"
    )
    sla_label = f"{ctx.sla_business_days} business days" if ctx.sla_business_days is not None else "Not recorded"
    notice_label = ctx.service_notice or "Not recorded"
    submitted_label = ctx.requested_date or "Not recorded"
    due_label = ctx.expected_date or "Not recorded"
    if ctx.closed_date and ctx.days_to_close is not None:
        closed_clause = f"closed on {ctx.closed_date} ({ctx.days_to_close} days to close)"
    elif ctx.closed_date:
        closed_clause = f"closed on {ctx.closed_date}"
    else:
        closed_clause = "has no recorded closure date"
    sentences.append(
        f"It was submitted on {submitted_label} on weekday {day_label}, with promised window {notice_label} "
        f"(SLA {sla_label}), due date {due_label}, and {closed_clause}."
    )

    svc_vol = ctx.prior_7d_service_volume if ctx.prior_7d_service_volume is not None else "Not recorded"
    zip_vol = ctx.prior_7d_zip_volume if ctx.prior_7d_zip_volume is not None else "Not recorded"
    backlog_label = f"{ctx.backlog_share * 100:.1f}% ({ctx.backlog_share:.4f})" if ctx.backlog_share is not None else "Not recorded"
    sentences.append(
        f"Intake workload risk factors are {svc_vol} same-service requests in the prior 7 days, "
        f"{zip_vol} same-ZIP requests in the prior 7 days, and a {backlog_label} recent 30-day same-service backlog share."
    )

    if ctx.delay_probability is not None:
        prob_pct = round(ctx.delay_probability * 100)
        thresh_label = f"{ctx.threshold:.2f}" if ctx.threshold is not None else "Not recorded"
        model_label = ctx.model_version or "saved XGBoost model"
        sentences.append(
            f"The delay model (version {model_label}, threshold {thresh_label}) estimates a {prob_pct}% "
            f"delay probability ({ctx.delay_probability:.4f}), placing this ticket in the {ctx.risk_band} risk band."
        )
    elif ctx.prediction_error:
        sentences.append(f"The delay model could not score this ticket: {ctx.prediction_error.rstrip('.')}.")

    if ctx.contributions and ctx.base_log_odds is not None and ctx.output_log_odds is not None:
        base_pct = round(100 / (1 + math.exp(-ctx.base_log_odds)))
        ordered = sorted(ctx.contributions, key=lambda item: abs(item.value), reverse=True)
        items = ", ".join(
            f"{item.label} ({item.feature}): {item.value:+.3f} ({'raises' if item.value >= 0 else 'lowers'})"
            for item in ordered
        )
        sentences.append(
            f"SHAP log-odds explanation moves from base log-odds {ctx.base_log_odds:+.3f} "
            f"({base_pct}% baseline probability) to output log-odds {ctx.output_log_odds:+.3f}, "
            f"with contributions: {items}."
        )
        sentences.append(
            "In this model, log-odds are the natural logarithm of the delay odds p / (1 - p), where 0 log-odds "
            "corresponds to 50% probability, positive SHAP values raise the estimated delay risk, and negative "
            "SHAP values lower it."
        )

    if ctx.warnings:
        sentences.append(f"Model warnings: {'; '.join(w.rstrip('.') for w in ctx.warnings)}.")

    return " ".join(sentences)


def build_ticket_chunk(ctx: TicketContext) -> Chunk:
    """Create a citable RAG source chunk representing the pulled-up ticket and its model explanation."""
    request_id = ctx.request_id or "Active ticket"
    title = f"Pulled-up ticket {request_id}" + (f" — {ctx.service_name}" if ctx.service_name else "")
    source = Source(
        id=f"ticket-{request_id}",
        title=title,
        publisher="Philadelphia 311 Delay Insight (Active Ticket & Model)",
        url=f"#ticket/{quote(request_id, safe='')}",
        retrieved=ctx.requested_date or date.today().isoformat(),
        audience="staff",
        scope="Active ticket metadata, intake workload factors, delay risk score, and SHAP breakdown",
        status="active_ticket",
    )
    return Chunk(
        id=f"ticket-{request_id}",
        source=source,
        text=format_ticket_summary(ctx),
        services=(ctx.service_name,) if ctx.service_name else (),
        departments=(ctx.agency_responsible,) if ctx.agency_responsible else (),
    )


def _ticket_relevance(question: str, ctx: TicketContext | None) -> tuple[bool, bool]:
    """Return (matches_ticket, ticket_primary) based on explicit ticket, risk, SHAP, or metadata intent."""
    if ctx is None:
        return False, False
    direct = bool(_TICKET_DIRECT_REF.search(question))
    if ctx.request_id:
        rid = ctx.request_id.strip()
        if rid and re.search(rf"\b{re.escape(rid)}\b", question, re.I):
            direct = True
    analysis = bool(_TICKET_ANALYSIS_TERMS.search(question))
    implicit = bool(_TICKET_IMPLICIT_WHY.search(question))
    value_match = bool(
        ctx.zipcode and ctx.zipcode != "Missing" and re.search(rf"\b{re.escape(ctx.zipcode)}\b", question)
    )
    matches = direct or analysis or implicit or value_match
    ticket_primary = analysis or implicit or value_match or (direct and not _POLICY_ORIENTED_HINT.search(question))
    return matches, ticket_primary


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
               agency_responsible: str | None = None, k: int = 3,
               ticket_context: TicketContext | None = None) -> PolicyResult:
        if _OUT_OF_SCOPE.search(question):
            result = PolicyResult("out_of_scope", OUT_OF_SCOPE)
        else:
            hits = self.search(question, service_name, agency_responsible, k=max(k, 5))
            relevant = [hit for hit in hits if hit.score >= self.min_score
                        and hit.score >= self.relative_cutoff * hits[0].score][:k]
            matches_ticket, ticket_primary = _ticket_relevance(question, ticket_context)
            if matches_ticket and ticket_context is not None:
                ticket_chunk = build_ticket_chunk(ticket_context)
                base_score = hits[0].score if hits else self.min_score
                ticket_score = round(max(self.min_score + 0.5, base_score * (1.1 if ticket_primary else 0.9)), 3)
                ticket_hit = Hit(ticket_chunk, ticket_score)
                if ticket_primary or not relevant:
                    relevant = [ticket_hit] + relevant[: max(0, k - 1)]
                elif k > 1:
                    relevant = relevant[: k - 1] + [ticket_hit]
            if _UNSUPPORTED.search(question):
                result = PolicyResult("unsupported", UNSUPPORTED, citations=relevant)
            elif not relevant:
                result = PolicyResult("not_found", NOT_FOUND, closest=_unique_sources(hits)[:3],
                                      assessment_hits=hits[:3])
            else:
                answer = " ".join(_cite_each_sentence(hit.chunk.text, n)
                                   for n, hit in enumerate(relevant[:1], start=1))
                message = (
                    "Answered from the active ticket record and indexed official sources."
                    if any(hit.chunk.source.status == "active_ticket" for hit in relevant)
                    else "Answered from indexed official sources."
                )
                result = PolicyResult("answered", message, answer, relevant)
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
