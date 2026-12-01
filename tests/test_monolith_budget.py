"""``sau_backend.py`` may shrink; it may not grow.

The split (S6) is a multi-PR job: 158 routes live in one 9,902-line module with
no blueprints, and several groups lean on module-level path state that has to be
extracted first. Doing it in one heroic move is how a working app becomes a
broken one.

What can be enforced *now*, cheaply, is the direction of travel: a new endpoint
must be a blueprint, and the file must not get longer. Without a ratchet the
monolith regrows quietly -- that is exactly how it reached 9,902 lines.

When a slice moves routes out, lower these numbers in the same commit. Raising
them needs a deliberate decision, which is what a failing build is for.
"""
from __future__ import annotations

import ast
from pathlib import Path

SOURCE = Path(__file__).resolve().parent.parent / "sau_backend.py"

#: Measured 2026-12-01, lowered when the legal routes moved to a blueprint.
#: Only ever lower.
ROUTE_BUDGET = 143
LINE_BUDGET = 9782


def _route_names(tree: ast.Module) -> list[str]:
    names: list[str] = []
    for node in tree.body:
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        for dec in node.decorator_list:
            if isinstance(dec, ast.Call) and isinstance(dec.func, ast.Attribute):
                if dec.func.attr in {"route", "get", "post", "put", "delete", "patch"}:
                    names.append(node.name)
                    break
    return names


def test_no_new_routes_in_the_monolith():
    tree = ast.parse(SOURCE.read_text(encoding="utf-8"))
    names = _route_names(tree)
    assert len(names) <= ROUTE_BUDGET, (
        f"sau_backend.py now defines {len(names)} routes, budget is {ROUTE_BUDGET}.\n"
        "New endpoints belong in a blueprint under sau_app/blueprints/. If you "
        "moved routes out, lower ROUTE_BUDGET in this test."
    )


def test_the_monolith_does_not_grow():
    lines = len(SOURCE.read_text(encoding="utf-8").splitlines())
    assert lines <= LINE_BUDGET, (
        f"sau_backend.py is {lines} lines, budget is {LINE_BUDGET}.\n"
        "Extract a module instead of adding to it. If you extracted, lower "
        "LINE_BUDGET in this test so the gain is locked in."
    )
