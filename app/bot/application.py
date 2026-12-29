"""Telegram application assembly and process-level execution."""

from __future__ import annotations

import logging
from datetime import timedelta
from functools import partial
from pathlib import Path

from telegram import Update
from telegram.ext import (
    Application,
    ApplicationBuilder,
    CallbackQueryHandler,
    MessageHandler,
    TypeHandler,
)

from ..access.captcha import continue_registration
from ..captcha.server import CaptchaServer
from ..config import (
    BOT_TOKEN,
    CAPTCHA_BIND_HOST,
    CAPTCHA_ENABLED,
    CAPTCHA_PORT,
    CAPTCHA_URL,
    DATA_DIR,
    NAVIGATION_CLEANUP_ENABLED,
    NAVIGATION_RETENTION_HOURS,
    TURNSTILE_SECRET_KEY,
    TURNSTILE_SITE_KEY,
    logger,
)
from ..messaging.message_cleanup import MessageCleanupStats, MessageTracker, TrackingExtBot
from ..messaging.review_navigation import retire_review_card_for_navigation
from ..persistence.sqlite_schema import DATABASE_FILENAME
from ..remnawave.administration import Administration
from ..remnawave.runtime import configured_integration
from ..subscriptions.requests.flow_cleanup import abandon_product_flow
from .conversations import reset_navigation_state
from .error_notifications import ErrorReporter
from .error_reports import update_action
from .errors import blocked_user_guard, fallback_text, unhandled_callback
from .flow_routes import PRIVATE_TEXT
from .job_queue import ManagedJobQueue
from .jobs import register_jobs
from .persistence_sqlite import build_sqlite_persistence
from .routes import register_routes


class _ServiceApplication(Application):
    async def start(self) -> None:
        await super().start()
        logger.info("Bot started successfully", extra={"action": "telegram_ready", "result": "running"})

    async def stop(self) -> None:
        logger.info("Stopping bot", extra={"action": "shutdown"})
        await super().stop()


def _log_message_cleanup(stats: MessageCleanupStats, *, reason: str) -> None:
    if reason == "startup" or stats.deleted or stats.expired or stats.failed:
        logger.info(
            "Panel cleanup completed",
            extra={
                "section": "Navigation",
                "action": "message_cleanup",
                "source": reason,
                "chats": stats.tracked_chats,
                "candidates": stats.candidates,
                "deleted": stats.deleted,
                "expired": stats.expired,
                "failed": stats.failed,
            },
        )
    if stats.expired:
        logger.warning(
            "Navigation cleanup skipped %s panels older than Telegram's 48-hour deletion limit",
            stats.expired,
            extra={"section": "Navigation", "action": "message_cleanup_expired"},
        )


def build_application() -> Application:
    """Build the complete PTB application without starting network polling."""
    if not BOT_TOKEN:
        raise RuntimeError("Не задан BOT_TOKEN в app/env.secrets или переменных окружения")

    message_tracker = MessageTracker(
        enabled=NAVIGATION_CLEANUP_ENABLED,
        retention=timedelta(hours=NAVIGATION_RETENTION_HOURS),
    )
    bot = TrackingExtBot(BOT_TOKEN, message_tracker=message_tracker)
    integration = configured_integration()
    remnawave_admin = Administration(integration) if integration else None
    captcha = None
    if CAPTCHA_ENABLED:
        captcha = CaptchaServer(
            url=CAPTCHA_URL,
            site_key=TURNSTILE_SITE_KEY,
            secret_key=TURNSTILE_SECRET_KEY,
            bot_token=BOT_TOKEN,
            on_verified=partial(continue_registration, bot),
        )

    async def post_init(application: Application) -> None:
        message_tracker.bind(application.bot_data)
        if captcha is not None:
            await captcha.start(CAPTCHA_BIND_HOST, CAPTCHA_PORT)
            logger.info("Registration listener started", extra={"section": "CAPTCHA"})
        if integration is not None:
            await integration.start()
        if not NAVIGATION_CLEANUP_ENABLED:
            return
        try:
            stats = await message_tracker.cleanup(application.bot, startup=True)
        except Exception:
            logger.exception(
                "Navigation cleanup startup check failed",
                extra={"section": "Navigation", "action": "message_cleanup_failed"},
            )
        else:
            _log_message_cleanup(stats, reason="startup")

    async def stop_listeners(application: Application) -> None:
        nonlocal captcha
        try:
            if captcha is not None:
                await captcha.close()
                captcha = None
        finally:
            if integration is not None:
                await integration.close()

    async def message_cleanup_job(context) -> None:
        try:
            stats = await message_tracker.cleanup(context.bot)
        except Exception:
            logger.exception(
                "Scheduled navigation cleanup failed",
                extra={"section": "Navigation", "action": "message_cleanup_failed"},
            )
        else:
            _log_message_cleanup(stats, reason="scheduled")

    application: Application = (
        ApplicationBuilder()
        .application_class(_ServiceApplication)
        .bot(bot)
        .job_queue(ManagedJobQueue())
        .persistence(build_sqlite_persistence(Path(DATA_DIR) / DATABASE_FILENAME))
        .post_init(post_init)
        .post_stop(stop_listeners)
        .post_shutdown(stop_listeners)
        .build()
    )

    conversations = register_routes(application, remnawave_admin=remnawave_admin)
    reporter = ErrorReporter(bot.polling)
    register_jobs(
        application, message_cleanup_job=message_cleanup_job, error_summary_job=reporter.flush, integration=integration
    )

    navigation_callbacks = [handler for handler in application.handlers[0] if isinstance(handler, CallbackQueryHandler)]

    async def navigation_preprocessor(update: Update, context) -> None:
        if logger.isEnabledFor(logging.DEBUG):
            section, action, _ = update_action(update)
            logger.debug(
                "Handling update",
                extra={
                    "section": section,
                    "action": action,
                    "user_id": update.effective_user.id if update.effective_user else None,
                },
            )
        try:
            await retire_review_card_for_navigation(update)
        except Exception:
            # A failed bookkeeping write must not make Telegram navigation unusable.
            logger.exception(
                "Could not retire review-card reference before navigation",
                extra={"action": "review_card_retire_failed"},
            )
        await reset_navigation_state(
            update,
            context,
            conversations,
            navigation_callbacks,
            abandon_flow=abandon_product_flow,
        )

    # Blocked accounts are stopped before tracking, navigation and every command.
    application.add_handler(TypeHandler(Update, blocked_user_guard), group=-100)

    # Stale-flow cleanup runs before the regular group-zero handlers.
    application.add_handler(TypeHandler(Update, navigation_preprocessor), group=-1)

    # A catch-all callback acknowledges obsolete buttons; the text fallback stays
    # last in group zero so active conversations retain exclusive message handling.
    application.add_handler(CallbackQueryHandler(unhandled_callback))
    application.add_handler(MessageHandler(PRIVATE_TEXT, fallback_text))
    application.add_error_handler(reporter.on_error)
    return application


def run_application() -> None:
    """Poll after the launcher has locked the instance and opened storage."""
    application = build_application()
    application.run_polling(drop_pending_updates=False)
    logger.info("Bot stopped and resources released", extra={"action": "shutdown_complete"})
