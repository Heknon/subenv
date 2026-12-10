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


def _dynamic_symbols(data: bytes, defined: bool) -> set[str]:
    """Names in the dynamic symbol table: those the object imports, or those it defines."""
    if data[:4] != b"\x7fELF" or len(data) < 64:
        return set()
    is64 = data[4] == 2
    end = "<" if data[5] == 1 else ">"
    if is64:
        shoff, = struct.unpack_from(end + "Q", data, 0x28)
        shentsize, shnum = struct.unpack_from(end + "HH", data, 0x3A)
        sec_fmt, sym_fmt, sym_size = end + "IIQQQQII", end + "IBBHQQ", 24
    else:
        shoff, = struct.unpack_from(end + "I", data, 0x20)
        shentsize, shnum = struct.unpack_from(end + "HH", data, 0x2E)
        sec_fmt, sym_fmt, sym_size = end + "IIIIIIII", end + "IIIBBH", 16
    sections = [struct.unpack_from(sec_fmt, data, shoff + i * shentsize) for i in range(shnum)]
    out: set[str] = set()
    for _name, stype, _flags, _addr, off, size, link, _info in sections:
        if stype != 11:  # SHT_DYNSYM
            continue
        strtab = sections[link][4]
        for pos in range(off + sym_size, off + size, sym_size):  # entry 0 is the null symbol
            fields = struct.unpack_from(sym_fmt, data, pos)
            if is64:
                st_name, st_info, _other, st_shndx = fields[:4]
            else:
                st_name, st_info, st_shndx = fields[0], fields[3], fields[5]
            if not st_name or (st_shndx != 0) != defined:
                continue
            if defined and (st_info >> 4) not in (1, 2):  # GLOBAL or WEAK
                continue
            stop = data.index(b"\0", strtab + st_name)
            out.add(data[strtab + st_name:stop].decode("utf-8", "replace"))
    return out


def imported_symbols(path: Path) -> set[str] | None:
    """Symbols a shared object leaves for the dynamic linker to find, or None if unreadable."""
    try:
        return _dynamic_symbols(path.read_bytes(), defined=False)
    except (OSError, struct.error, IndexError, ValueError):
        return None


def exported_symbols(path: Path) -> set[str] | None:
    """Global symbols an executable or shared object provides, or None if unreadable."""
    try:
        return _dynamic_symbols(path.read_bytes(), defined=True)
    except (OSError, struct.error, IndexError, ValueError):
        return None
