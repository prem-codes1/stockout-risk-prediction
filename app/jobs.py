"""Runs the upload and retrain tasks in the background, one at a time, and keeps their progress."""
import threading
import time
import traceback
from datetime import datetime, timezone

_lock = threading.Lock()
_state: dict = {"status": "idle"}
_started_mono: float = 0.0
_on_finish = []  # functions to call after a job succeeds (for example, clearing caches)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _estimate_eta(percent: int, elapsed: float) -> int | None:
    if percent <= 2 or percent >= 100 or elapsed <= 0.5:
        return None
    raw = elapsed * (100 - percent) / percent
    return max(1, int(round(raw)))


def status() -> dict:
    with _lock:
        snap = dict(_state)
        if snap.get("status") == "running" and _started_mono > 0:
            elapsed = max(0.0, time.monotonic() - _started_mono)
            snap["elapsed_seconds"] = int(elapsed)
            snap["eta_seconds"] = _estimate_eta(int(snap.get("percent") or 0), elapsed)
        elif snap.get("status") == "done":
            snap["percent"] = 100
            snap["eta_seconds"] = 0
        return snap


def is_running() -> bool:
    with _lock:
        return _state.get("status") == "running"


def add_finish_hook(func) -> None:
    _on_finish.append(func)


def start(kind: str, label: str, task, *args) -> bool:
    """Start task(*args, progress) in a background thread. Returns False if a job is already running."""
    global _started_mono
    with _lock:
        if _state.get("status") == "running":
            return False
        _started_mono = time.monotonic()
        _state.clear()
        _state.update({
            "status": "running",
            "kind": kind,
            "file_name": label,
            "started_at": _now(),
            "finished_at": None,
            "stage": "read",
            "percent": 10,
            "elapsed_seconds": 0,
            "eta_seconds": None,
            "message": "Starting...",
            "result": None,
            "error": None,
        })

    def progress(message: str, stage: str | None = None, percent: int | None = None) -> None:
        with _lock:
            _state["message"] = message
            if stage is not None:
                _state["stage"] = stage
            if percent is not None:
                _state["percent"] = max(0, min(99, int(percent)))

    def run() -> None:
        try:
            result = task(*args, progress)
            elapsed = int(max(0.0, time.monotonic() - _started_mono)) if _started_mono > 0 else 0
            with _lock:
                _state.update({
                    "status": "done",
                    "stage": "done",
                    "percent": 100,
                    "elapsed_seconds": elapsed,
                    "eta_seconds": 0,
                    "message": "Done",
                    "result": result,
                    "finished_at": _now(),
                })
            for hook in _on_finish:
                hook()
        except MemoryError:
            _fail("The update ran out of memory. Run it on a computer or server with more memory.")
        except Exception as exc:  # shown to the user on the dashboard
            traceback.print_exc()
            _fail(str(exc) or type(exc).__name__)

    threading.Thread(target=run, daemon=True).start()
    return True


def _fail(message: str) -> None:
    with _lock:
        _state.update({"status": "failed", "error": message, "finished_at": _now()})
