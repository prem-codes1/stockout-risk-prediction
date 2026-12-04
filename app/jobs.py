"""Runs the upload and retrain tasks in the background, one at a time, and keeps their progress."""
import threading
import traceback
from datetime import datetime, timezone

_lock = threading.Lock()
_state: dict = {"status": "idle"}
_on_finish = []  # functions to call after a job succeeds (for example, clearing caches)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def status() -> dict:
    with _lock:
        return dict(_state)


def is_running() -> bool:
    with _lock:
        return _state.get("status") == "running"


def add_finish_hook(func) -> None:
    _on_finish.append(func)


def start(kind: str, label: str, task, *args) -> bool:
    """Start task(*args, progress) in a background thread. Returns False if a job is already running."""
    with _lock:
        if _state.get("status") == "running":
            return False
        _state.clear()
        _state.update({"status": "running", "kind": kind, "file_name": label, "started_at": _now(),
                       "finished_at": None, "message": "Starting...", "result": None, "error": None})

    def progress(message: str) -> None:
        with _lock:
            _state["message"] = message

    def run() -> None:
        try:
            result = task(*args, progress)
            with _lock:
                _state.update({"status": "done", "message": "Done", "result": result, "finished_at": _now()})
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
