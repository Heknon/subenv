"""Builders for fake environments: package trees, wheels and import maps."""

from __future__ import annotations

import base64
import hashlib
import json
import os
import subprocess
import sys
import textwrap
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
RUNTIME_SRC = ROOT / "src"


def available_pythons() -> list[str]:
    """Interpreters for 3.11 to 3.14 found on PATH or by uv; the current one if none."""
    import shutil

    found = []
    for v in ("3.11", "3.12", "3.13", "3.14"):
        exe = shutil.which(f"python{v}")
        if exe is None and shutil.which("uv"):
            proc = subprocess.run(["uv", "python", "find", "--system", v], capture_output=True, text=True)
            exe = proc.stdout.strip() if proc.returncode == 0 else None
        if exe:
            found.append(exe)
    return found or [sys.executable]


def write_tree(base: Path, files: dict[str, str]) -> None:
    for rel, content in files.items():
        p = base / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(textwrap.dedent(content).lstrip("\n"))


def write_dist_info(site: Path, name: str, version: str, files: list[str], requires: list[str] = ()) -> None:
    info = site / f"{name.replace('-', '_')}-{version}.dist-info"
    info.mkdir(parents=True, exist_ok=True)
    meta = [f"Metadata-Version: 2.1", f"Name: {name}", f"Version: {version}"]
    meta += [f"Requires-Dist: {r}" for r in requires]
    (info / "METADATA").write_text("\n".join(meta) + "\n")
    record = [f"{f},," for f in files] + [f"{info.name}/METADATA,,", f"{info.name}/RECORD,,"]
    (info / "RECORD").write_text("\n".join(record) + "\n")


def write_map(venv_subenv: Path, realms: list[dict]) -> Path:
    venv_subenv.mkdir(parents=True, exist_ok=True)
    p = venv_subenv / "importmap.json"
    p.write_text(json.dumps({"version": 1, "realms": realms}, indent=2))
    return p


def run_python(code: str, *, map_path: Path, main_site: Path, python: str = sys.executable, env=None, check=True):
    """Run ``code`` with the runtime installed from ``map_path`` and ``main_site`` on sys.path."""
    prelude = textwrap.dedent(
        f"""
        import sys
        sys.path.insert(0, {str(main_site)!r})
        sys.path.insert(0, {str(RUNTIME_SRC)!r})
        import subenv_runtime._registry as _r
        _r.install({str(map_path)!r})
        """
    )
    full_env = dict(os.environ)
    full_env.pop("PYTHONPATH", None)
    full_env.update(env or {})
    proc = subprocess.run(
        [python, "-I", "-c", prelude + textwrap.dedent(code)],
        capture_output=True,
        text=True,
        env=full_env,
    )
    if check and proc.returncode != 0:
        raise AssertionError(f"exit {proc.returncode}\nstdout:\n{proc.stdout}\nstderr:\n{proc.stderr}")
    return proc


def build_wheel(dest: Path, name: str, version: str, files: dict[str, str], requires: list[str] = (),
                tag: str = "py3-none-any", binary_files: dict[str, bytes] | None = None) -> Path:
    """Write a minimal valid wheel; no build backend needed."""
    dist = name.replace("-", "_")
    info = f"{dist}-{version}.dist-info"
    entries: dict[str, bytes] = {k: textwrap.dedent(v).lstrip("\n").encode() for k, v in files.items()}
    entries.update(binary_files or {})
    meta = ["Metadata-Version: 2.1", f"Name: {name}", f"Version: {version}"]
    meta += [f"Requires-Dist: {r}" for r in requires]
    entries[f"{info}/METADATA"] = ("\n".join(meta) + "\n").encode()
    entries[f"{info}/WHEEL"] = (
        f"Wheel-Version: 1.0\nGenerator: subenv-tests\nRoot-Is-Purelib: {'true' if tag.endswith('any') else 'false'}\nTag: {tag}\n"
    ).encode()
    record = []
    for path, data in entries.items():
        digest = base64.urlsafe_b64encode(hashlib.sha256(data).digest()).rstrip(b"=").decode()
        record.append(f"{path},sha256={digest},{len(data)}")
    record.append(f"{info}/RECORD,,")
    entries[f"{info}/RECORD"] = ("\n".join(record) + "\n").encode()
    dest.mkdir(parents=True, exist_ok=True)
    whl = dest / f"{dist}-{version}-{tag}.whl"
    with zipfile.ZipFile(whl, "w") as z:
        for path, data in entries.items():
            z.writestr(path, data)
    return whl


def compile_extension(src: str, module: str, out_dir: Path, python: str = sys.executable) -> Path:
    """Compile a single-file C extension for ``python``; returns the extension's path.

    ``cc`` on Linux and macOS; MSVC, found by setuptools, on Windows.
    """
    info = json.loads(subprocess.check_output([
        python, "-c",
        "import sys,sysconfig,json,os;print(json.dumps({'inc':sysconfig.get_paths()['include'],"
        "'suffix':sysconfig.get_config_var('EXT_SUFFIX'),'libs':os.path.join(sys.base_prefix,'libs')}))",
    ]))
    out_dir.mkdir(parents=True, exist_ok=True)
    c = out_dir / f"{module}.c"
    c.write_text(textwrap.dedent(src))
    so = out_dir / f"{module}{info['suffix']}"
    if sys.platform == "win32":
        import tempfile

        from setuptools._distutils.ccompiler import new_compiler

        compiler = new_compiler()
        with tempfile.TemporaryDirectory() as build:
            objects = compiler.compile([str(c)], output_dir=build, include_dirs=[info["inc"]])
            # Python.h names python3X.lib itself; it lives in the interpreter's libs folder.
            compiler.link_shared_object(objects, str(so), library_dirs=[info["libs"]],
                                        export_symbols=[f"PyInit_{module}"], build_temp=build)
        return so
    flags = ["-undefined", "dynamic_lookup"] if sys.platform == "darwin" else []
    subprocess.check_call(["cc", "-shared", "-fPIC", "-O0", *flags, f"-I{info['inc']}", str(c), "-o", str(so)])
    return so


def can_compile_extensions() -> bool:
    """Whether compile_extension can work here: cc on Linux and macOS, MSVC on Windows."""
    import shutil

    if sys.platform != "win32":
        return shutil.which("cc") is not None
    try:
        from setuptools._distutils.ccompiler import new_compiler

        compiler = new_compiler()
        compiler.initialize()
        return True
    except Exception:
        return False
