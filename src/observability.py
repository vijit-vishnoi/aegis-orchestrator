from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime, timezone
import logging
import os

_thread_id_var: ContextVar[str] = ContextVar("thread_id", default="-")
_fingerprint_var: ContextVar[str] = ContextVar("fingerprint", default="-")


class _ContextFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        if not hasattr(record, "thread_id"):
            record.thread_id = _thread_id_var.get()
        if not hasattr(record, "fingerprint"):
            record.fingerprint = _fingerprint_var.get()
        return True


def configure_logging(service_name: str | None = None) -> None:
    level_name = os.environ.get("LOG_LEVEL", "INFO").upper()
    level = getattr(logging, level_name, logging.INFO)
    service = service_name or "aegis"
    fmt = (
        f"%(asctime)s service={service} level=%(levelname)s logger=%(name)s "
        "thread_id=%(thread_id)s fingerprint=%(fingerprint)s %(message)s"
    )

    root = logging.getLogger()
    if not root.handlers:
        handler = logging.StreamHandler()
        handler.setFormatter(logging.Formatter(fmt))
        handler.addFilter(_ContextFilter())
        root.addHandler(handler)
    else:
        for handler in root.handlers:
            if not any(isinstance(f, _ContextFilter) for f in handler.filters):
                handler.addFilter(_ContextFilter())
            handler.setFormatter(logging.Formatter(fmt))
    root.setLevel(level)


def get_logger(name: str) -> logging.Logger:
    logger = logging.getLogger(name)
    if not any(isinstance(f, _ContextFilter) for f in logger.filters):
        logger.addFilter(_ContextFilter())
    return logger


@contextmanager
def log_context(thread_id: str | None = None, fingerprint: str | None = None):
    thread_token = _thread_id_var.set(thread_id) if thread_id is not None else None
    fp_token = _fingerprint_var.set(fingerprint) if fingerprint is not None else None
    try:
        yield
    finally:
        if thread_token is not None:
            _thread_id_var.reset(thread_token)
        if fp_token is not None:
            _fingerprint_var.reset(fp_token)


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def parse_iso_timestamp(value: str | datetime | None) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    try:
        normalized = value.replace("Z", "+00:00")
        parsed = datetime.fromisoformat(normalized)
        return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def elapsed_seconds(start: str | datetime | None, end: str | datetime | None) -> float | None:
    start_dt = parse_iso_timestamp(start)
    end_dt = parse_iso_timestamp(end)
    if start_dt is None or end_dt is None:
        return None
    return max(0.0, (end_dt - start_dt).total_seconds())
