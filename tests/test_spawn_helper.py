"""The helper process that loads what the parent must not (ADR 0013 S9)."""

import importlib
import math
import os
import sys
from types import ModuleType

import pytest

from drivers import spawn_helper


def test_runs_the_call_in_another_process():
    assert spawn_helper.call(os.getpid) != os.getpid()


def test_each_call_gets_a_new_helper_that_has_exited_on_return():
    # What a helper loads dies with it (ADR 0013, addendum A1): none is reused,
    # none outlives its call.
    first = spawn_helper.call(os.getpid)
    second = spawn_helper.call(os.getpid)

    assert first != second
    with pytest.raises(ProcessLookupError):
        os.kill(first, 0)


def test_the_helper_is_a_fresh_interpreter(monkeypatch):
    # Spawned, not forked: it inherits no module this process has loaded.
    monkeypatch.setitem(sys.modules, "s9_parent_only", ModuleType("s9_parent_only"))

    assert spawn_helper.call(eval, "'s9_parent_only' in __import__('sys').modules") is False


def test_returns_the_result_of_the_call():
    assert spawn_helper.call(math.hypot, 3, 4) == 5.0


def test_raises_the_error_of_the_call_with_its_details():
    # The registry classifies a missing module by its name.
    with pytest.raises(ModuleNotFoundError) as caught:
        spawn_helper.call(importlib.import_module, "s9_not_a_module")

    assert caught.value.name == "s9_not_a_module"


def test_shares_the_module_search_path(monkeypatch, tmp_path):
    (tmp_path / "s9_on_the_parent_path.py").write_text("VALUE = 42\n")
    monkeypatch.syspath_prepend(str(tmp_path))

    assert spawn_helper.call(eval, "__import__('s9_on_the_parent_path').VALUE") == 42
