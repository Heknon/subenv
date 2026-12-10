"""Where a realm's code changes process-wide state that main shares (see subenv.process_state)."""

from __future__ import annotations

import sys

from . import Finding, register_check
from .. import process_state
from ..elf import imported_symbols
from ..pyscan import scan

_TEST_DIRS = frozenset({"tests", "test", "testing"})


def _is_test(rel: str) -> bool:
    parts = rel.split("/")
    name = parts[-1]
    return bool(_TEST_DIRS.intersection(parts[:-1])) or name.startswith("test_") or name == "conftest.py"


def _shared_objects(dist):
    for rel in dist.files:
        name = rel.rsplit("/", 1)[-1]
        if not rel.startswith("..") and (name.endswith(".so") or ".so." in name):
            yield rel


class ProcessStateCheck:
    """Reads the realm's shared objects and Python source for changes to process-wide state.

    These can't be isolated in one process. Code being present says little (libgfortran has
    chdir() for Fortran's CHDIR), so these are notes: the smoke test reports what importing
    the realm actually changed, and SUBENV_GUARD logs or refuses such calls at run time.
    """

    name = "process-state"
    stage = "installed"

    def run(self, ctx) -> list[Finding]:
        found: dict[str, dict[str, set[str]]] = {}  # category -> {dist: {"file: what"}}

        def note(category, dist, where):
            found.setdefault(category, {}).setdefault(dist, set()).add(where)

        for name in sorted(ctx.plan.private):
            dist = ctx.plan.staged[name]
            site = dist.dist_info.parent
            if sys.platform.startswith("linux"):
                for rel in _shared_objects(dist):
                    for sym in imported_symbols(site / rel) or ():
                        category = process_state.C_FUNCTION_CATEGORY.get(sym)
                        if category:
                            note(category, name, f"{rel.rsplit('/', 1)[-1]}: {sym}()")
            for rel in dist.files:
                if not rel.endswith(".py") or rel.startswith("..") or _is_test(rel):
                    continue
                try:
                    text = (site / rel).read_text(encoding="utf-8", errors="replace")
                except OSError:
                    continue
                for use in scan(text):
                    note(use.category, name, f"{rel}:{use.line}: {use.what}")
        out = []
        for key in sorted(found, key=lambda k: list(process_state.BY_KEY).index(k)):
            category = process_state.BY_KEY[key]
            parts = []
            for dist, wheres in sorted(found[key].items()):
                w = sorted(wheres)
                parts.append(f"{dist} ({'; '.join(w[:2])}{f' and {len(w) - 2} more' if len(w) > 2 else ''})")
            out.append(Finding(self.name, "note", f"code that can change {category.what}: {', '.join(parts)}"))
        return out


register_check(ProcessStateCheck())
