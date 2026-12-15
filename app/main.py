"""The FastAPI application: wiring, routes and error handling.

Run it with:   uvicorn app.main:app --host 127.0.0.1 --port 8000
"""
import logging
from contextlib import asynccontextmanager

import psycopg
from fastapi import Depends, FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

from app import answers, events
from app.auth import Principal, feed_only, get_pool, reader_only
from app.database import describe_db_error, get_database_url, open_pool
from app.errors import ApiError, error_body
from app.schemas import parse_answer_request, parse_event, read_json_object

log = logging.getLogger("synq.api")

HTTP_ERROR_CODES = {404: "not_found", 405: "method_not_allowed"}


def create_app(database_url=None, pool_max_size=None):
    @asynccontextmanager
    async def lifespan(app):
        app.state.pool = open_pool(database_url or get_database_url(), pool_max_size)
        try:
            yield
        finally:
            app.state.pool.close()

    # No /docs, /redoc or /openapi.json: the brief wants every endpoint behind a token.
    app = FastAPI(title="Synq procurement pilot", lifespan=lifespan,
                  docs_url=None, redoc_url=None, openapi_url=None)

    # ------------------------------------------------------------------ routes

    @app.post("/events")
    def post_event(request: Request, principal: Principal = feed_only, body: dict = Depends(read_json_object)):
        # Parameter order matters: FastAPI resolves them left to right, so authentication
        # (401/403) always happens before the body is read or validated.
        event = parse_event(body)
        result = events.record_event(get_pool(request), principal.company_id, event, body)
        content = {
            "status": result.status,
            "event_id": event.event_id,
            "document_id": event.document_id,
            "revision": event.revision,
        }
        if result.original_status:
            content["original_status"] = result.original_status
        return JSONResponse(status_code=201 if result.status == "applied" else 200, content=content)

    @app.post("/answers")
    def post_answer(request: Request, principal: Principal = reader_only, body: dict = Depends(read_json_object)):
        parsed = parse_answer_request(body)
        content = answers.answer_payment_terms(
            get_pool(request), principal.company_id, principal.role, parsed.supplier.strip())
        return JSONResponse(content=content)

    # ---------------------------------------------------------- error handling
    # Every error becomes {"error": {...}} with a fixed message. Nothing from the request
    # body, the SQL or the database URL is ever copied into a response or a log line.

    @app.exception_handler(ApiError)
    async def handle_api_error(request, exc):
        return JSONResponse(status_code=exc.status_code, headers=exc.headers,
                            content=error_body(exc.code, exc.message, exc.details))

    @app.exception_handler(StarletteHTTPException)
    async def handle_http_error(request, exc):
        code = HTTP_ERROR_CODES.get(exc.status_code, "http_error")
        return JSONResponse(status_code=exc.status_code, headers=getattr(exc, "headers", None),
                            content=error_body(code, "Request could not be handled."))

    @app.exception_handler(RequestValidationError)
    async def handle_validation_error(request, exc):
        details = [{"field": ".".join(str(p) for p in e["loc"])[:60], "message": e["msg"]}
                   for e in exc.errors()[:10]]
        return JSONResponse(status_code=422, content=error_body("validation_error", "The request is invalid.", details))

    @app.exception_handler(psycopg.OperationalError)  # also covers pool timeouts and deadlock/serialization failures
    async def handle_db_unavailable(request, exc):
        log.error("database unavailable: %s", describe_db_error(exc))
        return JSONResponse(status_code=503, headers={"Retry-After": "1"},
                            content=error_body("database_unavailable",
                                               "The service is temporarily unavailable. Retrying the same request is safe."))

    @app.exception_handler(psycopg.Error)
    async def handle_db_error(request, exc):
        # str(exc) is deliberately NOT logged: constraint errors quote the offending row.
        log.error("database error: %s", describe_db_error(exc))
        return JSONResponse(status_code=500, content=error_body("internal_error", "An internal error occurred."))

    @app.exception_handler(Exception)
    async def handle_unexpected(request, exc):
        log.error("unexpected error: %s", type(exc).__name__)
        return JSONResponse(status_code=500, content=error_body("internal_error", "An internal error occurred."))

    return app


app = create_app()
