from __future__ import annotations

from .runtime.lock import ALREADY_RUNNING_EXIT_CODE, InstanceAlreadyRunning, SingleInstanceLock
from .runtime.logging import logger
from .runtime.service_logging import configure_service_logging


def main() -> None:
    if not configure_service_logging():
        raise SystemExit(1)
    from .config import CAPTCHA_ENABLED, DATA_DIR, INSTANCE_LOCK_PATH

    logger.info("Starting MaintBot", extra={"action": "startup"})
    lock = SingleInstanceLock(INSTANCE_LOCK_PATH)
    try:
        lock.acquire()
    except InstanceAlreadyRunning as exc:
        logger.warning("Another instance is already running", extra={"action": "lock_busy"})
        raise SystemExit(ALREADY_RUNNING_EXIT_CODE) from exc
    except Exception:
        logger.critical("Cannot acquire instance lock", exc_info=True)
        raise SystemExit(1) from None

    logger.info("Instance lock acquired")
    stage = "Storage"
    try:
        from .storage import initialize_storage

        initialize_storage(DATA_DIR, captcha_enabled=CAPTCHA_ENABLED)
        logger.info("Storage recovery completed", extra={"section": stage, "action": "storage_ready"})

        # Import handlers only after acquiring the lock and verifying SQLite.
        stage = "Telegram"
        from .bot.application import run_application

        run_application()
    except Exception:
        logger.critical("Service execution failed", extra={"section": stage, "result": "failed"}, exc_info=True)
        raise SystemExit(1) from None
    finally:
        lock.release()
        logger.info("Instance lock released")


if __name__ == "__main__":
    main()
