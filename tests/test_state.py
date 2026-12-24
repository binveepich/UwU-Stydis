"""data/state.json with wrongly typed values: the app must still start, and valid values must survive. No network."""
import json
import os
import types

import pytest

from data import state as state_module
from data.state import StateStore
from modules.daily import DailyModule


@pytest.fixture
def warnings(monkeypatch):
    seen = []
    monkeypatch.setattr(state_module.log, "warning", lambda msg, *args: seen.append(msg % args))
    return seen


@pytest.fixture
def load(workdir):
    path = os.path.join(str(workdir), "state.json")

    def _load(**values):
        with open(path, "w", encoding="utf-8") as f:
            json.dump(values, f)
        return StateStore(path)
    return _load


def _first_delay(store):
    tasks = []
    DailyModule().register(types.SimpleNamespace(
        state=store, config=types.SimpleNamespace(daily="YES"), scheduler=types.SimpleNamespace(add_task=tasks.append)))
    assert len(tasks) == 1


BAD_NUMBERS = ["soon", "", [], {}, True, -5, float("nan"), float("inf")]
BAD = [(key, bad) for key in ("daily_next_ts", "last_daily_ok_ts", "daily_tries") for bad in BAD_NUMBERS]
BAD += [("daily_next_ts", 10 ** 400), ("last_daily_ok_ts", 10 ** 400)]      # too large for a time


@pytest.mark.parametrize("key, bad", BAD, ids=lambda v: str(v)[:16])
def test_a_bad_number_becomes_the_default_with_a_warning(load, warnings, key, bad):
    store = load(**{key: bad, "build_number": 123})
    assert store.get(key) == 0
    assert store.saved_build_number() == 123                    # the rest of the file is kept
    assert not os.path.exists(store.path + ".corrupt")
    assert len(warnings) == 1 and key in warnings[0]
    _first_delay(store)


@pytest.mark.parametrize("value", [2_000_000_000, 2_000_000_000.5, "2000000000"])
def test_a_valid_time_is_kept_without_a_warning(load, warnings, value):
    store = load(daily_next_ts=value, daily_tries=2, daily_tries_day="2026-12-25")
    assert store.get("daily_next_ts") == float(value)
    assert (store.get("daily_tries"), store.get("daily_tries_day")) == (2, "2026-12-25")
    assert warnings == []


def test_null_and_missing_values_still_mean_the_default(load, warnings):
    store = load(daily_next_ts=None)
    assert store.get("daily_next_ts", 0) == 0
    assert store.get("daily_tries") == 0
    assert warnings == []
    _first_delay(store)


def test_a_bad_day_is_reset(load, warnings):
    assert load(daily_tries_day=20261225).get("daily_tries_day") == ""
    assert len(warnings) == 1


def test_only_bad_lifetime_counters_are_dropped(load, warnings):
    store = load(lifetime={"hunt": 7, "battle": "many", "pray": None})
    store.count("hunt")
    store.count("battle")
    assert store.data["lifetime"] == {"hunt": 8, "battle": 1}
    assert "lifetime.battle" in warnings[0] and "many" not in warnings[0]


def test_a_lifetime_that_is_not_an_object_is_reset(load, warnings):
    store = load(lifetime=[1, 2])
    store.count("hunt")
    assert store.data["lifetime"] == {"hunt": 1}


def test_the_repaired_value_is_saved(load, warnings):
    store = load(daily_next_ts="soon")
    assert store.save()
    del warnings[:]
    assert StateStore(store.path).get("daily_next_ts") == 0
    assert warnings == []
