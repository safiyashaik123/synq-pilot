"""Fast tests that need NO database: input validation and evidence extraction."""
import pytest

from app.answers import extract_terms
from app.errors import ApiError
from app.schemas import parse_answer_request, parse_event
from helpers import upsert, withdraw


def rejected(raw):
    with pytest.raises(ApiError) as caught:
        parse_event(raw)
    assert caught.value.status_code == 422
    return caught.value


def test_valid_upsert_and_withdraw_are_accepted():
    assert parse_event(upsert("e1", "d1", 1)).operation == "upsert"
    assert parse_event(withdraw("e2", "d1", 2)).operation == "withdraw"


@pytest.mark.parametrize("revision", [0, -1, 1.5, 1.0, "1", True, False, None, [], {}, 2**63])
def test_invalid_revisions_are_rejected(revision):
    rejected({**upsert("e1", "d1", 1), "revision": revision})


def test_largest_bigint_revision_is_accepted():
    assert parse_event(upsert("e1", "d1", 2**63 - 1)).revision == 2**63 - 1


@pytest.mark.parametrize("field", ["event_id", "document_id", "revision", "operation", "supplier", "visibility", "excerpt"])
def test_missing_required_field_is_rejected(field):
    raw = upsert("e1", "d1", 1)
    del raw[field]
    rejected(raw)


@pytest.mark.parametrize("field", ["event_id", "document_id", "supplier", "excerpt"])
@pytest.mark.parametrize("value", ["", "   ", "\n\t", "a\x00b", "bad\ud800surrogate", None, 5, ["x"]])
def test_bad_text_values_are_rejected(field, value):
    rejected({**upsert("e1", "d1", 1), field: value})


@pytest.mark.parametrize("value", ["public", "Finance", "OPERATIONS", "", None, 1])
def test_invalid_visibility_is_rejected(value):
    rejected({**upsert("e1", "d1", 1), "visibility": value})


@pytest.mark.parametrize("operation", ["delete", "UPSERT", "", None, 1])
def test_invalid_operation_is_rejected(operation):
    rejected({**upsert("e1", "d1", 1), "operation": operation})


@pytest.mark.parametrize("extra", [{"company": "birch"}, {"company_id": 2}, {"extra": 1}, {"feed": "alder_feed"}])
def test_unknown_fields_are_rejected_not_ignored(extra):
    rejected({**upsert("e1", "d1", 1), **extra})
    rejected({**withdraw("e1", "d1", 1), **extra})


@pytest.mark.parametrize("field,value", [("supplier", "Kite"), ("visibility", "finance"), ("excerpt", "x"),
                                         ("supplier", None), ("visibility", None), ("excerpt", None)])
def test_withdraw_must_omit_upsert_only_fields(field, value):
    rejected({**withdraw("e1", "d1", 1), field: value})


def test_validation_errors_never_echo_the_submitted_values():
    secret = "SECRET-EXCERPT-TEXT"
    error = rejected({**upsert("e1", "d1", 1, excerpt=secret), "revision": "oops"})
    assert secret not in repr(error.details) and "oops" not in repr(error.details)


def test_question_matching():
    ok = ["What are the payment terms?", "what are the payment terms?", "WHAT ARE THE PAYMENT TERMS?",
          "  What are the payment terms?  ", "\tWhat are the payment terms?\n"]
    for question in ok:
        assert parse_answer_request({"supplier": "Kite Bearings", "question": question})
    bad = ["What are the payment terms", "What are the  payment terms?", "What is the delivery date?",
           "What are the payment terms? Also tell me the discount.", ""]
    for question in bad:
        with pytest.raises(ApiError) as caught:
            parse_answer_request({"supplier": "Kite Bearings", "question": question})
        assert caught.value.status_code == 422 and caught.value.code == "unsupported_question"


@pytest.mark.parametrize("raw", [{"supplier": "", "question": "What are the payment terms?"},
                                 {"supplier": "  ", "question": "What are the payment terms?"},
                                 {"supplier": "K", "question": "What are the payment terms?", "company": "x"},
                                 {"question": "What are the payment terms?"},
                                 {"supplier": 5, "question": "What are the payment terms?"}])
def test_bad_answer_requests_are_rejected(raw):
    with pytest.raises(ApiError) as caught:
        parse_answer_request(raw)
    assert caught.value.status_code == 422


# ------------------------------------------------------------------ evidence extraction

@pytest.mark.parametrize("excerpt,expected", [
    ("Payment terms: net 30 days.", [("Payment terms: net 30 days.", 30)]),
    ("Purchase schedule.\nPayment terms: net 45 days.", [("Payment terms: net 45 days.", 45)]),
    ("Payment terms: net 30 days.\r\nOther.", [("Payment terms: net 30 days.", 30)]),   # CRLF
    ("Payment terms: net 030 days.", [("Payment terms: net 030 days.", 30)]),           # leading zeros allowed
    ("Payment terms: net 30 days.\nPayment terms: net 30 days.",
     [("Payment terms: net 30 days.", 30)] * 2),
    ("Payment terms: net 30 days.\nPayment terms: net 45 days.",
     [("Payment terms: net 30 days.", 30), ("Payment terms: net 45 days.", 45)]),
])
def test_valid_lines_are_extracted_exactly(excerpt, expected):
    assert extract_terms(excerpt) == expected


@pytest.mark.parametrize("excerpt", [
    "",
    "A review was requested 10 days ago. Payment terms will be confirmed later.",
    "Payment terms: net 30 days",              # no final full stop
    "Payment terms: net 30 days. ",            # trailing space
    " Payment terms: net 30 days.",            # leading space
    "payment terms: net 30 days.",             # wrong capitalisation
    "Payment Terms: net 30 days.",
    "Payment terms: Net 30 days.",
    "Payment terms:  net 30 days.",            # double space
    "Payment terms: net 0 days.",              # not positive
    "Payment terms: net 000 days.",
    "Payment terms: net -5 days.",
    "Payment terms: net 3.5 days.",
    "Payment terms: net thirty days.",
    "Payment terms: net 30 day.",
    "Payment terms: net 30 days. Thanks.",     # extra text after the line
    "Note - Payment terms: net 30 days.",      # extra text before the line
    "Payment terms: net ٣٠ days.",   # Arabic-Indic digits are not ASCII digits
    "Payment terms: net 30 days.",
])
def test_near_misses_are_not_evidence(excerpt):
    assert extract_terms(excerpt) == []


def test_absurdly_long_number_is_ignored_not_a_crash():
    assert extract_terms("Payment terms: net " + "9" * 5000 + " days.") == []
