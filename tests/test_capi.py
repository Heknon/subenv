"""The C API classification: complete for every supported CPython, consistent with the hooks."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

from helpers import available_pythons

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

from cpython_exports import interpreter_exports  # noqa: E402
from subenv import capi  # noqa: E402

DATA = Path(__file__).resolve().parent / "data"
EXPORT_FILES = sorted(DATA.glob("cpython-exports-*.txt"))


def test_export_lists_cover_supported_versions():
    assert [p.stem.rsplit("-", 1)[1] for p in EXPORT_FILES] == ["3.11", "3.12", "3.13", "3.14"]


@pytest.mark.parametrize("path", EXPORT_FILES, ids=lambda p: p.stem)
def test_every_exported_symbol_is_classified(path):
    unknown = [s for s in path.read_text().split() if capi.classify(s).kind == capi.UNKNOWN]
    assert unknown == []


@pytest.mark.parametrize("python", available_pythons())
def test_local_interpreters_are_classified(python):
    """Distributions build CPython differently; whatever is installed here must be covered too."""
    version, symbols = interpreter_exports(python)
    unknown = sorted(s for s in symbols if capi.classify(s).kind == capi.UNKNOWN)
    assert unknown == [], f"CPython {version} at {python}"


def test_hooks_and_table_agree():
    """A symbol is 'hooked' exactly when the helper has a wrapper for it on this interpreter."""
    _chook = pytest.importorskip("subenv_runtime._chook")
    _version, exported = interpreter_exports(sys.executable)
    assert exported, "found no exports for this interpreter"
    hooked = {s for s in exported if capi.classify(s).kind == capi.HOOKED}
    assert set(_chook.wrappers()) & exported == hooked


@pytest.mark.parametrize("symbol", [
    # exported only by Windows builds (python3X.dll), so not in the lists above
    "PyErr_SetExcFromWindowsErr", "PyErr_SetExcFromWindowsErrWithFilename",
    "PyErr_SetExcFromWindowsErrWithFilenameObject", "PyErr_SetExcFromWindowsErrWithFilenameObjects",
    "PyErr_SetFromWindowsErr", "PyErr_SetFromWindowsErrWithFilename", "PyExc_WindowsError",
    "PyUnicode_AsMBCSString", "PyUnicode_DecodeCodePageStateful", "PyUnicode_DecodeMBCS",
    "PyUnicode_DecodeMBCSStateful", "PyUnicode_EncodeCodePage", "Py_LegacyWindowsFSEncodingFlag",
    "Py_LegacyWindowsStdioFlag", "_PyOS_SigintEvent", "_Py_get_osfhandle", "_Py_open_osfhandle",
    "_PyWindowsConsoleIO_Type", "_Py_NegativeRefcount", "_Py_RefTotal",
])
def test_windows_exports_are_classified(symbol):
    assert capi.classify(symbol).kind != capi.UNKNOWN


@pytest.mark.parametrize(("symbol", "kind"), [
    ("PyImport_SomethingNew", capi.UNKNOWN),     # a new import function is not trusted
    ("PySys_SetSomethingNew", capi.UNKNOWN),
    ("PyLong_SomethingNew", capi.ISOLATED),      # object families stay object families
    ("_PyImport_SomethingNew", capi.BLOCK),
    ("PyImport_GetModuleDict", capi.SHARED),
    ("PyThreadState_GetDict", capi.HOOKED),
    ("PyOS_setsig", capi.WARN),
    ("Py_Initialize", capi.BLOCK),
    ("Py_InitializeFromConfig", capi.BLOCK),    # applying a configuration stays blocked
    ("PyConfig_InitPythonConfig", capi.ISOLATED),  # filling one the caller owns does not
    ("PyConfig_Clear", capi.ISOLATED),
    ("_PyConfig_InitCompatConfig", capi.BLOCK),
    ("NotPython", capi.UNKNOWN),
])
def test_fails_closed(symbol, kind):
    assert capi.classify(symbol).kind == kind
