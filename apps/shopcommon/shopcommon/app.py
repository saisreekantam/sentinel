"""FastAPI app factory shared by all services."""

import time
import uuid
from collections.abc import Callable
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, PlainTextResponse
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest
from starlette.concurrency import run_in_threadpool

from .config import settings
from .faults import InjectedFault, faults
from .http import DownstreamError
from .logging import configure_logging, get_logger, request_id_var
from .metrics import BUILD_INFO, FAULT_ACTIVE, IN_FLIGHT, LATENCY, REQUESTS

log = get_logger("shop.app")

_UNTRACKED = {"/healthz", "/readyz", "/metrics"}


def create_app(
    title: str,
    readiness_check: Callable[[], None] | None = None,
    on_startup: Callable[[], None] | None = None,
    on_shutdown: Callable[[], None] | None = None,
) -> FastAPI:
    configure_logging()

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        BUILD_INFO.labels(settings.service_name, settings.git_sha, settings.build_number, settings.app_version).set(1)
        if on_startup:
            on_startup()
        log.info("service started", extra={"version": settings.app_version})
        yield
        if on_shutdown:
            on_shutdown()
        log.info("service stopping")

    app = FastAPI(title=title, version=settings.app_version, lifespan=lifespan)

    @app.middleware("http")
    async def telemetry(request: Request, call_next):
        rid = request.headers.get("X-Request-ID") or uuid.uuid4().hex[:16]
        token = request_id_var.set(rid)
        path = request.url.path
        tracked = path not in _UNTRACKED
        start = time.perf_counter()
        status = 500
        try:
            if tracked:
                IN_FLIGHT.labels(settings.service_name).inc()
                # Blocking hooks (sleep / CPU burn) run in the threadpool so they slow
                # this request, as a real fault would, without freezing the event loop.
                await run_in_threadpool(faults.apply)
                FAULT_ACTIVE.labels(settings.service_name).set(1 if faults.state().active() else 0)
            response = await call_next(request)
            status = response.status_code
        except InjectedFault:
            log.error("unhandled error while processing request", extra={"path": path, "error": "injected fault"})
            response = JSONResponse({"detail": "internal error"}, status_code=500)
        except Exception:  # noqa: BLE001
            # Starlette would answer 500 from an outer middleware, after this one, and
            # the request log below would be skipped. Handle it here so it is always logged.
            log.exception("unhandled error while processing request", extra={"path": path})
            response = JSONResponse({"detail": "internal error"}, status_code=500)
        finally:
            if tracked:
                IN_FLIGHT.labels(settings.service_name).dec()
        elapsed = time.perf_counter() - start
        if tracked:
            # Use the route template (/orders/{id}) so metric cardinality stays bounded.
            route = getattr(request.scope.get("route"), "path", path)
            REQUESTS.labels(settings.service_name, request.method, route, str(status)).inc()
            LATENCY.labels(settings.service_name, route).observe(elapsed)
            level = log.error if status >= 500 else log.warning if status >= 400 else log.info
            level(
                "request handled",
                extra={
                    "http_method": request.method,
                    "path": path,
                    "route": route,
                    "status": status,
                    "latency_ms": round(elapsed * 1000, 2),
                    "client": request.client.host if request.client else None,
                },
            )
        response.headers["X-Request-ID"] = rid
        response.headers["X-Served-By"] = f"{settings.service_name}@{settings.git_sha}"
        request_id_var.reset(token)
        return response

    @app.exception_handler(DownstreamError)
    async def downstream_failed(_request: Request, exc: DownstreamError):
        return JSONResponse(
            {"detail": f"dependency {exc.target} failed: {exc.detail}"},
            status_code=503 if exc.status is None else 502,
        )

    @app.get("/healthz", include_in_schema=False)
    def healthz():
        return {"status": "ok"}

    @app.get("/readyz", include_in_schema=False)
    def readyz():
        if readiness_check:
            try:
                readiness_check()
            except Exception as exc:  # noqa: BLE001 - any failure means not ready
                log.warning("readiness check failed", extra={"error": str(exc)})
                return JSONResponse({"status": "not ready", "error": str(exc)}, status_code=503)
        return {"status": "ready"}

    @app.get("/metrics", include_in_schema=False)
    def metrics():
        return PlainTextResponse(generate_latest(), media_type=CONTENT_TYPE_LATEST)

    @app.get("/version")
    def version():
        return {
            "service": settings.service_name,
            "version": settings.app_version,
            "git_sha": settings.git_sha,
            "build_number": settings.build_number,
        }

    return app
