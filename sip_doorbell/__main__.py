"""Entry point: ``python -m sip_doorbell``."""

from __future__ import annotations

import asyncio
import logging
import signal
import sys

from . import __version__
from .app import DoorbellApp
from .config import Config, ConfigError


async def _main(cfg: Config) -> None:
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop.set)
        except NotImplementedError:  # pragma: no cover - Windows
            pass
    await DoorbellApp(cfg).run(stop)


def main() -> int:
    try:
        cfg = Config.from_env()
    except ConfigError as exc:
        print(f"Configuration error: {exc}", file=sys.stderr)
        return 2
    logging.basicConfig(
        level=getattr(logging, cfg.log_level, logging.INFO),
        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
    )
    logging.getLogger(__name__).info("sip-doorbell-mqtt %s starting", __version__)
    asyncio.run(_main(cfg))
    return 0


if __name__ == "__main__":
    sys.exit(main())
