"""Run the upload controller alongside the qBittorrent process started by Eddie."""

import argparse
import logging
import os
from pathlib import Path
import select
import signal
import subprocess
import sys
import time

from .config import load_config
from .errors import ControllerError, HttpStatus, TransportError
from .http import HttpClient
from .locking import AlreadyRunning, instance_lock
from .qbittorrent import QBittorrent

log = logging.getLogger("fritz_qbt.eddie")


def _find_qbittorrent():
    result = subprocess.run(
        ["/usr/bin/pgrep", "-u", str(os.getuid()), "-x", "qbittorrent"],
        capture_output=True, text=True, check=False,
    )
    if result.returncode not in (0, 1):
        raise ControllerError("Could not check for a running qBittorrent process")
    pids = result.stdout.split()
    if len(pids) > 1:
        raise ControllerError("Multiple qBittorrent processes are running")
    return int(pids[0]) if pids else None


def _wait_for_web_api(qbt, qbt_fd):
    deadline = time.monotonic() + 60
    while not select.select([qbt_fd], [], [], 0)[0]:
        try:
            qbt.get_upload_limit()
        except TransportError as exc:
            # A rejected login should not be retried against the Web UI's ban limit.
            if isinstance(exc, HttpStatus) and exc.status != 503:
                raise
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise ControllerError("qBittorrent Web API did not become ready within 60 seconds") from None
            if select.select([qbt_fd], [], [], min(1, remaining))[0]:
                return False
        else:
            return not select.select([qbt_fd], [], [], 0)[0]
    return False


def _run_controller(qbt_fd, config, apply):
    command = [sys.executable, "-m", "fritz_qbt", "--config", str(config),
               "--apply" if apply else "--dry-run"]
    controller = subprocess.Popen(command)
    try:
        controller_fd = os.pidfd_open(controller.pid)
        try:
            ready, _, _ = select.select([qbt_fd, controller_fd], [], [])
        finally:
            os.close(controller_fd)
        if qbt_fd in ready:
            log.info("qBittorrent exited | stopping upload controller")
            return 0
        return controller.wait()
    finally:
        if controller.poll() is None:
            controller.terminate()
            try:
                controller.wait(timeout=2)
            except subprocess.TimeoutExpired:
                controller.kill()
                controller.wait()


def _stop(*_):
    raise SystemExit(0)


def main(argv=None):
    parser = argparse.ArgumentParser(description="Start qBittorrent and supervise its upload controller")
    parser.add_argument("--config", type=Path, default=Path("config.toml"))
    parser.add_argument("--apply", action="store_true", help="Apply upload-cap changes to qBittorrent")
    parser.add_argument("--attach-only", action="store_true", help="Supervise an existing qBittorrent process")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s",
                        datefmt="%Y-%m-%d %H:%M:%S")
    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, _stop)
    try:
        with instance_lock("fritz-qbt-eddie"):
            # Honor a controller started independently of this launcher, too.
            with instance_lock():
                pid = _find_qbittorrent()
            if pid is None:
                if args.attach_only:
                    return 0
                qbt_process = subprocess.Popen(["/usr/bin/qbittorrent"], start_new_session=True)
                pid = qbt_process.pid
            qbt_fd = os.pidfd_open(pid)
            try:
                log.info("Waiting for qBittorrent Web API (PID %d)", pid)
                settings = load_config(args.config)
                endpoint = settings.qbittorrent
                http = HttpClient(endpoint.url, min(1, settings.timeout_seconds), endpoint.ca_file)
                qbt = QBittorrent(http, endpoint.username, endpoint.password)
                if not _wait_for_web_api(qbt, qbt_fd):
                    log.info("qBittorrent exited before its Web API was ready")
                    return 0
                log.info("qBittorrent Web API is ready | starting upload controller")
                return _run_controller(qbt_fd, args.config, args.apply)
            finally:
                os.close(qbt_fd)
    except AlreadyRunning:
        return 0
    except (ControllerError, OSError) as exc:
        log.error("Eddie launcher failed | %s", exc)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
