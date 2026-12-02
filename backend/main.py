"""Run from the repository root: python -m uvicorn backend.main:app."""
import json
import logging
import os
import secrets
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from dotenv import load_dotenv
from fastapi import Depends, FastAPI, HTTPException, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, StreamingResponse

# Load local backend settings without overriding variables already supplied by the shell or host.
load_dotenv(Path(__file__).resolve().parent / ".env", override=False)

try:
    from .ml import config as C
except ImportError:
    from ml import config as C

try:
    from .schemas import (BatchPredictionRequest, BatchPredictionResponse, DemoTicket, DemoTicketPage,
                          PolicyAnswer, PolicyCitation, PolicyQuestion, PolicySource, PolicySourceList,
                          Prediction, PredictionRequest, SimilarTicketResponse, TicketInput)
    from .service import InputError, PredictionService
    from .rag.retriever import (NOT_FOUND, PolicyIndex, TicketContext, citations_valid, citation_validation_error,
                                cite_answer_from_hits, normalize_citation_markers)
    from .rag.generator import PolicyGenerator, TRUNCATED_FINISH_REASONS
except ImportError:
    from schemas import (BatchPredictionRequest, BatchPredictionResponse, DemoTicket, DemoTicketPage,
                         PolicyAnswer, PolicyCitation, PolicyQuestion, PolicySource, PolicySourceList,
                         Prediction, PredictionRequest, SimilarTicketResponse, TicketInput)
    from service import InputError, PredictionService
    from rag.retriever import (NOT_FOUND, PolicyIndex, TicketContext, citations_valid, citation_validation_error,
                               cite_answer_from_hits, normalize_citation_markers)
    from rag.generator import PolicyGenerator, TRUNCATED_FINISH_REASONS

log = logging.getLogger("phl311.api")
POLICY_DISCLAIMER = ("Excerpts are short summaries of public City of Philadelphia pages, not a live status "
                     "or a guarantee. Open the original page before relying on it. The delay model runs separately.")


@dataclass(frozen=True)
class Settings:
    art_dir: Path = C.ART_DIR
    cors_origins: tuple[str, ...] = ("http://localhost:5173", "http://127.0.0.1:5173")
    model_threads: int = 1
    connection_string: str | None = None
    policy_corpus: Path = Path(__file__).resolve().parent / "rag" / "corpus.json"
    site_password: str | None = None

    def __post_init__(self):
        if not 1 <= self.model_threads <= 64:
            raise ValueError("PHL311_MODEL_THREADS must be between 1 and 64")

    @classmethod
    def from_env(cls):
        site_password = os.environ.get("PHL311_SITE_PASSWORD", "").strip()
        if not site_password:
            raise ValueError("PHL311_SITE_PASSWORD must be set before starting the backend")
        return cls(
            art_dir=Path(os.environ.get("PHL311_ARTIFACT_DIR", str(C.ART_DIR))).resolve(),
            cors_origins=tuple(origin.strip() for origin in os.environ.get(
                "PHL311_CORS_ORIGINS", ",".join(cls.cors_origins)).split(",") if origin.strip()),
            model_threads=int(os.environ.get("PHL311_MODEL_THREADS", "1")),
            connection_string=os.environ.get("CONN_STRING"),
            policy_corpus=Path(os.environ.get("PHL311_POLICY_CORPUS", str(cls.policy_corpus))).resolve(),
            site_password=site_password,
        )


def get_service(request: Request) -> PredictionService:
    service = request.app.state.service
    if service is None:
        raise HTTPException(status_code=503, detail="Prediction model is not ready")
    return service


def get_policy(request: Request) -> PolicyIndex:
    policy = request.app.state.policy
    if policy is None:
        raise HTTPException(status_code=503, detail="Policy guidance index is not available")
    return policy


def _source(source) -> PolicySource:
    return PolicySource(id=source.id, title=source.title, publisher=source.publisher,
                        url=source.url, retrieved=source.retrieved, audience=source.audience,
                        scope=source.scope, status=source.status)


def _mark_generated_not_found(response: PolicyAnswer) -> None:
    response.status = "not_found"
    response.message = NOT_FOUND
    response.answer = ""
    response.method = "generated"
    response.generation_status = "generated"
    if not response.closest_sources and response.citations:
        response.closest_sources = [c.source for c in response.citations]
    response.citations = []


def _sse(event: str, data: dict) -> str:
    return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or Settings.from_env()

    @asynccontextmanager
    async def lifespan(app):
        # Invalid or missing artifacts fail startup rather than exposing an unusable predictor.
        app.state.service = PredictionService(
            settings.art_dir, settings.model_threads, settings.connection_string)
        # Policy guidance is optional: a broken corpus disables only /policy routes, never scoring.
        try:
            app.state.policy = PolicyIndex(settings.policy_corpus)
        except (OSError, ValueError, KeyError) as error:
            log.error("Policy index failed to load: %s", error)
            app.state.policy = None
        app.state.policy_generator = PolicyGenerator()
        try:
            yield
        finally:
            app.state.service = None
            app.state.policy = None
            app.state.policy_generator = None

    app = FastAPI(
        title="Philadelphia 311 Delay Prediction API", version="1.0.0", lifespan=lifespan,
        description="Scores prepared intake-time features using the saved XGBoost model. "
                    "Historical workload values must be supplied; no City data feed is connected.",
    )
    app.state.service = None
    app.state.policy = None
    app.state.policy_generator = None

    @app.middleware("http")
    async def require_site_password(request: Request, call_next):
        # Preflight carries no credential. CORS validates the requested header before a browser can send it.
        if settings.site_password and request.method != "OPTIONS":
            provided = request.headers.get("X-App-Password", "")
            if not secrets.compare_digest(provided, settings.site_password):
                return JSONResponse(status_code=401, content={"detail": "Password required or incorrect."})
        return await call_next(request)

    # Add CORS after the password middleware so it also decorates authentication failures.
    app.add_middleware(CORSMiddleware, allow_origins=list(settings.cors_origins),
                       allow_methods=["GET", "POST"], allow_headers=["Content-Type", "X-App-Password"])

    @app.exception_handler(RequestValidationError)
    async def validation_error(request, exc):
        # Omit raw input/context so even NaN/Infinity validation failures serialize as valid JSON.
        return JSONResponse(status_code=422, content={"detail": [
            {key: error[key] for key in ("loc", "msg", "type")} for error in exc.errors()
        ]})

    @app.exception_handler(InputError)
    async def input_error(request, exc):
        location = ["body"] if exc.index is None else ["body", "tickets", exc.index]
        return JSONResponse(status_code=422, content={"detail": [
            {"loc": [*location, exc.field], "msg": str(exc), "type": "unsupported_category"}
        ]})

    @app.get("/api/v1/access", tags=["Access"])
    def confirm_access():
        """Confirms that the request passed the site password middleware."""
        return {"access": "granted"}

    @app.post("/api/v1/predictions", response_model=Prediction, tags=["Predictions"])
    def predict(payload: PredictionRequest, service: PredictionService = Depends(get_service)):
        ticket = TicketInput(**payload.model_dump(exclude={"include_explanation"}))
        return service.predict([ticket], payload.include_explanation)[0]

    @app.post("/api/v1/predictions/batch", response_model=BatchPredictionResponse, tags=["Predictions"])
    def predict_batch(payload: BatchPredictionRequest, service: PredictionService = Depends(get_service)):
        return BatchPredictionResponse(predictions=service.predict(
            payload.tickets, payload.include_explanation, batch=True))

    @app.get("/api/v1/tickets", response_model=DemoTicketPage, tags=["Historical demo"])
    def tickets(limit: int = Query(100, ge=1, le=400), offset: int = Query(0, ge=0),
                status: Literal["open", "closed", "all"] = Query("all"),
                service: PredictionService = Depends(get_service)):
        if not service.database and not service.reference_path.is_file():
            raise HTTPException(status_code=503, detail="Historical reference tickets are not installed")
        total, records = service.historical_tickets(status, offset, limit)
        return DemoTicketPage(total=total, tickets=records)

    @app.get("/api/v1/tickets/{request_id}/prediction", response_model=Prediction, tags=["Historical demo"])
    def predict_demo(request_id: str, include_explanation: bool = True,
                     service: PredictionService = Depends(get_service)):
        record = find_ticket(service, request_id)
        return service.predict([record.ticket], include_explanation)[0]

    @app.get("/api/v1/tickets/{request_id}", response_model=DemoTicket, tags=["Historical demo"])
    def ticket_record(request_id: str, service: PredictionService = Depends(get_service)):
        return find_ticket(service, request_id)

    @app.get("/api/v1/tickets/{request_id}/similar", response_model=SimilarTicketResponse, tags=["Historical demo"])
    def similar_records(request_id: str, k: int = Query(3, ge=1, le=10),
                        service: PredictionService = Depends(get_service)):
        ticket = find_ticket(service, request_id)
        if not service.database and not service.reference_path.is_file():
            raise HTTPException(status_code=503, detail="Historical reference tickets are not installed")
        return service.similar(ticket, k)

    def resolve_ticket_context(payload: PolicyQuestion, service: PredictionService | None) -> TicketContext | None:
        if not payload.request_id or service is None:
            return None
        record = service.get_ticket(payload.request_id)
        if record is None:
            return None
        prediction = None
        prediction_error = None
        try:
            prediction = service.predict([record.ticket], include_explanation=True)[0]
        except InputError as error:
            prediction_error = str(error)
        return TicketContext.from_record_and_prediction(record, prediction, prediction_error)

    def prepare_policy_answer(payload: PolicyQuestion, request: Request, policy: PolicyIndex):
        ticket_context = resolve_ticket_context(payload, request.app.state.service)
        service_name = payload.service_name or (ticket_context.service_name if ticket_context else None)
        agency_responsible = payload.agency_responsible or (ticket_context.agency_responsible if ticket_context else None)
        result = policy.answer(payload.question, service_name, agency_responsible, payload.k,
                               ticket_context=ticket_context)
        generation_status = "skipped"
        assessment_status = "skipped"
        generator = request.app.state.policy_generator
        if result.status == "answered":
            generation_status = "streaming" if generator is not None and generator.enabled else "disabled"
        elif result.status == "not_found":
            assessment_status = "pending" if generator is not None and generator.enabled else "disabled"
        response = PolicyAnswer(
            request_id=payload.request_id, status=result.status, message=result.message, answer=result.answer,
            citations=[PolicyCitation(number=n, chunk_id=hit.chunk.id, excerpt=hit.chunk.text,
                                      score=round(hit.score, 3), source=_source(hit.chunk.source))
                       for n, hit in enumerate(result.citations, start=1)],
            closest_sources=[_source(source) for source in result.closest],
            method="retrieval_only",
            generation_status=generation_status,
            assessment_status=assessment_status,
            corpus_version=policy.version, disclaimer=POLICY_DISCLAIMER,
        )
        return result, response, generator, service_name, agency_responsible

    def apply_fit_assessment(payload: PolicyQuestion, result, response: PolicyAnswer, generator,
                             policy: PolicyIndex):
        assessment = generator.assess_fit(payload.question, result.assessment_hits, policy.sources)
        if assessment.answer:
            response.fit_assessment = assessment.answer
            response.assessment_status = "generated"
            log.info("policy_fit_assessment_used closest=%s", [hit.chunk.id for hit in result.assessment_hits])
        else:
            response.assessment_status = "truncated" if assessment.truncated else "failed"
        return response

    @app.post("/api/v1/policy/answer", response_model=PolicyAnswer, tags=["Policy guidance"])
    def policy_answer(payload: PolicyQuestion, request: Request, policy: PolicyIndex = Depends(get_policy)):
        """Answer from retrieved City excerpts, with safe retrieval-only fallback."""
        if "text/event-stream" in request.headers.get("accept", ""):
            return policy_answer_stream_response(payload, request, policy)
        result, response, generator, service_name, agency_responsible = prepare_policy_answer(payload, request, policy)
        if response.generation_status == "streaming":
            response.generation_status = "failed"
            generated = generator.generate(payload.question, result.citations,
                                           service_name, agency_responsible, payload.request_id)

            if getattr(generated, "not_found", False) or generated.answer == NOT_FOUND:
                _mark_generated_not_found(response)
                log.info("policy_generation_not_found citations=%s", [hit.chunk.id for hit in result.citations])
            elif generated.answer:
                response.answer = generated.answer
                response.method = "generated"
                response.generation_status = "generated"
                log.info("policy_generation_used citations=%s", [hit.chunk.id for hit in result.citations])
            else:
                response.generation_status = "truncated" if generated.truncated else "failed"
                log.info("policy_generation_fallback reason=%s",
                         generated.finish_reason or "unavailable_or_invalid")
        elif response.assessment_status == "pending":
            apply_fit_assessment(payload, result, response, generator, policy)
        return response

    def policy_answer_stream_response(payload: PolicyQuestion, request: Request, policy: PolicyIndex):
        result, prepared, generator, service_name, agency_responsible = prepare_policy_answer(payload, request, policy)

        def events():
            streaming = prepared.generation_status == "streaming"
            if streaming:
                prepared.answer = ""
            yield _sse("meta", prepared.model_dump(mode="json"))
            if prepared.assessment_status == "pending":
                apply_fit_assessment(payload, result, prepared, generator, policy)
                if prepared.fit_assessment:
                    yield _sse("assessment", {"text": prepared.fit_assessment,
                                                "status": prepared.assessment_status})
            elif streaming:
                pieces = []
                finish_reason = None
                try:
                    for event in generator.stream(payload.question, result.citations,
                                                  service_name, agency_responsible, payload.request_id):

                        if event.text:
                            pieces.append(event.text)
                            yield _sse("token", {"text": event.text})
                        if event.finish_reason:
                            finish_reason = event.finish_reason
                    generated = normalize_citation_markers("".join(pieces).strip())
                    citation_repaired = False
                    if finish_reason in TRUNCATED_FINISH_REASONS:
                        prepared.answer = result.answer
                        prepared.generation_status = "truncated"
                        yield _sse("replace", {"text": result.answer})
                        log.warning("policy_generation_truncated finish_reason=%s", finish_reason)
                    else:
                        if generated == NOT_FOUND:
                            _mark_generated_not_found(prepared)
                            log.info("policy_generation_not_found citations=%s", [hit.chunk.id for hit in result.citations])
                        else:
                            if generated and not citations_valid(generated, len(result.citations)):
                                repaired = cite_answer_from_hits(generated, result.citations)
                                if repaired:
                                    generated, citation_repaired = repaired, True
                            if generated and citations_valid(generated, len(result.citations)):
                                prepared.answer = generated
                                prepared.method = "generated"
                                prepared.generation_status = "generated"
                                log.info("policy_generation_used citations=%s citation_repaired=%s",
                                         [hit.chunk.id for hit in result.citations], citation_repaired)
                            else:
                                prepared.answer = result.answer
                                prepared.generation_status = "failed"
                                yield _sse("replace", {"text": result.answer})
                                reason = citation_validation_error(generated, len(result.citations)) if generated else "empty_response"
                                log.warning("policy_generation_rejected reason=%s finish_reason=%s", reason, finish_reason)
                except Exception as error:
                    prepared.answer = result.answer
                    prepared.generation_status = "failed"
                    yield _sse("replace", {"text": result.answer})
                    log.warning("policy_generation_failed error=%s", type(error).__name__)
            yield _sse("done", prepared.model_dump(mode="json"))

        return StreamingResponse(events(), media_type="text/event-stream",
                                 headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})

    @app.post("/api/v1/policy/answer/stream", tags=["Policy guidance"])
    def policy_answer_stream(payload: PolicyQuestion, request: Request,
                             policy: PolicyIndex = Depends(get_policy)):
        """Explicit server-sent events endpoint for policy answers."""
        return policy_answer_stream_response(payload, request, policy)

    @app.get("/api/v1/policy/sources", response_model=PolicySourceList, tags=["Policy guidance"])
    def policy_sources(policy: PolicyIndex = Depends(get_policy)):
        return PolicySourceList(corpus_version=policy.version,
                                sources=[_source(source) for source in policy.sources])

    return app


def find_ticket(service: PredictionService, request_id: str):
    if not service.database and not service.reference_path.is_file():
        raise HTTPException(status_code=503, detail="Historical ticket data is not installed")
    ticket = service.get_ticket(request_id)
    if ticket is None:
        raise HTTPException(status_code=404, detail="Historical ticket not found")
    return ticket


app = create_app()
