"""Write guard: game operations only run inside the confirmed-order executor.

This stops the CLI, the deterministic agent and any accidental call from spending.
It is NOT a sandbox: a process that can run arbitrary code could open the gate
itself, so the LLM must also be deployed without shell or code execution.
"""

import contextlib
import threading

_local = threading.local()


def is_open() -> bool:
    return getattr(_local, "open", False)


@contextlib.contextmanager
def confirmed():
    previous = is_open()
    _local.open = True
    try:
        yield
    finally:
        _local.open = previous
