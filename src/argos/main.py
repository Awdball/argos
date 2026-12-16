"""Application entrypoint for Argos supporting web, worker, or combined roles."""

import asyncio
import logging
import signal

import uvicorn

from argos.api import create_app
from argos.config import get_settings
from argos.db import init_db
from argos.providers.registry import load_all_providers
from argos.scheduler import QueueWorkerService, SchedulerService
from argos.notifier import build_alert_dispatcher
from argos.telegram_bot import ArgosTelegramBot


async def _run_worker(role: str = "worker") -> None:
    """Run headless Argos worker (combined or split http/browser/ai queue roles)."""
    cfg = get_settings()
    load_all_providers()
    init_db(cfg.database_url)
    bot = ArgosTelegramBot(cfg)
    alert_cb = build_alert_dispatcher(cfg, bot=bot)

    scheduler: SchedulerService | None = None
    queue_worker: QueueWorkerService | None = None

    if role == "worker-http":
        cfg.enable_queue_dispatch = True
        scheduler = SchedulerService(cfg, alert_cb=alert_cb, run_research_loop=False)
        queue_worker = QueueWorkerService(cfg, queues=["http"], alert_cb=alert_cb, role_name=role)
    elif role == "worker-browser":
        queue_worker = QueueWorkerService(cfg, queues=["browser"], alert_cb=alert_cb, role_name=role)
    elif role == "worker-ai":
        queue_worker = QueueWorkerService(cfg, queues=["ai"], alert_cb=alert_cb, role_name=role)
    else:
        scheduler = SchedulerService(cfg, alert_cb=alert_cb)

    stop_event = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop_event.set)
        except NotImplementedError:
            pass

    if role in ("worker", "worker-http") and cfg.enable_telegram and bot.is_enabled:
        await bot.start()
    if scheduler is not None and cfg.enable_scheduler:
        scheduler.start()
    if queue_worker is not None:
        queue_worker.start()

    logging.getLogger(__name__).info(
        "Argos %s running (scheduler=%s, queue=%s, telegram=%s)",
        role,
        bool(scheduler and cfg.enable_scheduler),
        queue_worker.queues if queue_worker else [],
        role in ("worker", "worker-http") and bot.is_enabled,
    )
    try:
        await stop_event.wait()
    finally:
        if queue_worker is not None:
            await queue_worker.stop()
        if scheduler is not None:
            await scheduler.stop()
        await bot.stop()


def run() -> None:
    """Start Argos in web, worker, split-worker, or combined (all) mode."""
    settings = get_settings()
    logging.basicConfig(
        level=getattr(logging, settings.log_level.upper(), logging.INFO),
        format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
    )
    role = (settings.argos_role or "all").strip().lower()
    if role in ("worker", "worker-http", "worker-browser", "worker-ai"):
        asyncio.run(_run_worker(role))
        return

    enable_bg = role != "web"
    app = create_app(settings=settings, enable_background=enable_bg)
    uvicorn.run(app, host="0.0.0.0", port=settings.port, log_level=settings.log_level.lower())


if __name__ == "__main__":
    run()
