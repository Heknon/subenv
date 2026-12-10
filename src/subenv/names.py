"""Distribution names, requirement names, and the import names a distribution installs."""

from __future__ import annotations

import csv
import re
from dataclasses import dataclass, field
from email.parser import HeaderParser
from pathlib import Path, PurePosixPath

_REQ_NAME = re.compile(r"^\s*([A-Za-z0-9][A-Za-z0-9._-]*)")
EXTENSION_SUFFIXES = (".so", ".pyd", ".dylib")


def normalize(name: str) -> str:
    """PEP 503 normalized distribution name."""
    return re.sub(r"[-_.]+", "-", name).lower()


def requirement_name(requirement: str) -> str:
    m = _REQ_NAME.match(requirement)
    if not m:
        raise ValueError(f"not a requirement: {requirement!r}")
    return normalize(m.group(1))


def overlaps(a: str, b: str) -> bool:
    """Whether two dotted import prefixes claim any module in common."""
    return a == b or a.startswith(b + ".") or b.startswith(a + ".")


def minimal_prefixes(prefixes) -> set[str]:
    """Drop prefixes already covered by a shorter one."""
    out: set[str] = set()
    for p in sorted(set(prefixes), key=lambda s: s.count(".")):
        if not any(p.startswith(q + ".") for q in out):
            out.add(p)
    return out


@dataclass
class InstalledDist:
    name: str  # normalized
    version: str
    dist_info: Path
    files: list[str] = field(default_factory=list)  # RECORD paths, relative to the site dir
    prefixes: set[str] = field(default_factory=set)
    pth_files: list[str] = field(default_factory=list)
    extensions: list[str] = field(default_factory=list)


def _is_regular_package(d: Path) -> bool:
    if (d / "__init__.py").is_file():
        return True
    return any(p.name.startswith("__init__.") and p.name.endswith(EXTENSION_SUFFIXES) for p in d.glob("__init__.*"))


def _module_stem(filename: str) -> str | None:
    if filename.endswith(".py"):
        stem = filename[:-3]
    elif filename.endswith(EXTENSION_SUFFIXES):
        stem = filename.split(".", 1)[0]
    else:
        return None
    return stem if stem.isidentifier() else None


def import_prefixes(site: Path, files: list[str]) -> set[str]:
    """Import names a distribution provides, as dotted prefixes.

    A regular package or a top-level module is one prefix. Inside a namespace package
    (a directory without ``__init__``) the prefix goes one level deeper, so two
    distributions sharing ``google`` claim ``google.protobuf`` and ``google.api_core``.
    """
    out: set[str] = set()
    for rel in files:
        parts = PurePosixPath(rel).parts
        if not parts or parts[0] == ".." or parts[0].endswith((".dist-info", ".data")) or "__pycache__" in parts:
            continue
        for i, part in enumerate(parts):
            if i == len(parts) - 1:
                stem = _module_stem(part)
                if stem and stem != "__init__":
                    out.add(".".join((*parts[:i], stem)))
                break
            if not part.isidentifier():
                break
            if _is_regular_package(site.joinpath(*parts[: i + 1])):
                out.add(".".join(parts[: i + 1]))
                break
    return minimal_prefixes(out)


def read_dist(site: Path, dist_info: Path) -> InstalledDist | None:
    meta = dist_info / "METADATA"
    if not meta.is_file():
        return None
    headers = HeaderParser().parsestr(meta.read_text(encoding="utf-8", errors="replace"))
    name, version = headers.get("Name"), headers.get("Version")
    if not name or not version:
        return None
    files: list[str] = []
    record = dist_info / "RECORD"
    if record.is_file():
        with record.open(newline="", encoding="utf-8") as f:
            files = [row[0] for row in csv.reader(f) if row]
    d = InstalledDist(normalize(name), version, dist_info, files)
    d.prefixes = import_prefixes(site, files)
    d.pth_files = [f for f in files if "/" not in f and f.endswith(".pth")]
    d.extensions = [f for f in files if f.endswith(EXTENSION_SUFFIXES) and not f.startswith("..")]
    return d


def scan_site(*sites: Path) -> dict[str, InstalledDist]:
    """Every distribution installed in the given site directories, by normalized name."""
    out: dict[str, InstalledDist] = {}
    for site in sites:
        if not site.is_dir():
            continue
        for info in sorted(site.glob("*.dist-info")):
            d = read_dist(site, info)
            if d is not None and d.name not in out:
                out[d.name] = d
    return out
