import signal
import subprocess
import sys
import time
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


def test_child_failure_stops_other_processes(tmp_path):
    marker = tmp_path / "terminated"
    worker = (
        "import signal,time,pathlib; "
        f"signal.signal(signal.SIGTERM, lambda *_: (pathlib.Path({str(marker)!r}).touch(), exit(0))); "
        "time.sleep(30)"
    )
    failing = "import time; time.sleep(0.5); raise SystemExit(2)"
    script = (
        "import os,sys,container_supervisor as s; "
        f"sys.exit(s.run([('worker',[sys.executable,'-c',{worker!r}],None,os.environ.copy()),"
        f"('failing',[sys.executable,'-c',{failing!r}],None,os.environ.copy())]))"
    )
    result = subprocess.run(
        [sys.executable, "-c", script], cwd=ROOT, capture_output=True, text=True, timeout=10
    )
    assert result.returncode == 1, result.stderr
    assert "failing exited with status 2" in result.stdout
    assert marker.exists()


def test_shutdown_signals_daemon_and_other_services(tmp_path):
    ready = tmp_path / "ready"
    stopped = tmp_path / "stopped"
    worker_ready = tmp_path / "worker-ready"
    worker_stopped = tmp_path / "worker-stopped"
    daemon = (
        "import signal,time,pathlib; "
        f"signal.signal(signal.SIGINT, lambda *_: (pathlib.Path({str(stopped)!r}).touch(), exit(0))); "
        f"pathlib.Path({str(ready)!r}).touch(); time.sleep(30)"
    )
    worker = (
        "import signal,time,pathlib; "
        f"signal.signal(signal.SIGTERM, lambda *_: (pathlib.Path({str(worker_stopped)!r}).touch(), exit(0))); "
        f"pathlib.Path({str(worker_ready)!r}).touch(); time.sleep(30)"
    )
    script = (
        "import os,sys,container_supervisor as s; "
        f"sys.exit(s.run([('strategy_daemon',[sys.executable,'-c',{daemon!r}],None,os.environ.copy()),"
        f"('worker',[sys.executable,'-c',{worker!r}],None,os.environ.copy())]))"
    )
    process = subprocess.Popen(
        [sys.executable, "-c", script], cwd=ROOT, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True
    )
    try:
        deadline = time.monotonic() + 5
        while not (ready.exists() and worker_ready.exists()) and time.monotonic() < deadline:
            time.sleep(0.05)
        assert ready.exists()
        assert worker_ready.exists()
        process.send_signal(signal.SIGTERM)
        stdout, stderr = process.communicate(timeout=10)
        assert process.returncode == 0, (stdout, stderr)
        assert stopped.exists()
        assert worker_stopped.exists()
    finally:
        if process.poll() is None:
            process.kill()
            process.wait()
