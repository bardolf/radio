"""Spuštění: python -m radio_archive (konfigurace přes proměnné prostředí, viz README)."""

from __future__ import annotations

import logging
import os
import signal
import threading
import time

from . import __version__, db
from .config import Config
from .processor import Processor
from .recorder import Recorder
from .sources import make_poller
from .web import App, make_server, serve_in_thread

log = logging.getLogger("radio_archive")


def main() -> None:
    # knihovna je na Samba sdílení, kam zapisuje skupina smbgrp → soubory 664, složky 775 (+ setgid z rodiče)
    os.umask(0o002)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    cfg = Config.from_env()
    for d in (cfg.data_dir, cfg.spool_dir, cfg.outbox_dir):
        d.mkdir(parents=True, exist_ok=True)
    db.init(cfg.db_path)
    db.recover()
    log.info("radio-archiv %s: stanice %s, data %s, knihovna %s", __version__,
             ", ".join(s.slug for s in cfg.stations), cfg.data_dir, cfg.library_dir)
    if not cfg.library_dir.is_dir():
        log.warning("knihovna %s neexistuje – hotové pořady počkají na SSD", cfg.library_dir)

    stop = threading.Event()
    recorders = {s.slug: Recorder(s, cfg, stop) for s in cfg.stations}
    pollers = {s.slug: make_poller(s, stop) for s in cfg.stations}
    processor = Processor(cfg, stop)
    for t in (*pollers.values(), *recorders.values(), processor):
        t.start()
    srv = make_server(App(cfg, recorders, pollers, processor), cfg.host, cfg.port)
    serve_in_thread(srv)
    log.info("web na http://%s:%d", cfg.host, cfg.port)

    def on_signal(signum, _frame):
        log.info("signál %d, končím", signum)
        stop.set()

    signal.signal(signal.SIGTERM, on_signal)
    signal.signal(signal.SIGINT, on_signal)
    while not stop.wait(1):
        pass
    srv.shutdown()
    deadline = time.time() + 60  # musí se vejít do StopTimeout v Quadletu
    for t in (*recorders.values(), processor):  # nahrávače dopíší blok a uzavřou session
        t.join(timeout=max(0.1, deadline - time.time()))


if __name__ == "__main__":
    main()
