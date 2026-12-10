"""Run the dashboard and trading services together in one container."""

import os
import signal
import subprocess
import sys
import time
from pathlib import Path


ROOT = Path(__file__).resolve().parent
SHUTDOWN_TIMEOUT = 45


def run(services):
    processes = []
    stopping = False

    def request_shutdown(signum, frame):
        nonlocal stopping
        stopping = True

    signal.signal(signal.SIGTERM, request_shutdown)
    signal.signal(signal.SIGINT, request_shutdown)
    exit_code = 0
    try:
        for name, command, cwd, environment in services:
            if stopping:
                break
            process = subprocess.Popen(
                command, cwd=cwd, env=environment, start_new_session=True
            )
            processes.append((name, process))
            print(f"[supervisor] Started {name} (PID {process.pid})", flush=True)

        while not stopping:
            for name, process in processes:
                code = process.poll()
                if code is not None:
                    print(f"[supervisor] {name} exited with status {code}", flush=True)
                    exit_code = 1
                    stopping = True
                    break
            time.sleep(0.2)
    finally:
        for name, process in processes:
            try:
                # The daemon handles SIGINT by stopping its managed strategies.
                if name == "strategy_daemon":
                    process.send_signal(signal.SIGINT)
                else:
                    os.killpg(process.pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
        deadline = time.monotonic() + SHUTDOWN_TIMEOUT
        while any(process.poll() is None for _, process in processes) and time.monotonic() < deadline:
            time.sleep(0.2)
        for _, process in processes:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            process.wait()
    return exit_code


def main():
    environment = os.environ.copy()
    frontend = ROOT / "frontend-react"
    services = [
        ("strategy_worker", [sys.executable, "api_server.py"], ROOT, environment),
        ("strategy_daemon", [sys.executable, "strategy_daemon.py"], ROOT, environment),
        ("dashboard_exporter", [sys.executable, "export_dashboard_data.py"], ROOT, environment),
        ("express", ["node", "server.js"], frontend, environment),
        ("vite", ["node", "node_modules/vite/bin/vite.js"], frontend, environment),
    ]
    return run(services)


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
