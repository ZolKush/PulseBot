"""Production configuration validation CLI.

Imports are deliberately deferred until a public wrapper is called.  This is
important for the command-line entrypoint: importing :mod:`app.config` loads
the runtime settings that this command needs to validate.
"""

from __future__ import annotations

import sys


def validate_configuration() -> list[str]:
    from .config.checks import validate_configuration as implementation

    return implementation()


def _safe_error_text(exc: Exception) -> str:
    """Return one printable diagnostic line without a traceback or repr."""
    detail = " ".join(str(exc).split())
    return detail or type(exc).__name__


def main() -> int:
    if sys.argv[1:] == ["--service-log"]:
        from .runtime.logging import logger
        from .runtime.service_logging import configure_service_logging

        if not configure_service_logging():
            return 1
        try:
            errors = validate_configuration()
        except Exception:
            logger.critical("Configuration check failed", exc_info=True)
            return 1
        if errors:
            for error in errors:
                field = error.partition(":")[0]
                logger.critical(
                    "Validation failed. Run python -m app.config_check for diagnostics",
                    extra={"source": field if field.isidentifier() and field.isupper() else "config"},
                )
            return 1
        logger.info("Configuration validated successfully", extra={"action": "config_validated"})
        return 0
    try:
        from .config.checks import main as implementation

        return implementation()
    except Exception as exc:
        # Runtime configuration is imported while resolving ``config.checks``.
        # Keep this outer guard even though checks.main handles validation-time
        # failures: settings errors can happen before it is callable.
        print(f"Ошибка конфигурации: {_safe_error_text(exc)}", file=sys.stderr)
        return 1


__all__ = ["main", "validate_configuration"]


if __name__ == "__main__":
    raise SystemExit(main())
