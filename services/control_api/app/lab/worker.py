"""The Lab worker: ``python -m app.lab.worker`` (ADR 0030).

One process that runs queued benchmark and evaluation runs, one at a time, outside
the gateway and outside the API. It is the only holder of the Lab data private keys
(it opens evaluation items) and it reaches models only through the gateway.

On every loop it touches a heartbeat file; the container's health check reads its
age. ``--check`` prints whether that file is fresh and exits 0 or 1.

The same process watches running policy canaries (``app.canaries``), on a thread of
its own so that a long benchmark cannot leave a canary unwatched. If the thread or
the process stops, the gateway stops serving candidates by itself (ADR 0047).
"""

import argparse
import logging
import signal
import sys
import threading
import time
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import FrameType

from sqlalchemy import Engine
from tenax_security.lab_data import LabDataOpener, lab_opener_from_config

from app.canaries import check_running
from app.db import create_db_engine
from app.lab.gateway import HttpLabGateway, LabGateway, UnconfiguredLabGateway
from app.lab.runs import WorkerContext, claim, execute, sweep_lost
from app.schema_state import readiness_checks
from app.settings import Settings

logger = logging.getLogger("tenax.control_api.lab.worker")

# The health check's limit: several poll intervals, so one slow loop is not "unhealthy".
HEARTBEAT_MAX_AGE_SECONDS = 60.0


def _now() -> datetime:
    return datetime.now(UTC)


def touch(path: Path) -> None:
    try:
        path.write_text(str(time.time()), encoding="utf-8")
    except OSError:
        logger.warning("the heartbeat file could not be written")


def heartbeat_is_fresh(path: Path, max_age: float = HEARTBEAT_MAX_AGE_SECONDS) -> bool:
    try:
        return time.time() - path.stat().st_mtime <= max_age
    except OSError:
        return False


def run_once(engine: Engine, context: WorkerContext, stale_after: timedelta) -> bool:
    """Sweep lost runs, then run one queued run if there is one. True when one ran."""
    lost = sweep_lost(engine, context.clock(), stale_after)
    if lost:
        logger.warning("declared %d lab run(s) lost (no heartbeat)", lost)
    claimed = claim(engine, context.clock())
    if claimed is None:
        return False
    kind, run_id = claimed
    logger.info("lab %s run %s started", kind, run_id)
    execute(kind, run_id, context)
    return True


def watch_canaries(engine: Engine, stopping: threading.Event, every_seconds: float) -> None:
    """Check the running canaries' guardrails until told to stop."""
    while not stopping.wait(every_seconds):
        try:
            if readiness_checks(engine).get("migrations") == "ok":
                check_running(engine, _now())
        except Exception:
            logger.exception("the canary watch failed; retrying")


def build_context(
    settings: Settings, engine: Engine, heartbeat: Callable[[], None]
) -> WorkerContext:
    gateway: LabGateway = UnconfiguredLabGateway()
    if settings.gateway_internal_url and settings.internal_api_token:
        gateway = HttpLabGateway(settings.gateway_internal_url, settings.internal_api_token)
    opener: LabDataOpener | None = None
    if settings.lab_data_private_keys or settings.dev_encryption_key:
        opener = lab_opener_from_config(
            private_keys_json=settings.lab_data_private_keys,
            dev_secret=settings.dev_encryption_key,
            allow_dev_key=settings.app_env == "development",
        )
    return WorkerContext(
        engine=engine, gateway=gateway, opener=opener, clock=_now, heartbeat=heartbeat
    )


def serve(settings: Settings) -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    heartbeat_file = Path(settings.lab_heartbeat_file)
    engine = create_db_engine(
        settings.database_url, connect_timeout_seconds=settings.database_connect_timeout_seconds
    )
    stopping = False

    def stop(signum: int, _frame: FrameType | None) -> None:
        nonlocal stopping
        logger.info("stopping on signal %d after the current run", signum)
        stopping = True

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    context = build_context(settings, engine, lambda: touch(heartbeat_file))
    if context.opener is None:
        logger.warning("no lab data keys: evaluation runs will fail with LAB_DATA_KEYS_MISSING")
    stale_after = timedelta(seconds=settings.lab_stale_after_seconds)
    watch_stopping = threading.Event()
    watch = threading.Thread(
        target=watch_canaries,
        args=(engine, watch_stopping, settings.canary_check_seconds),
        name="canary-watch",
        daemon=True,
    )
    watch.start()
    logger.info("lab worker ready")
    try:
        while not stopping:
            touch(heartbeat_file)
            try:
                if readiness_checks(engine).get("migrations") != "ok":
                    time.sleep(settings.lab_poll_seconds)
                    continue
                ran = run_once(engine, context, stale_after)
            except Exception:
                logger.exception("the lab worker's loop failed; retrying")
                ran = False
            if not ran:
                time.sleep(settings.lab_poll_seconds)
    finally:
        watch_stopping.set()
        watch.join(timeout=5.0)
        close = getattr(context.gateway, "close", None)
        if close is not None:
            close()
        engine.dispose()
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Tenax Lab worker")
    parser.add_argument(
        "--check", action="store_true", help="exit 0 when the heartbeat file is fresh"
    )
    args = parser.parse_args(argv)
    settings = Settings()
    if args.check:
        return 0 if heartbeat_is_fresh(Path(settings.lab_heartbeat_file)) else 1
    return serve(settings)


if __name__ == "__main__":
    sys.exit(main())
