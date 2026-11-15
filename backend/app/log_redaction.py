"""Keep shared secrets out of the access log.

MediaMTX 1.11's auth hook is a URL (``authHTTPAddress``) and it cannot send
custom headers, so the shared secret still travels as ``?secret=`` on the
``/api/internal/mediamtx/*`` hooks. That is a known weakness: the value appears
in the URL, and the URL is what uvicorn's access log prints.

The hook is being moved to a header in the MediaMTX image we build; until every
deployment has moved, the query form stays accepted (removing it would take
ingest down), and this filter keeps the value out of the log file and out of
anything that scrapes it.
"""

from __future__ import annotations

import logging
import re

#: Query parameters whose value must never be printed.
_SECRET_QUERY_PARAMS = ("secret", "token", "key", "api_key")

_REDACT = re.compile(
    r"(?i)\b(" + "|".join(_SECRET_QUERY_PARAMS) + r")=[^&\s\"']*"
)


def redact_url(value: str) -> str:
    """Replace the value of any secret-bearing query parameter."""
    return _REDACT.sub(lambda m: f"{m.group(1)}=[redacted]", value)


class AccessLogRedactionFilter(logging.Filter):
    """Rewrites ``uvicorn.access`` records so the logged path is redacted.

    uvicorn passes the full request target (path + query) as the third
    positional argument of the access record. Rewriting it there leaves the
    rest of the line — status, duration — untouched.
    """

    def filter(self, record: logging.LogRecord) -> bool:
        args = record.args
        if not isinstance(args, tuple) or len(args) < 3:
            return True
        target = args[2]
        if isinstance(target, str) and "=" in target:
            args_list = list(args)
            args_list[2] = redact_url(target)
            record.args = tuple(args_list)
        return True


def install_access_log_redaction() -> None:
    """Attach the filter to uvicorn's access logger (idempotent)."""
    logger = logging.getLogger("uvicorn.access")
    if not any(isinstance(f, AccessLogRedactionFilter) for f in logger.filters):
        logger.addFilter(AccessLogRedactionFilter())
