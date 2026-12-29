"""The DM channel with the OwO bot: unknown until the cache, READY or CHANNEL_CREATE gives it. No network."""
import os

import pytest

from core.channels import ChannelWatch, load_dm_cache

OWO, USER, SPAM, DM = "100", "200", "300", "400"
OWO_DM = {"id": DM, "type": 1, "recipient_ids": [OWO]}


@pytest.fixture
def cache(workdir):
    return os.path.join(str(workdir), "dm_channels.json")


def _watch(cache):
    return ChannelWatch(SPAM, OWO, user_id=USER, cache_path=cache)


def _message(channel_id):
    return {"t": "MESSAGE_CREATE", "d": {"channel_id": channel_id}}


def test_without_a_known_dm_only_the_spam_channel_is_watched(cache):
    watch = _watch(cache)
    assert (watch.dm, watch.dm_source) == (None, "waiting")
    assert watch.is_watched(SPAM)
    assert not watch.is_watched(DM)
    assert not watch.is_watched(None)
    assert watch.gateway_filter(_message(SPAM)) is False
    assert watch.gateway_filter(_message(DM)) is True


def test_ready_without_an_owo_dm_keeps_waiting(cache):
    watch = _watch(cache)
    watch.gateway_filter({"t": "READY", "d": {"private_channels": [{"id": "9", "type": 1, "recipient_ids": ["8"]}]}})
    assert (watch.dm, watch.dm_source) == (None, "waiting")
    assert load_dm_cache(USER, cache) is None


@pytest.mark.parametrize("event, data", [
    ("READY", {"private_channels": [OWO_DM]}),
    ("CHANNEL_CREATE", OWO_DM),
])
def test_the_gateway_fills_in_the_dm_and_caches_it(cache, event, data):
    watch, changes = _watch(cache), []
    watch.on_dm_change = lambda old, new: changes.append((old, new))
    assert watch.gateway_filter({"t": event, "d": data}) is False
    assert (watch.dm, watch.dm_source) == (DM, event)
    assert changes == [(None, DM)]
    assert watch.gateway_filter(_message(DM)) is False
    again = _watch(cache)
    assert (again.dm, again.dm_source) == (DM, "cached")
