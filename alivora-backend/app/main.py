import asyncio
from contextlib import asynccontextmanager, suppress

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse

from .admin import admin
from .api import api
from .db import connect
from .providers import Gateway
from .recordings import cleanup
from .settings import Settings, private_logs


def create_app(transport=None):
    private_logs()
    cfg = Settings()
    engine, sessions = connect()
    gateway = Gateway(cfg, transport)

    @asynccontextmanager
    async def lifespan(app):
        task = asyncio.create_task(cleanup(sessions, cfg.cache_bytes))
        try:
            yield
        finally:
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task
            gateway.client.close()
            engine.dispose()

    app = FastAPI(
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
        lifespan=lifespan,
        redirect_slashes=False,
    )
    app.state.cfg = cfg
    app.state.gateway = gateway
    app.state.sessions = sessions

    @app.exception_handler(RequestValidationError)
    async def invalid(request, exc):
        return JSONResponse({"detail": "Invalid request"}, 422)

    @app.middleware("http")
    async def privacy(request: Request, call_next):
        def deny(code):
            return JSONResponse({"detail": "Request rejected"}, code)

        if cfg.secure and (
            request.url.scheme != "https"
            or request.headers.get("host") != cfg.url.split("//")[1]
        ):
            return deny(400)
        if request.url.query:
            return deny(400)
        if request.method == "POST":
            length = request.headers.get("content-length", "0")
            if not length.isdigit() or len(length) > 6 or int(length) > 32768:
                return deny(413)
            if request.headers.get("transfer-encoding"):
                return deny(400)
            if request.url.path.startswith("/admin"):
                if request.headers.get("origin") != cfg.url:
                    return deny(403)
                if (
                    request.headers.get("content-type", "").split(";")[0]
                    != "application/x-www-form-urlencoded"
                ):
                    return deny(415)
            elif (
                int(length) > 0
                and request.headers.get("content-type", "").split(";")[0]
                != "application/json"
            ):
                return deny(415)
        elif request.method == "GET" and (
            request.headers.get("content-length", "0") != "0"
            or request.headers.get("transfer-encoding")
        ):
            return deny(400)
        try:
            response = await call_next(request)
        except Exception as exc:  # noqa: BLE001 - redact all request failures
            import logging

            logging.getLogger("alivora").error(
                "Unhandled request error (%s)", type(exc).__name__
            )
            # Keep framework tracebacks, form values and provider messages out of production logs.
            response = JSONResponse({"detail": "Temporarily unavailable"}, 503)
        response.headers.update(
            {
                "Cache-Control": "no-store",
                "X-Content-Type-Options": "nosniff",
                "Referrer-Policy": "same-origin",
                "X-Frame-Options": "DENY",
                "Content-Security-Policy": "default-src 'none'; style-src 'self'; form-action 'self'; frame-ancestors 'none'; base-uri 'none'",
            }
        )
        if cfg.secure:
            response.headers["Strict-Transport-Security"] = "max-age=31536000"
        return response

    app.include_router(api)
    app.include_router(admin)
    return app
