"""A small TOML writer for the files subenv generates (stdlib has a reader only)."""

from __future__ import annotations

import json


def _key(k: str) -> str:
    return k if k.replace("-", "").replace("_", "").isalnum() else json.dumps(k)


def _value(v) -> str:
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, (int, float)):
        return repr(v)
    if isinstance(v, str):
        return json.dumps(v)
    if isinstance(v, (list, tuple)):
        if len(v) > 2 or any(isinstance(x, dict) for x in v):
            return "[\n" + "".join(f"    {_value(x)},\n" for x in v) + "]"
        return "[" + ", ".join(_value(x) for x in v) + "]"
    if isinstance(v, dict):
        return "{ " + ", ".join(f"{_key(k)} = {_value(x)}" for k, x in v.items()) + " }"
    raise TypeError(f"cannot write {type(v).__name__} to TOML")


def _is_table_array(v) -> bool:
    return isinstance(v, list) and bool(v) and all(isinstance(x, dict) for x in v)


def dumps(doc: dict, header: str = "") -> str:
    lines: list[str] = [header.rstrip("\n")] if header else []

    def table(path: list[str], t: dict) -> None:
        scalars = [(k, v) for k, v in t.items() if not isinstance(v, dict) and not _is_table_array(v)]
        if path and (scalars or not any(isinstance(v, dict) or _is_table_array(v) for v in t.values())):
            lines.append(f"\n[{'.'.join(_key(p) for p in path)}]")
        for k, v in scalars:
            lines.append(f"{_key(k)} = {_value(v)}")
        for k, v in t.items():
            if isinstance(v, dict):
                table(path + [k], v)
            elif _is_table_array(v):
                for item in v:
                    lines.append(f"\n[[{'.'.join(_key(p) for p in path + [k])}]]")
                    for ik, iv in item.items():
                        lines.append(f"{_key(ik)} = {_value(iv)}")

    table([], doc)
    return "\n".join(lines).lstrip("\n") + "\n"
