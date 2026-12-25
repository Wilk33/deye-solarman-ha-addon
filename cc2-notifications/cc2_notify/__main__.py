from __future__ import annotations

import asyncio
import json
import logging
import os
import signal
from contextlib import closing
from pathlib import Path

from .model import Config
from .monitor import Monitor
from .runtime import run


async def serve(config: Config,monitor: Monitor,token: str) -> None:
	task=asyncio.create_task(run(config,monitor,token))
	loop=asyncio.get_running_loop()
	loop.add_signal_handler(signal.SIGTERM,task.cancel)
	try:
		await task
	except asyncio.CancelledError:
		pass


def main() -> None:
	logging.basicConfig(level=logging.INFO,format="%(asctime)s %(levelname)s %(message)s")
	data=Path("/data")
	try:
		config=Config.from_options(json.loads((data/"options.json").read_text(encoding="utf-8")))
		token=os.environ["SUPERVISOR_TOKEN"]
	except (OSError,ValueError,KeyError) as error:
		logging.error("Błąd konfiguracji CC2 Notifications: %s",error)
		raise SystemExit(1) from error
	with closing(Monitor(data/"cc2.sqlite3",config)) as monitor:
		asyncio.run(serve(config,monitor,token))


if __name__ == "__main__":
	main()
