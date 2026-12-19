from __future__ import annotations

import logging
import os
import threading
import time
from uuid import uuid4

import requests

from fastapi import FastAPI, Request
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

from app.api.routes import router
from app.core.config import STATIC_DIR, Settings
from app.core.logging_config import configure_structured_logging, request_id_context
from app.services.alchemy_reread_probe import start_reread_probe
from app.services.analytics import EVENT_VISIT, AnalyticsStore
from app.services.pipeline import FlowAnalyzer
from app.services.provider_diagnostic_probe import start_diagnostic


logger = logging.getLogger(__name__)


def _probe_transfer_history(url: str) -> None:
    """One startup check: can the configured RPC endpoint serve transfer history?

    Logs a single line with the outcome. The endpoint and its key are never
    logged, and an error is reported by class or code rather than by message,
    because the message can carry the URL.
    """

    if "alchemy" not in (url or "").lower():
        logger.info("alchemy_history_probe skipped=not_alchemy")
        return
    payload = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "alchemy_getAssetTransfers",
        "params": [
            {
                "fromBlock": "0x0",
                "toBlock": "latest",
                "contractAddresses": ["0xdAC17F958D2ee523a2206206994597C13D831ec7"],
                "category": ["erc20"],
                "maxCount": "0x2",
                "withMetadata": False,
            }
        ],
    }
    try:
        response = requests.post(url, json=payload, timeout=25)
        body = response.json()
    except Exception as exc:  # a probe must never break boot
        logger.info("alchemy_history_probe ok=false reason=%s", type(exc).__name__)
        return
    error = body.get("error") or {}
    if error:
        logger.info(
            "alchemy_history_probe ok=false reason=rpc_error code=%s http=%s",
            error.get("code"),
            getattr(response, "status_code", "?"),
        )
        return
    result = body.get("result") or {}
    transfers = result.get("transfers") or []
    logger.info(
        "alchemy_history_probe ok=true transfers=%s page_key=%s",
        len(transfers),
        bool(result.get("pageKey")),
    )


def _start_history_probe(url: str) -> None:
    """Run the probe off the boot path so startup is not delayed by it."""

    thread = threading.Thread(target=_probe_transfer_history, args=(url,), daemon=True)
    thread.start()


def create_app() -> FastAPI:
    configure_structured_logging()
    settings = Settings.from_env()
    if settings.public_demo:
        # Public demo: hide the auto-generated API docs so the disabled
        # case/watchlist/complaint endpoints are not advertised.
        app = FastAPI(title="Cupel", version="0.1.0", docs_url=None, redoc_url=None, openapi_url=None)
    else:
        app = FastAPI(title="Cupel", version="0.1.0")
    app.state.settings = settings
    app.state.analyzer = FlowAnalyzer(settings)
    if os.getenv("ALCHEMY_HISTORY_PROBE", "false").lower() in {"1", "true", "yes", "on"}:
        _start_history_probe(settings.ethereum_rpc_url)
    start_reread_probe(settings.ethereum_rpc_url)
    start_diagnostic()
    app.state.analytics = AnalyticsStore(
        database_url=settings.database_url,
        sqlite_path=settings.analytics_db_path,
        salt=settings.analytics_salt,
    )
    app.include_router(router)
    app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")

    @app.middleware("http")
    async def log_request(request: Request, call_next):
        request_id = uuid4().hex
        context_token = request_id_context.set(request_id)
        started_at = time.perf_counter()
        status_code = 500
        request_failed = False
        try:
            response = await call_next(request)
            status_code = response.status_code
            response.headers["X-Request-ID"] = request_id
            return response
        except Exception as exc:
            request_failed = True
            logger.error(
                "http_request_failed",
                extra={
                    "event_name": "http_request",
                    "request_id": request_id,
                    "method": request.method,
                    "path": request.url.path,
                    "status_code": status_code,
                    "duration_ms": round((time.perf_counter() - started_at) * 1000, 2),
                    "error_type": type(exc).__name__,
                },
            )
            raise
        finally:
            if not request_failed:
                logger.info(
                    "http_request_completed",
                    extra={
                        "event_name": "http_request",
                        "request_id": request_id,
                        "method": request.method,
                        "path": request.url.path,
                        "status_code": status_code,
                        "duration_ms": round((time.perf_counter() - started_at) * 1000, 2),
                    },
                )
            request_id_context.reset(context_token)

    @app.get("/", include_in_schema=False)
    def index(request: Request) -> FileResponse:
        analytics: AnalyticsStore = request.app.state.analytics
        analytics.safe_record_event(
            EVENT_VISIT,
            visitor_hash=analytics.visitor_hash(
                request.client.host if request.client else None,
                request.headers.get("user-agent"),
            ),
        )
        return FileResponse(STATIC_DIR / "index.html")

    return app


app = create_app()
