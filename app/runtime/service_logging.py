"""Logging initialization for service entry points only."""

from __future__ import annotations

from .logging import configure_logging, logger


def configure_service_logging() -> bool:
    try:
        from ..config import LOG_JSON, LOG_LEVEL, SECRETS, TZ
    except Exception:
        configure_logging(level="INFO", use_json=False, force=True)
        logger.critical(
            "Cannot load settings or secrets. Run python -m app.config_check for diagnostics",
            extra={"section": "Config", "action": "config_load_failed"},
            exc_info=True,
        )
        return False

    configure_logging(level=LOG_LEVEL, use_json=LOG_JSON, tz=TZ, force=True, secrets=SECRETS.model_dump().values())
    return True
