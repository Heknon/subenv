"""Read the GOT slots a loaded ELF object uses for given symbols, and its RELRO range.

Only what the C import hooks need: 64-bit little-endian objects on x86_64 and aarch64,
read through the dynamic section (so stripped section headers do not matter).
"""

from __future__ import annotations

import struct

EM_X86_64, EM_AARCH64 = 62, 183
# Relocations that fill a GOT slot with a symbol's address: GLOB_DAT and JUMP_SLOT.
_SLOT_TYPES = {EM_X86_64: frozenset({6, 7}), EM_AARCH64: frozenset({1025, 1026})}
PT_LOAD, PT_DYNAMIC, PT_GNU_RELRO = 1, 2, 0x6474E552
DT_PLTRELSZ, DT_STRTAB, DT_SYMTAB, DT_RELA, DT_RELASZ, DT_JMPREL = 2, 5, 6, 7, 8, 23


class ElfImports:
    __slots__ = ("slots", "relro")

    def __init__(self, slots, relro):
        self.slots = slots  # [(offset from load base, symbol)]
        self.relro = relro  # (start, end) offsets from load base, or None


def supported_machine(path) -> bool:
    try:
        with open(path, "rb") as f:
            head = f.read(20)
    except OSError:
        return False
    return _header_ok(head)


def _header_ok(data) -> bool:
    if len(data) < 20 or data[:4] != b"\x7fELF" or data[4] != 2 or data[5] != 1:
        return False
    return struct.unpack_from("<H", data, 18)[0] in _SLOT_TYPES


def read_imports(path, symbols) -> ElfImports | None:
    """GOT slots binding any of ``symbols`` in the shared object at ``path``; None if unreadable."""
    try:
        with open(path, "rb") as f:
            data = f.read()
    except OSError:
        return None
    if not _header_ok(data):
        return None
    try:
        return _parse(data, symbols)
    except (struct.error, IndexError, ValueError):
        return None


def _parse(data, symbols):
    machine = struct.unpack_from("<H", data, 18)[0]
    slot_types = _SLOT_TYPES[machine]
    phoff, = struct.unpack_from("<Q", data, 0x20)
    phentsize, phnum = struct.unpack_from("<HH", data, 0x36)
    loads, dynamic, relro = [], None, None
    for i in range(phnum):
        p_type, _flags, p_offset, p_vaddr, _paddr, p_filesz, p_memsz, _align = struct.unpack_from(
            "<IIQQQQQQ", data, phoff + i * phentsize
        )
        if p_type == PT_LOAD:
            loads.append((p_vaddr, p_offset, p_filesz))
        elif p_type == PT_DYNAMIC:
            dynamic = (p_offset, p_filesz)
        elif p_type == PT_GNU_RELRO:
            relro = (p_vaddr, p_vaddr + p_memsz)
    if dynamic is None:
        return ElfImports([], relro)

    def file_offset(vaddr):
        for start, offset, size in loads:
            if start <= vaddr < start + size:
                return offset + vaddr - start
        raise ValueError(f"address {vaddr:#x} is outside the file")

    tags = {}
    off, size = dynamic
    for pos in range(off, off + size, 16):
        tag, val = struct.unpack_from("<qQ", data, pos)
        if tag == 0:
            break
        tags.setdefault(tag, val)
    if DT_SYMTAB not in tags or DT_STRTAB not in tags:
        return ElfImports([], relro)
    symtab, strtab = file_offset(tags[DT_SYMTAB]), file_offset(tags[DT_STRTAB])
    tables = []
    if DT_RELA in tags:
        tables.append((tags[DT_RELA], tags.get(DT_RELASZ, 0)))
    if DT_JMPREL in tags:
        tables.append((tags[DT_JMPREL], tags.get(DT_PLTRELSZ, 0)))
    wanted = {s.encode(): s for s in symbols}
    names = {}
    slots = []
    for vaddr, total in tables:
        start = file_offset(vaddr)
        for pos in range(start, start + total, 24):
            r_offset, r_info, _addend = struct.unpack_from("<QQq", data, pos)
            if (r_info & 0xFFFFFFFF) not in slot_types:
                continue
            index = r_info >> 32
            name = names.get(index)
            if name is None:
                st_name, = struct.unpack_from("<I", data, symtab + index * 24)
                at = strtab + st_name
                name = names[index] = data[at:data.index(b"\0", at)]
            symbol = wanted.get(name)
            if symbol is not None:
                slots.append((r_offset, symbol))
    return ElfImports(slots, relro)
