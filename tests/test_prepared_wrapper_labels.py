"""The nine prepared wrappers must keep naming their platform in the refusal.

Collapsing them into two helpers (``fbcbedb``) moved the only thing that
distinguished them -- the platform name in the error -- into a string argument.
Nine call sites, nine literals, and until now no test: a copy-paste that left
Telegram's label on the Facebook wrapper would have shipped silently, and the
operator would have been told to check the wrong account.

A read-only review flagged this gap. It is cheap to close and it guards the one
detail that a future "simplification" is most likely to flatten.
"""
from __future__ import annotations

import asyncio

import pytest

from myUtils import worker

#: (wrapper, the platform name its refusal must contain)
CASES = (
    ("_publish_prepared_telegram", "Telegram"),
    ("_publish_prepared_youtube", "YouTube"),
    ("_publish_prepared_facebook", "Facebook"),
    ("_publish_prepared_instagram", "Instagram"),
    ("_publish_prepared_threads", "Threads"),
    ("_publish_prepared_discord", "Discord"),
    ("_publish_prepared_teaching_blog", "Teaching Blog"),
    ("_publish_prepared_nw_sw_blog", "NW/SW Blog"),
    ("_publish_prepared_bluesky", "Bluesky"),
)


@pytest.mark.parametrize("name,label", CASES)
def test_a_missing_account_names_the_platform(name, label):
    wrapper = getattr(worker, name)
    with pytest.raises(ValueError) as caught:
        asyncio.run(wrapper(None, {}, None, account=None, account_file=None))
    assert str(caught.value) == f"Prepared {label} publish requires a structured account"


def test_every_declared_label_is_distinct():
    labels = [label for _name, label in CASES]
    assert len(set(labels)) == len(labels), "two wrappers share a platform label"
