"""Just enough ELF reading for shared-library names: DT_SONAME and DT_NEEDED."""

from __future__ import annotations

import struct
from dataclasses import dataclass, field
from pathlib import Path

DT_NEEDED, DT_SONAME = 1, 14


@dataclass
class ElfInfo:
    soname: str | None = None
    needed: list[str] = field(default_factory=list)


def read_elf(path: Path) -> ElfInfo | None:
    """SONAME and NEEDED entries of an ELF shared object, or None if it is not one."""
    try:
        data = path.read_bytes()
    except OSError:
        return None
    if data[:4] != b"\x7fELF" or len(data) < 64:
        return None
    is64 = data[4] == 2
    end = "<" if data[5] == 1 else ">"
    try:
        if is64:
            shoff, = struct.unpack_from(end + "Q", data, 0x28)
            shentsize, shnum, shstrndx = struct.unpack_from(end + "HHH", data, 0x3A)
        else:
            shoff, = struct.unpack_from(end + "I", data, 0x20)
            shentsize, shnum, shstrndx = struct.unpack_from(end + "HHH", data, 0x2E)
        sections = []
        for i in range(shnum):
            base = shoff + i * shentsize
            if is64:
                _name, stype, _flags, _addr, off, size, link = struct.unpack_from(end + "IIQQQQI", data, base)
            else:
                _name, stype, _flags, _addr, off, size, link = struct.unpack_from(end + "IIIIIII", data, base)
            sections.append((stype, off, size, link))
        dynamic = next((s for s in sections if s[0] == 6), None)  # SHT_DYNAMIC
        if dynamic is None:
            return ElfInfo()
        _, off, size, link = dynamic
        strtab_off = sections[link][1]

        def string(at: int) -> str:
            stop = data.index(b"\0", strtab_off + at)
            return data[strtab_off + at:stop].decode("utf-8", "replace")

        info = ElfInfo()
        fmt, step = (end + "qQ", 16) if is64 else (end + "iI", 8)
        for pos in range(off, off + size, step):
            tag, val = struct.unpack_from(fmt, data, pos)
            if tag == 0:
                break
            if tag == DT_NEEDED:
                info.needed.append(string(val))
            elif tag == DT_SONAME:
                info.soname = string(val)
        return info
    except (struct.error, IndexError, ValueError):
        return None
