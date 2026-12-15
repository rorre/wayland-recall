#!/usr/bin/env python3
"""Enforce the folder arrows of the package.

    core        -> nothing inside this package
    recording   -> core
    webserver   -> core
    cli, __main__ (package root modules) -> core, recording, webserver

`make check` runs this, so a reach across the split fails the build instead of
quietly re-coupling the folders. Pass the package directory to check another
checkout: scripts/check_layers.py /path/to/src/wayland_recall
"""

from __future__ import annotations

import ast
import sys
from pathlib import Path

PACKAGE = "wayland_recall"
ARROWS: dict[str, frozenset[str]] = {
    "core": frozenset(),
    "recording": frozenset({"core"}),
    "webserver": frozenset({"core"}),
}
ROOT_ARROWS = frozenset(ARROWS)


def dependencies(path: Path, package: str) -> set[str]:
    """Modules of ours that `path` imports, as paths inside the package.

    Relative and absolute (`import wayland_recall.x`) spellings are both seen.
    """
    found: set[str] = set()
    for node in ast.walk(ast.parse(path.read_text())):
        if isinstance(node, ast.ImportFrom):
            if node.level:
                parts = package.split(".")
                base = parts[: len(parts) - (node.level - 1)]
                if node.module:
                    base = base + node.module.split(".")
            elif (node.module or "") == PACKAGE or (node.module or "").startswith(f"{PACKAGE}."):
                base = (node.module or "").split(".")
            else:
                continue
            found.add(".".join(base))
        elif isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == PACKAGE or alias.name.startswith(f"{PACKAGE}."):
                    found.add(alias.name)
    inside = {name.split(".", 1)[1] for name in found if name.startswith(f"{PACKAGE}.")}
    # `from . import x` inside the package root resolves to the package itself
    return {name for name in inside if name}


def main(argv: list[str]) -> int:
    root = Path(argv[1]).resolve() if len(argv) > 1 else Path(__file__).resolve().parent.parent / "src" / PACKAGE
    problems: list[str] = []
    modules = sorted(root.rglob("*.py"))
    for path in modules:
        rel = path.relative_to(root)
        folder = rel.parts[0] if len(rel.parts) > 1 else ""
        if folder and folder not in ARROWS:
            problems.append(f"{rel}: folder '{folder}' is not declared in ARROWS")
            continue
        package = f"{PACKAGE}.{'.'.join(rel.parent.parts)}" if rel.parent.parts else PACKAGE
        allowed = ROOT_ARROWS if not folder else ARROWS[folder]
        for dep in sorted(dependencies(path, package)):
            head = dep.split(".")[0]
            if head == folder:
                continue  # same folder, or one root module importing another
            if head not in ARROWS and not folder:
                continue
            if head not in allowed:
                problems.append(f"{rel}: {folder or 'package root'} may not import {dep}")
    for problem in problems:
        print(f"layer violation: {problem}", file=sys.stderr)
    if problems:
        return 1
    print(f"layers ok: {len(modules)} modules, arrows {ARROWS}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
