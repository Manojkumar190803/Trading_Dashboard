import os
import signal
import sys
import threading
import time

import pytest

import container_supervisor as supervisor


@pytest.fixture(autouse=True)
def restore_signal_handlers():
    handlers = {sig: signal.getsignal(sig) for sig in (signal.SIGTERM, signal.SIGINT)}
    yield
    for sig, handler in handlers.items():
        signal.signal(sig, handler)


def service(name, code):
    return (name, [sys.executable, "-c", code], None, os.environ.copy())


def test_a_service_that_exits_stops_the_rest_and_fails_the_container(capsys):
    exit_code = supervisor.run([
        service("long-running", "import time; time.sleep(30)"),
        service("failing", "import time; time.sleep(0.3); raise SystemExit(3)"),
    ])

    assert exit_code == 1
    assert "failing exited with status 3" in capsys.readouterr().out


def test_sigterm_shuts_everything_down_cleanly(capsys):
    timer = threading.Timer(0.6, os.kill, (os.getpid(), signal.SIGTERM))
    timer.start()
    try:
        exit_code = supervisor.run([
            service("strategy_daemon", "import time; time.sleep(30)"),
            service("express", "import time; time.sleep(30)"),
        ])
    finally:
        timer.cancel()

    assert exit_code == 0
    assert "Started strategy_daemon" in capsys.readouterr().out


def test_services_that_ignore_termination_are_killed(monkeypatch):
    monkeypatch.setattr(supervisor, "SHUTDOWN_TIMEOUT", 0.5)
    stubborn = "import signal,time; signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(30)"
    timer = threading.Timer(0.8, os.kill, (os.getpid(), signal.SIGTERM))
    timer.start()
    started = time.monotonic()
    try:
        assert supervisor.run([service("stubborn", stubborn)]) == 0
    finally:
        timer.cancel()

    assert time.monotonic() - started < 10


def test_main_starts_every_platform_process(monkeypatch):
    captured = []
    monkeypatch.setattr(supervisor, "run", lambda services: captured.extend(services) or 0)

    assert supervisor.main() == 0

    assert [name for name, *_ in captured] == [
        "strategy_worker", "strategy_daemon", "dashboard_exporter", "express", "vite",
    ]
    commands = {name: command for name, command, *_ in captured}
    assert commands["dashboard_exporter"][-1] == "export_dashboard_data.py"
    assert commands["vite"][:2] == ["node", "node_modules/vite/bin/vite.js"]
    assert all(cwd == supervisor.ROOT / "frontend-react" for name, _, cwd, _ in captured if name in {"express", "vite"})
