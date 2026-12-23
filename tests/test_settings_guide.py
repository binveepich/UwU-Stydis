"""p17 (rule 4 of the prompt): every CONFIG_SCHEMA key must be mentioned in SETTINGS_GUIDE.md, in backticks.

KNOWN_UNDOCUMENTED is empty: the guide mentions every key. A key added without a guide entry fails this test. A key may
be listed there only as a temporary gap; the test then fails again as soon as the guide documents it, so the entry must go.
"""
from pathlib import Path

from data.config import CONFIG_SCHEMA

ROOT = Path(__file__).resolve().parents[1]

KNOWN_UNDOCUMENTED = frozenset()


def schema_keys():
    return [meta["key"] for section in CONFIG_SCHEMA for meta in section["keys"]]


def test_every_schema_key_is_mentioned_in_settings_guide():
    guide = (ROOT / "SETTINGS_GUIDE.md").read_text(encoding="utf-8")
    keys = schema_keys()
    assert len(keys) == len(set(keys))
    undocumented = {key for key in keys if "`%s`" % key not in guide}

    new_gaps = sorted(undocumented - KNOWN_UNDOCUMENTED)
    assert not new_gaps, "not in SETTINGS_GUIDE.md (add them there, or list them in KNOWN_UNDOCUMENTED): %s" % new_gaps

    documented_now = sorted(KNOWN_UNDOCUMENTED - undocumented)
    assert not documented_now, "now documented, remove from KNOWN_UNDOCUMENTED: %s" % documented_now

    unknown = sorted(KNOWN_UNDOCUMENTED - set(keys))
    assert not unknown, "no longer in CONFIG_SCHEMA, remove from KNOWN_UNDOCUMENTED: %s" % unknown
