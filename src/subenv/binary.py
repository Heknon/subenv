"""Just enough reading of native libraries for subenv's checks: ELF, Mach-O and PE.

For each shared object, extension module or executable: the name other objects link it
by (ELF ``DT_SONAME``, Mach-O ``LC_ID_DYLIB``, a PE's file name), the libraries it links
against, the symbols it leaves for the loader to find, and the ones it provides.

Symbol names are reported as C spells them: Mach-O's leading underscore is dropped, and a
PE's imports are also grouped by the DLL they come from.
"""

from __future__ import annotations

import struct
import sys
from dataclasses import dataclass, field
from pathlib import Path

_SUFFIXES = (".so", ".dylib", ".dll", ".pyd")


def is_library_name(filename: str) -> bool:
    """A file name native code is loaded from: ``x.so``, ``x.so.1``, ``x.dylib``, ``x.dll``, ``x.pyd``."""
    lower = filename.lower()
    return lower.endswith(_SUFFIXES) or ".so." in lower


@dataclass
class Binary:
    format: str                       # "elf", "macho" or "pe"
    name: str | None = None           # what other objects link it by, when it says
    needed: list[str] = field(default_factory=list)
    imported: set[str] = field(default_factory=set)
    exported: set[str] = field(default_factory=set)
    imported_from: dict[str, set[str]] = field(default_factory=dict)  # PE: lower-case DLL name -> symbols
    # Imports the loader looks up in the process's global scope, where an RTLD_GLOBAL library
    # can answer: all of an ELF object's, a Mach-O image's flat-namespace ones, none on Windows.
    global_imports: set[str] = field(default_factory=set)


def read(path: Path) -> Binary | None:
    """What ``path`` links and imports, or None if it is not a native binary subenv can read."""
    try:
        data = Path(path).read_bytes()
    except OSError:
        return None
    try:
        if data[:4] == b"\x7fELF":
            return _elf(data)
        if data[:2] == b"MZ":
            return _pe(data, Path(path).name)
        if data[:4] in _MACHO_MAGIC or data[:4] in _FAT_MAGIC:
            return _macho(data)
    except (struct.error, IndexError, ValueError, UnicodeDecodeError):
        return None
    return None


def imported_symbols(path: Path) -> set[str] | None:
    """Symbols a binary leaves for the loader to find, or None if unreadable."""
    b = read(path)
    return None if b is None else b.imported


def exported_symbols(path: Path) -> set[str] | None:
    """Symbols a binary provides to others, or None if unreadable."""
    b = read(path)
    return None if b is None else b.exported


def _cstr(data: bytes, at: int) -> str:
    return data[at:data.index(b"\0", at)].decode("utf-8", "replace")


# --- ELF ---------------------------------------------------------------------------------
DT_NEEDED, DT_SONAME = 1, 14


def _elf(data: bytes) -> Binary:
    out = Binary("elf")
    is64 = data[4] == 2
    end = "<" if data[5] == 1 else ">"
    if is64:
        shoff, = struct.unpack_from(end + "Q", data, 0x28)
        shentsize, shnum = struct.unpack_from(end + "HH", data, 0x3A)
        sec_fmt, sym_fmt, sym_size = end + "IIQQQQII", end + "IBBHQQ", 24
        dyn_fmt, dyn_size = end + "qQ", 16
    else:
        shoff, = struct.unpack_from(end + "I", data, 0x20)
        shentsize, shnum = struct.unpack_from(end + "HH", data, 0x2E)
        sec_fmt, sym_fmt, sym_size = end + "IIIIIIII", end + "IIIBBH", 16
        dyn_fmt, dyn_size = end + "iI", 8
    sections = [struct.unpack_from(sec_fmt, data, shoff + i * shentsize) for i in range(shnum)]
    for _name, stype, _flags, _addr, off, size, link, _info in sections:
        if stype == 6:  # SHT_DYNAMIC
            strtab = sections[link][4]
            for pos in range(off, off + size, dyn_size):
                tag, val = struct.unpack_from(dyn_fmt, data, pos)
                if tag == 0:
                    break
                if tag == DT_NEEDED:
                    out.needed.append(_cstr(data, strtab + val))
                elif tag == DT_SONAME:
                    out.name = _cstr(data, strtab + val)
        elif stype == 11:  # SHT_DYNSYM
            strtab = sections[link][4]
            for pos in range(off + sym_size, off + size, sym_size):  # entry 0 is the null symbol
                fields = struct.unpack_from(sym_fmt, data, pos)
                if is64:
                    st_name, st_info, _other, st_shndx = fields[:4]
                else:
                    st_name, st_info, st_shndx = fields[0], fields[3], fields[5]
                if not st_name:
                    continue
                if st_shndx == 0:
                    out.imported.add(_cstr(data, strtab + st_name))
                elif (st_info >> 4) in (1, 2):  # GLOBAL or WEAK
                    out.exported.add(_cstr(data, strtab + st_name))
    out.global_imports = set(out.imported)
    return out


# --- Mach-O ------------------------------------------------------------------------------
_MACHO_MAGIC = {b"\xcf\xfa\xed\xfe": True, b"\xce\xfa\xed\xfe": False}  # little-endian 64- and 32-bit
_FAT_MAGIC = {b"\xca\xfe\xba\xbe": False, b"\xca\xfe\xba\xbf": True}    # big-endian; True: 64-bit offsets
LC_SYMTAB, LC_ID_DYLIB = 0x2, 0xD
_LC_LOADS = {0xC, 0x20, 0x80000018, 0x8000001F, 0x80000023}  # LOAD, LAZY_LOAD, LOAD_WEAK, REEXPORT, LOAD_UPWARD
CPU_ARM64, CPU_X86_64 = 0x0100000C, 0x01000007
_HOST_CPU = {"arm64": CPU_ARM64, "aarch64": CPU_ARM64, "x86_64": CPU_X86_64, "AMD64": CPU_X86_64}


def _macho(data: bytes) -> Binary:
    if data[:4] in _FAT_MAGIC:
        wide = _FAT_MAGIC[data[:4]]
        count, = struct.unpack_from(">I", data, 4)
        slices = []
        for i in range(count):
            if wide:
                cpu, _sub, offset, size, _align, _res = struct.unpack_from(">iiQQII", data, 8 + i * 32)
            else:
                cpu, _sub, offset, size, _align = struct.unpack_from(">iiIII", data, 8 + i * 20)
            slices.append((cpu & 0xFFFFFFFF, data[offset:offset + size]))
        if not slices:
            raise ValueError("empty universal binary")
        import platform

        host = _HOST_CPU.get(platform.machine())
        slices.sort(key=lambda s: s[0] != host)  # the slice this machine loads first
        out = _thin(slices[0][1])
        for _cpu, thin in slices[1:]:  # an import any slice makes is one this file makes
            other = _thin(thin)
            out.imported |= other.imported
            out.global_imports |= other.global_imports
        return out
    return _thin(data)


def _thin(data: bytes) -> Binary:
    is64 = _MACHO_MAGIC.get(data[:4])
    if is64 is None:
        raise ValueError("not a Mach-O slice")
    ncmds, flags = struct.unpack_from("<II", data, 16)[0], struct.unpack_from("<I", data, 24)[0]
    two_level = bool(flags & 0x80)  # MH_TWOLEVEL: each import names the library it comes from
    pos = 32 if is64 else 28
    out = Binary("macho")
    for _ in range(ncmds):
        cmd, size = struct.unpack_from("<II", data, pos)
        if cmd in _LC_LOADS or cmd == LC_ID_DYLIB:
            name_off, = struct.unpack_from("<I", data, pos + 8)
            name = _cstr(data, pos + name_off)
            if cmd == LC_ID_DYLIB:
                out.name = name
            else:
                out.needed.append(name)
        elif cmd == LC_SYMTAB:
            symoff, nsyms, stroff, _strsize = struct.unpack_from("<IIII", data, pos + 8)
            entry, fmt = (16, "<IBBHQ") if is64 else (12, "<IBBHI")
            for i in range(nsyms):
                n_strx, n_type, _sect, desc, _value = struct.unpack_from(fmt, data, symoff + i * entry)
                if n_type & 0xE0 or not n_type & 0x01 or not n_strx:  # debug entries; not external
                    continue
                kind = n_type & 0x0E
                sym = _cstr(data, stroff + n_strx)
                sym = sym[1:] if sym.startswith("_") else sym
                if kind == 0x0:  # N_UNDF
                    out.imported.add(sym)
                    if not two_level or (desc >> 8) & 0xFF == 0xFE:  # flat, or DYNAMIC_LOOKUP_ORDINAL
                        out.global_imports.add(sym)
                elif kind == 0xE and not n_type & 0x10:  # N_SECT, not private extern
                    out.exported.add(sym)
        pos += size
    return out


# --- PE ----------------------------------------------------------------------------------
def _pe(data: bytes, filename: str) -> Binary:
    pe, = struct.unpack_from("<I", data, 0x3C)
    if data[pe:pe + 4] != b"PE\0\0":
        raise ValueError("not a PE file")
    nsections, = struct.unpack_from("<H", data, pe + 6)
    opt_size, = struct.unpack_from("<H", data, pe + 20)
    opt = pe + 24
    magic, = struct.unpack_from("<H", data, opt)
    wide = magic == 0x20B
    dirs = opt + (112 if wide else 96)
    ndirs, = struct.unpack_from("<I", data, dirs - 4)
    directory = [struct.unpack_from("<II", data, dirs + i * 8) for i in range(min(ndirs, 16))]
    sections = []
    for i in range(nsections):
        _vsize, vaddr, raw_size, raw_ptr = struct.unpack_from("<IIII", data, opt + opt_size + i * 40 + 8)
        sections.append((vaddr, max(_vsize, raw_size), raw_ptr))

    def at(rva: int) -> int:
        for vaddr, size, raw in sections:
            if vaddr <= rva < vaddr + size:
                return raw + rva - vaddr
        raise ValueError(f"RVA {rva:#x} is outside the file")

    out = Binary("pe", name=filename)
    thunk_fmt, ordinal_flag = ("<Q", 1 << 63) if wide else ("<I", 1 << 31)
    step = 8 if wide else 4

    def names_at(rva: int) -> set[str]:
        found, pos = set(), at(rva)
        while True:
            thunk, = struct.unpack_from(thunk_fmt, data, pos)
            if not thunk:
                return found
            if not thunk & ordinal_flag:
                found.add(_cstr(data, at(thunk & 0x7FFFFFFF) + 2))
            pos += step

    def add(dll: str, symbols: set[str]) -> None:
        out.needed.append(dll)
        out.imported |= symbols
        out.imported_from.setdefault(dll.lower(), set()).update(symbols)

    if len(directory) > 1 and directory[1][0]:  # imports
        pos = at(directory[1][0])
        while True:
            lookup, _time, _fwd, name, iat = struct.unpack_from("<IIIII", data, pos)
            if not (lookup or name or iat):
                break
            add(_cstr(data, at(name)), names_at(lookup or iat))
            pos += 20
    if len(directory) > 13 and directory[13][0]:  # delay-loaded imports
        pos = at(directory[13][0])
        while True:
            _attrs, name, _handle, iat, lookup = struct.unpack_from("<IIIII", data, pos)
            if not (name or iat):
                break
            add(_cstr(data, at(name)), names_at(lookup or iat))
            pos += 32
    if directory and directory[0][0]:  # exports
        e = at(directory[0][0])  # the name the loader goes by is the file's, not the table's
        count, names_rva = struct.unpack_from("<I", data, e + 24)[0], struct.unpack_from("<I", data, e + 32)[0]
        for i in range(count):
            rva, = struct.unpack_from("<I", data, at(names_rva) + 4 * i)
            out.exported.add(_cstr(data, at(rva)))
    return out


def platform_format() -> str:
    """The binary format this interpreter loads."""
    if sys.platform == "win32":
        return "pe"
    if sys.platform == "darwin":
        return "macho"
    return "elf"
