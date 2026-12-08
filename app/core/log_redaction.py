"""Keep search text and Google OAuth query parameters out of access logs.

uvicorn's access log writes each request line, query string included, so
GET /search?q=<text> would put search text - amounts, payee and person
names - into the logs. Google OAuth URLs can contain authorization codes,
state, or short-lived link grants. Redact only the configured query strings.
"""

import logging

ACCESS_LOGGER = "uvicorn.access"
REDACTED_PATHS = ("/search", "/auth/google/start", "/auth/google/callback")


class SearchQueryRedactor(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        args = record.args
        # uvicorn passes (client, method, full_path, http_version, status).
        if isinstance(args, tuple) and len(args) >= 3 and isinstance(args[2], str):
            path, sep, _query = args[2].partition("?")
            if path.startswith("/auth/google/pending/"):
                record.args = args[:2] + ("/auth/google/pending/[redacted]",) + args[3:]
            elif sep and path in REDACTED_PATHS:
                record.args = args[:2] + ((f"{path}?q=[redacted]" if path == "/search" else f"{path}?[redacted]"),) + args[3:]
        return True


def install_search_redaction() -> None:
    logger = logging.getLogger(ACCESS_LOGGER)
    if not any(isinstance(f, SearchQueryRedactor) for f in logger.filters):
        logger.addFilter(SearchQueryRedactor())
