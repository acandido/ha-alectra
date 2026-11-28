"""Log redaction for customer-identifying Green Button resource URLs."""

from __future__ import annotations

import hashlib
import logging
import re

# ESPI resource URLs embed the subscription, usage point and meter IDs.
_URL_RE = re.compile(r"https?://[^\s'\",)\]]*savagedata\.com[^\s'\",)\]]*", re.I)


def _replace(match: re.Match[str]) -> str:
    url = match.group(0)
    kinds = [p for p in url.split("/") if p and not any(c.isdigit() for c in p)]
    kind = kinds[-1] if kinds else "url"
    digest = hashlib.sha1(url.encode()).hexdigest()[:10]
    return f"<{kind} {digest}>"


def redact(text: str) -> str:
    """Replace Green Button resource URLs in text with a type and short hash."""
    return _URL_RE.sub(_replace, text)


class _RedactFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        try:
            message = record.getMessage()
        except Exception:  # noqa: BLE001
            return True
        redacted = redact(message)
        if redacted != message:
            record.msg = redacted
            record.args = None
        return True


_FILTER = _RedactFilter()


def get_logger(name: str) -> logging.Logger:
    """Return a module logger that redacts resource URLs."""
    logger = logging.getLogger(name)
    if _FILTER not in logger.filters:
        logger.addFilter(_FILTER)
    return logger
