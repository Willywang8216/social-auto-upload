"""Social inbox, replies and DMs.

Import order matters here: the capability matrix and the store are stdlib-only
so a test, the API and the PI-Desktop plugin can all read them without a Flask
application or a network.

``sent`` is written by :mod:`myUtils.social.approval` and nowhere else.  The
adapters under :mod:`myUtils.social.adapters` know how to talk to one platform
each; :mod:`myUtils.social.capabilities` decides whether they may be called.
"""
from __future__ import annotations

__all__ = ["__version__"]

__version__ = "1.0.0"
