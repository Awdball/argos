"""Application entrypoint for Argos supporting web, worker, or combined roles."""

import asyncio
import logging
import signal

import uvicorn

from argos.api import create_app
from argos.config import get_settings
from argos.db import init_db
from argos.providers.registry import load_all_providers
from argos.scheduler import SchedulerService
from argos.notifier import build_alert_dispatcher
from argos.telegram_bot import ArgosTelegramBot


async def _run_worker() -> None:
    """Run headless Argos worker (background induction, provider scheduler, Telegram bot)."""
    cfg = get_settings()
    load_all_providers()
    init_db(cfg.database_url)
    bot = ArgosTelegramBot(cfg)
    scheduler = SchedulerService(
        cfg, alert_cb=build_alert_dispatcher(cfg, bot=bot)
    )
    stop_event = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop_event.set)
        except NotImplementedError:
            pass

    if cfg.enable_telegram and bot.is_enabled:
        await bot.start()
    if cfg.enable_scheduler:
        scheduler.start()
    logging.getLogger(__name__).info("Argos worker running (scheduler=%s, telegram=%s)", cfg.enable_scheduler, bot.is_enabled)
    try:
        await stop_event.wait()
    finally:
        await scheduler.stop()
        await bot.stop()


def run() -> None:
    """Start Argos in web, worker, or combined (all) mode."""
    settings = get_settings()
    logging.basicConfig(
        level=getattr(logging, settings.log_level.upper(), logging.INFO),
        format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
    )
    role = (settings.argos_role or "all").strip().lower()
    if role == "worker":
        asyncio.run(_run_worker())
        return

    enable_bg = role != "web"
    app = create_app(settings=settings, enable_background=enable_bg)
    uvicorn.run(app, host="0.0.0.0", port=settings.port, log_level=settings.log_level.lower())


if __name__ == "__main__":
    run()
