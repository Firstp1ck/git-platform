"""Load the supervisor's workflow-expression port for control-plane checks.

The control plane re-evaluates step conditions with the same module the supervisor executes, so
the two sides cannot drift apart. The module lives outside the backend package because the
supervisor is deployed without Django; it is loaded by path and cached for the process.
"""

import importlib.util
import threading
from pathlib import Path

PORT_PATH = Path(__file__).resolve().parents[3] / "workers" / "actions" / "expressions.py"
_lock = threading.Lock()
_module = None


def module():
    """Return the loaded port module.

    Raises ImportError when the file is missing, which in a deployed image means the
    Dockerfile no longer copies it next to the backend.
    """
    global _module
    if _module is not None:
        return _module
    with _lock:
        if _module is None:
            spec = importlib.util.spec_from_file_location("git_platform_action_expressions", PORT_PATH)
            if spec is None or spec.loader is None:
                raise ImportError(f"actions expression port not found at {PORT_PATH}")
            loaded = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(loaded)
            _module = loaded
    return _module
