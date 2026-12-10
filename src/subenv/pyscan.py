"""Find where Python source changes process-wide state, by reading it (no import).

Names are resolved through the file's imports (``import os as o``, ``from os import
environ``), so ``o.chdir(...)`` and ``environ["X"] = ...`` are found. Code that reaches these
indirectly (``getattr(os, name)(...)``) is not: the smoke test's before-and-after snapshot
and the run-time guard cover what it actually does.
"""

from __future__ import annotations

import ast
import re
import sys
from dataclasses import dataclass

from .process_state import CATEGORIES, STDLIB_PATCH

_CALLS = {name: c.key for c in CATEGORIES for name in c.py_calls}
_ASSIGNS = {name: c.key for c in CATEGORIES for name in c.py_assigns}
_MUTATORS = {name: c.key for c in CATEGORIES for name in c.py_mutators}
_STDLIB = frozenset(getattr(sys, "stdlib_module_names", ()))
# Words one of the patterns needs; files with none of them are not parsed.
_KEYWORDS = tuple(sorted({n.split(".")[0] for n in (*_CALLS, *_ASSIGNS, *_MUTATORS)}
                         | {n.rsplit(".", 1)[-1].rstrip("[]") for n in (*_CALLS, *_ASSIGNS, *_MUTATORS)}))

# A module-level attribute assignment ("inspect.isgenerator = ..."): a possible stdlib patch.
_ATTRIBUTE_ASSIGN = re.compile(r"^[ \t]*[A-Za-z_]\w*\.[A-Za-z_][\w.]*[ \t]*=[^=]", re.MULTILINE)


@dataclass(frozen=True)
class Use:
    category: str
    what: str
    line: int


class _Visitor(ast.NodeVisitor):
    def __init__(self):
        self.aliases: dict[str, str] = {}  # local name -> dotted name it refers to
        self.modules: set[str] = set()     # local names bound to stdlib modules by "import x"
        self.uses: list[Use] = []

    def visit_Import(self, node):
        for a in node.names:
            local = a.asname or a.name.split(".")[0]
            self.aliases[local] = a.name if a.asname else local
            if a.name.split(".")[0] in _STDLIB:
                self.modules.add(local)

    def visit_ImportFrom(self, node):
        if node.module and not node.level:
            for a in node.names:
                self.aliases[a.asname or a.name] = f"{node.module}.{a.name}"

    def dotted(self, node):
        parts = []
        while isinstance(node, ast.Attribute):
            parts.append(node.attr)
            node = node.value
        if not isinstance(node, ast.Name):
            return None
        head = self.aliases.get(node.id)
        if head is None:
            return None
        return ".".join([head, *reversed(parts)])

    def add(self, category, what, node):
        self.uses.append(Use(category, what, node.lineno))

    def visit_Call(self, node):
        name = self.dotted(node.func)
        if name in _CALLS:
            if not (name == "locale.setlocale" and _queries_locale(node)):
                self.add(_CALLS[name], name, node)
        elif name in _MUTATORS:
            self.add(_MUTATORS[name], name, node)
        self.generic_visit(node)

    def _target(self, target):
        if isinstance(target, ast.Subscript):
            name = self.dotted(target.value)
            if name and f"{name}[]" in _ASSIGNS:
                self.add(_ASSIGNS[f"{name}[]"], f"{name}[...]", target)
            return
        if isinstance(target, (ast.Tuple, ast.List)):
            for t in target.elts:
                self._target(t)
            return
        name = self.dotted(target)
        if name in _ASSIGNS:
            self.add(_ASSIGNS[name], name, target)
        elif (isinstance(target, ast.Attribute) and isinstance(target.value, ast.Name)
              and target.value.id in self.modules and self.aliases.get(target.value.id) != "sys"):
            self.add(STDLIB_PATCH.key, name or f"{target.value.id}.{target.attr}", target)

    def visit_Assign(self, node):
        for t in node.targets:
            self._target(t)
        self.generic_visit(node)

    def visit_AugAssign(self, node):
        self._target(node.target)
        self.generic_visit(node)

    def visit_Delete(self, node):
        for t in node.targets:
            self._target(t)
        self.generic_visit(node)


def _queries_locale(call):
    """setlocale(category) and setlocale(category, None) only read the locale."""
    args = call.args[1:] + [k.value for k in call.keywords if k.arg == "locale"]
    return not args or (isinstance(args[0], ast.Constant) and args[0].value is None)


def scan(text: str) -> list[Use]:
    if not any(k in text for k in _KEYWORDS) and not _ATTRIBUTE_ASSIGN.search(text):
        return []
    try:
        tree = ast.parse(text)
    except (SyntaxError, ValueError):
        return []
    v = _Visitor()
    v.visit(tree)
    return v.uses
