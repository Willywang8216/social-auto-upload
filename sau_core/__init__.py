"""The new core of social-auto-upload.

This package is the destination of the 2026-12 revamp: small, dependency-free
modules with one job each, imported by the existing application while the legacy
monoliths are strangled module by module. See
``docs/architecture/revamp-20261201.md``.

Rules for anything added here:

* no provider calls, no database, no Flask, no implicit ambient state;
* one exported way to do a thing -- if two callers need different behaviour,
  the difference gets a name, not a flag;
* every module ships with tests that pin the legacy behaviour it replaces.
"""
from __future__ import annotations

__all__ = ["timeframe"]
