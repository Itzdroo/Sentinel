from __future__ import annotations

import secrets
from datetime import datetime

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import PlainTextResponse
from pydantic import BaseModel, ValidationError
from starlette.concurrency import run_in_threadpool

from app.core.chains import describe_chains
from app.services.analytics import EVENT_ANALYSIS, EVENT_TOKEN_CHECK, AnalyticsStore
from app.core.exceptions import AnalyzerError
from app.models.schemas import (
    AnalysisProfile,
    AnalyzeRequest,
    CaseCreateRequest,
    CaseRecord,
    CaseSummary,
    ComplaintPackage,
    ComplaintReportRequest,
    SankeyPayload,
    WatchlistAlert,
    WatchlistCreateRequest,
    WatchlistEntry,
)
from app.services.complaint import build_complaint_package
from app.services.pipeline import FlowAnalyzer
from app.services.token_check import TokenChecker
from app.services.token_identity import PROTECTED_TOKENS, chain_label
from app.services.watchlist import WatchlistScanner


router = APIRouter(prefix="/api", tags=["analysis"])


def get_analyzer(request: Request) -> FlowAnalyzer:
    return request.app.state.analyzer


def get_analytics(request: Request) -> AnalyticsStore:
    return request.app.state.analytics


def get_token_checker(request: Request) -> TokenChecker:
    return request.app.state.token_checker


def require_admin(request: Request, key: str | None) -> None:
    """Guard the private analytics and signup-export views.

    The app has no user accounts, so these views are protected by a shared
    ADMIN_KEY env var instead. When ADMIN_KEY is not set they are disabled
    entirely (404).
    """
    admin_key = request.app.state.settings.admin_key
    if not admin_key:
        raise HTTPException(status_code=404, detail="Not found")
    provided = request.headers.get("x-admin-key") or key
    if not provided or not secrets.compare_digest(provided, admin_key):
        raise HTTPException(status_code=403, detail="Invalid admin key")


class SignupRequest(BaseModel):
    email: str
    consent: bool = True


def require_not_demo(request: Request) -> None:
    """Block stateful investigation features on public demo instances.

    Cases, the watchlist and complaint reports can carry real complainant
    names, complaint references and investigation notes. The app has no user
    accounts or isolation, so on a publicly shared deployment these endpoints
    are disabled entirely via PUBLIC_DEMO=true.
    """
    if request.app.state.settings.public_demo:
        raise HTTPException(
            status_code=403,
            detail={
                "message": "Case, watchlist and complaint-report features are disabled on this public demo instance.",
                "details": {"public_demo": True},
            },
        )


@router.get("/demo-status")
def demo_status(request: Request) -> dict[str, bool]:
    return {"public_demo": request.app.state.settings.public_demo}


@router.post("/signup", status_code=201)
async def signup(
    payload: SignupRequest,
    analytics: AnalyticsStore = Depends(get_analytics),
) -> dict[str, object]:
    """Optional updates-list signup.

    Intentionally open in demo mode: it is an optional email box for
    visitors who want Cupel updates, not a gate in front of the demo.
    """
    try:
        return await run_in_threadpool(analytics.add_signup, email=payload.email, consent=payload.consent)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail={"message": "Enter a valid email address."}) from exc


@router.get("/analytics/summary")
async def analytics_summary(
    request: Request,
    key: str | None = Query(None),
    analytics: AnalyticsStore = Depends(get_analytics),
) -> dict[str, object]:
    """Private usage counts: visits, analyses, unique visitors, signups."""
    require_admin(request, key)
    return await run_in_threadpool(analytics.summary)


@router.get("/signups")
async def list_signups(
    request: Request,
    key: str | None = Query(None),
    format: str = Query("json", pattern="^(json|csv)$"),
    analytics: AnalyticsStore = Depends(get_analytics),
) -> object:
    """Private export of the updates list, as JSON or CSV."""
    require_admin(request, key)
    if format == "csv":
        csv_text = await run_in_threadpool(analytics.signups_csv)
        return PlainTextResponse(csv_text, media_type="text/csv")
    signups = await run_in_threadpool(analytics.list_signups)
    return {"signups": signups, "count": len(signups)}


def parse_optional_datetime(value: str | None) -> datetime | None:
    if value is None:
        return None
    trimmed = value.strip()
    if not trimmed:
        return None
    return datetime.fromisoformat(trimmed)


@router.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok"}


@router.get("/chains")
def list_chains() -> dict[str, object]:
    return {"chains": describe_chains()}


@router.get("/analyze", response_model=SankeyPayload)
async def analyze_get(
    target: str = Query(..., min_length=42, max_length=66),
    from_block: int = Query(..., ge=0),
    to_block: str = Query("latest"),
    max_depth: int = Query(1, ge=0, le=4),
    narrow_block_window: int = Query(2, ge=0, le=100),
    analysis_profile: AnalysisProfile = Query("incident_response"),
    chain: str = Query("ethereum"),
    max_total_logs: int | None = Query(None, ge=1, le=100_000),
    use_cache: bool = Query(True),
    incident_started_at: str | None = Query(None),
    complaint_received_at: str | None = Query(None),
    http_request: Request = None,
    analyzer: FlowAnalyzer = Depends(get_analyzer),
    analytics: AnalyticsStore = Depends(get_analytics),
) -> SankeyPayload:
    try:
        request = AnalyzeRequest(
            target=target,
            from_block=from_block,
            to_block=to_block,
            max_depth=max_depth,
            narrow_block_window=narrow_block_window,
            analysis_profile=analysis_profile,
            chain=chain,
            max_total_logs=max_total_logs,
            use_cache=use_cache,
            incident_started_at=parse_optional_datetime(incident_started_at),
            complaint_received_at=parse_optional_datetime(complaint_received_at),
        )
    except ValidationError as exc:
        raise HTTPException(
            status_code=422,
            detail={"message": "Invalid analysis request", "details": {"errors": exc.errors(include_context=False)}},
        ) from exc
    return await _run_analysis(analyzer, request, analytics=analytics, http_request=http_request)


@router.post("/analyze", response_model=SankeyPayload)
async def analyze_post(
    request: AnalyzeRequest,
    http_request: Request = None,
    analyzer: FlowAnalyzer = Depends(get_analyzer),
    analytics: AnalyticsStore = Depends(get_analytics),
) -> SankeyPayload:
    return await _run_analysis(analyzer, request, analytics=analytics, http_request=http_request)


async def _run_analysis(
    analyzer: FlowAnalyzer,
    request: AnalyzeRequest,
    *,
    analytics: AnalyticsStore | None = None,
    http_request: Request | None = None,
) -> SankeyPayload:
    try:
        payload = await run_in_threadpool(analyzer.analyze, request)
    except AnalyzerError as exc:
        raise HTTPException(status_code=exc.status_code, detail={"message": exc.message, "details": exc.details}) from exc
    if analytics is not None:
        visitor = None
        if http_request is not None:
            visitor = analytics.visitor_hash(
                http_request.client.host if http_request.client else None,
                http_request.headers.get("user-agent"),
            )
        analytics.safe_record_event(EVENT_ANALYSIS, visitor_hash=visitor)
    return payload

@router.post("/cases", response_model=CaseSummary, status_code=201)
async def create_case(
    body: CaseCreateRequest,
    analyzer: FlowAnalyzer = Depends(get_analyzer),
    _: None = Depends(require_not_demo),
) -> CaseSummary:
    payload = await _run_analysis(analyzer, body.request)
    record = analyzer.cases.create(name=body.name, request=body.request, payload=payload, notes=body.notes)
    return record


@router.get("/cases", response_model=list[CaseSummary])
def list_cases(analyzer: FlowAnalyzer = Depends(get_analyzer), _: None = Depends(require_not_demo)) -> list[CaseSummary]:
    return analyzer.cases.list()


@router.get("/cases/{case_id}", response_model=CaseRecord)
def get_case(case_id: str, analyzer: FlowAnalyzer = Depends(get_analyzer), _: None = Depends(require_not_demo)) -> CaseRecord:
    record = analyzer.cases.get(case_id)
    if record is None:
        raise HTTPException(status_code=404, detail={"message": "Case not found", "details": {"case_id": case_id}})
    return record


@router.delete("/cases/{case_id}")
def delete_case(case_id: str, analyzer: FlowAnalyzer = Depends(get_analyzer), _: None = Depends(require_not_demo)) -> dict[str, object]:
    if not analyzer.cases.delete(case_id):
        raise HTTPException(status_code=404, detail={"message": "Case not found", "details": {"case_id": case_id}})
    return {"deleted": True, "case_id": case_id}

@router.post("/complaint-report", response_model=ComplaintPackage)
async def complaint_report(
    body: ComplaintReportRequest,
    analyzer: FlowAnalyzer = Depends(get_analyzer),
    _: None = Depends(require_not_demo),
) -> ComplaintPackage:
    payload = await _run_analysis(analyzer, body.request)
    return build_complaint_package(
        payload,
        complainant_name=body.complainant_name,
        complaint_reference=body.complaint_reference,
        registry=analyzer.exchange_registry,
    )


@router.post("/watchlist", response_model=WatchlistEntry, status_code=201)
def add_watch(
    body: WatchlistCreateRequest,
    analyzer: FlowAnalyzer = Depends(get_analyzer),
    _: None = Depends(require_not_demo),
) -> WatchlistEntry:
    return analyzer.watchlist.add(chain=body.chain, address=body.address, label=body.label)


@router.get("/watchlist", response_model=list[WatchlistEntry])
def list_watchlist(analyzer: FlowAnalyzer = Depends(get_analyzer), _: None = Depends(require_not_demo)) -> list[WatchlistEntry]:
    return analyzer.watchlist.list()


@router.delete("/watchlist/{watch_id}")
def delete_watch(watch_id: str, analyzer: FlowAnalyzer = Depends(get_analyzer), _: None = Depends(require_not_demo)) -> dict[str, object]:
    if not analyzer.watchlist.delete(watch_id):
        raise HTTPException(status_code=404, detail={"message": "Watch not found", "details": {"watch_id": watch_id}})
    return {"deleted": True, "watch_id": watch_id}


@router.post("/watchlist/check")
async def check_watchlist(analyzer: FlowAnalyzer = Depends(get_analyzer), _: None = Depends(require_not_demo)) -> dict[str, object]:
    scanner = WatchlistScanner(analyzer.watchlist, analyzer.client_for)
    try:
        return await run_in_threadpool(scanner.check_all)
    except AnalyzerError as exc:
        raise HTTPException(status_code=exc.status_code, detail={"message": exc.message, "details": exc.details}) from exc


@router.get("/watchlist/alerts", response_model=list[WatchlistAlert])
def list_watchlist_alerts(analyzer: FlowAnalyzer = Depends(get_analyzer), _: None = Depends(require_not_demo)) -> list[WatchlistAlert]:
    return analyzer.watchlist.list_alerts()


@router.get("/token-check")
async def token_check(
    address: str = Query(..., min_length=1, max_length=128),
    chain: str = Query("ethereum"),
    http_request: Request = None,
    checker: TokenChecker = Depends(get_token_checker),
    analytics: AnalyticsStore = Depends(get_analytics),
) -> dict[str, object]:
    """Free token identity check: is this contract the token its ticker claims?

    Stateless and open on purpose. There is no case to load and no account to
    make, because the people this is for - a complainant, a police officer
    reading a screenshot, someone in a scam-report group - have an address and
    nothing else. It stays available on the public demo instance for the same
    reason.
    """
    try:
        result = await run_in_threadpool(checker.check, chain, address)
    except AnalyzerError as exc:
        raise HTTPException(
            status_code=exc.status_code,
            detail={"message": exc.message, "details": exc.details},
        ) from exc
    visitor = None
    if http_request is not None:
        visitor = analytics.visitor_hash(
            http_request.client.host if http_request.client else None,
            http_request.headers.get("user-agent"),
        )
    analytics.safe_record_event(EVENT_TOKEN_CHECK, visitor_hash=visitor)
    return result.to_payload()


@router.get("/token-check/protected")
def token_check_protected(chain: str | None = Query(None)) -> dict[str, object]:
    """The contracts the check compares against, so the scope is public."""
    entries = [token for token in PROTECTED_TOKENS if chain is None or token.chain == chain]
    return {
        "count": len(entries),
        "tokens": [
            {
                "chain": token.chain,
                "chain_display": chain_label(token.chain),
                "address": token.address,
                "symbol": token.symbol,
                "name": token.name,
                "decimals": token.decimals,
                "note": token.note,
            }
            for token in entries
        ],
    }
