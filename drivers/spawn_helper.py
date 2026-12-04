"""Run one call in a short-lived helper process started with ``spawn`` (ADR 0013, 3).

A driver whose native SDK must never be loaded in the parent runs every call that
loads it here instead (ADR 0013, addenda A1 and A3). The helper is a fresh
interpreter, so what it loads dies with it, and the workers the parent forks
later load an SDK of their own.

Standard library only, like :mod:`drivers.base`.
"""

import multiprocessing
from collections.abc import Callable
from concurrent.futures import ProcessPoolExecutor

_SPAWN = multiprocessing.get_context("spawn")


def call[T](function: Callable[..., T], *args: object) -> T:
    """Return ``function(*args)``, computed in a new helper process.

    ``function`` must be importable by its qualified name, and its arguments, its
    result and its exceptions must survive pickling: an exception it raises is
    raised here again. The helper sees this process's ``sys.path`` and
    environment, and has exited when this returns.
    """
    with ProcessPoolExecutor(max_workers=1, mp_context=_SPAWN) as helper:
        return helper.submit(function, *args).result()
