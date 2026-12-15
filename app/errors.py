"""One error type and one JSON error shape for the whole API.

Every error the client sees looks like:
    {"error": {"code": "machine_readable_code", "message": "Human sentence.", "details": [...]}}
Messages are fixed sentences written by us. They never contain the request body,
SQL, database URLs, tokens or excerpts.
"""


class ApiError(Exception):
    def __init__(self, status_code, code, message, details=None, headers=None):
        super().__init__(code)
        self.status_code = status_code
        self.code = code
        self.message = message
        self.details = details
        self.headers = headers


def error_body(code, message, details=None):
    body = {"code": code, "message": message}
    if details:
        body["details"] = details
    return {"error": body}
