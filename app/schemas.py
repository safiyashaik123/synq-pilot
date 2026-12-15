"""Request parsing and validation (Pydantic v2, strict).

Strict mode means no silent type conversion: "1" is not an int, 1.0 is not an int and
True is not an int. extra="forbid" means unknown fields are rejected, never ignored.
"""
import json
from typing import Literal, Optional

from fastapi import Request
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

from app.errors import ApiError

MAX_BODY_BYTES = 1_000_000
BIGINT_MAX = 2**63 - 1  # revision is stored as a PostgreSQL bigint
UPSERT_ONLY_FIELDS = ("supplier", "visibility", "excerpt")


# ---------------------------------------------------------------- reading the body

def _reject_duplicate_keys(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate key")
        result[key] = value
    return result


def _reject_constant(name):
    raise ValueError("NaN/Infinity are not valid JSON")


async def read_json_object(request: Request) -> dict:
    """FastAPI dependency. Declared AFTER the auth dependency on each route, so an
    unauthenticated caller is answered 401 before we even look at their body."""
    declared = request.headers.get("content-length", "")
    if declared.isdigit() and int(declared) > MAX_BODY_BYTES:
        raise ApiError(413, "payload_too_large", "The request body is too large.")
    raw = await request.body()
    if len(raw) > MAX_BODY_BYTES:
        raise ApiError(413, "payload_too_large", "The request body is too large.")
    try:
        data = json.loads(raw, object_pairs_hook=_reject_duplicate_keys, parse_constant=_reject_constant)
    except (ValueError, RecursionError):  # includes UnicodeDecodeError and JSONDecodeError
        raise ApiError(400, "invalid_json", "The request body is not valid JSON.")
    if not isinstance(data, dict):
        raise ApiError(422, "validation_error", "The request body must be a JSON object.")
    return data


def safe_details(exc: ValidationError):
    """Turn a Pydantic error into [{field, message}] WITHOUT the submitted values.
    (Pydantic's default output echoes the input, which could be a restricted excerpt.)"""
    details = []
    for err in exc.errors()[:10]:
        field = ".".join(str(part) for part in err["loc"]) or "(body)"
        details.append({"field": field[:60], "message": err["msg"]})
    return details


# ---------------------------------------------------------------- shared text checks

def check_text(value):
    """PostgreSQL text cannot hold NUL, and cannot store lone surrogates; without these
    checks such input would reach the database and come back as a 500 instead of a 4xx."""
    if "\x00" in value:
        raise ValueError("must not contain NUL characters")
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        raise ValueError("must be valid Unicode text")
    return value


def check_not_blank(value):
    if not value.strip():
        raise ValueError("must not be empty")
    return value


# ---------------------------------------------------------------- POST /events

class EventIn(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    event_id: str = Field(max_length=256)
    document_id: str = Field(max_length=256)
    revision: int = Field(gt=0, le=BIGINT_MAX)
    operation: Literal["upsert", "withdraw"]
    supplier: Optional[str] = Field(default=None, max_length=256)
    visibility: Optional[Literal["operations", "finance"]] = None
    excerpt: Optional[str] = Field(default=None, max_length=20_000)

    @field_validator("event_id", "document_id", "supplier", "excerpt")
    @classmethod
    def _text_is_storable(cls, value):
        return value if value is None else check_text(value)

    @field_validator("event_id", "document_id")
    @classmethod
    def _ids_not_blank(cls, value):
        return check_not_blank(value)

    @model_validator(mode="after")
    def _shape_matches_operation(self):
        sent = [name for name in UPSERT_ONLY_FIELDS if name in self.model_fields_set]
        if self.operation == "withdraw":
            if sent:  # present at all, even as null: the brief says to OMIT them on withdraw
                raise ValueError("withdraw events must omit supplier, visibility and excerpt")
        else:
            for name in UPSERT_ONLY_FIELDS:
                if getattr(self, name) is None:
                    raise ValueError("upsert events require %s" % name)
            check_not_blank(self.supplier)
            check_not_blank(self.excerpt)
        return self

    def business_fields(self):
        """operation, supplier, visibility, excerpt 'as applicable' (the brief's wording).
        Two events at the same revision conflict only if THESE differ."""
        if self.operation == "withdraw":
            return {"operation": "withdraw"}
        return {"operation": "upsert", "supplier": self.supplier,
                "visibility": self.visibility, "excerpt": self.excerpt}


def parse_event(raw: dict) -> EventIn:
    try:
        return EventIn.model_validate(raw)
    except ValidationError as exc:
        raise ApiError(422, "validation_error", "The event is invalid.", details=safe_details(exc))


# ---------------------------------------------------------------- POST /answers

SUPPORTED_QUESTION = "what are the payment terms?"


class AnswerRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    supplier: str = Field(max_length=256)
    question: str = Field(max_length=500)

    @field_validator("supplier", "question")
    @classmethod
    def _text_is_storable(cls, value):
        return check_text(value)

    @field_validator("supplier")
    @classmethod
    def _supplier_not_blank(cls, value):
        return check_not_blank(value)


def parse_answer_request(raw: dict) -> AnswerRequest:
    try:
        request = AnswerRequest.model_validate(raw)
    except ValidationError as exc:
        raise ApiError(422, "validation_error", "The request is invalid.", details=safe_details(exc))
    # Case and SURROUNDING whitespace are ignored; the words themselves must match.
    if request.question.strip().casefold() != SUPPORTED_QUESTION:
        raise ApiError(422, "unsupported_question",
                       "Only the question 'What are the payment terms?' is supported.")
    return request
