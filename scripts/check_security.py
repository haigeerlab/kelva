#!/usr/bin/env python3
"""Static security and privacy gate for Kelva (pure stdlib, zero external deps)."""

from __future__ import annotations

import ast
import importlib
import io
import sys
import tokenize
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent

_SCAN_DIRS = ("src", "manifests", "docs", "spec", "scripts")
_SKIP_PARTS = frozenset({"__pycache__", ".kelva", ".git"})
_SKIP_PRIVACY_FILES = frozenset({"redact.py", "check_security.py"})
_TEXT_EXTS = frozenset({".py", ".json", ".md", ".sh", ".yml", ".yaml", ".toml"})


def _check_python_ast(path: Path, rel: str) -> list[str]:
    issues: list[str] = []
    source = path.read_text(encoding="utf-8")
    tree = ast.parse(source, filename=rel)
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            for kw in node.keywords:
                if kw.arg == "shell" and isinstance(kw.value, ast.Constant) and kw.value.value is True:
                    issues.append(f"{rel}:{node.lineno}: forbidden shell=True")
    if rel.startswith("src/kelva/") or rel.startswith("scripts/"):
        suppressions = ("type: " + "ignore", "no" + "qa")
        for tok in tokenize.generate_tokens(io.StringIO(source).readline):
            if tok.type == tokenize.COMMENT and any(marker in tok.string for marker in suppressions):
                issues.append(f"{rel}:{tok.start[0]}: forbidden lint/type suppression")
    return issues


def main() -> int:
    src_dir = str(REPO_ROOT / "src")
    if src_dir not in sys.path:
        sys.path.insert(0, src_dir)
    redact_mod = importlib.import_module("kelva.core.redact")
    find_private_leaks = redact_mod.find_private_leaks

    findings: list[str] = []
    for folder in _SCAN_DIRS:
        root = REPO_ROOT / folder
        if not root.is_dir():
            continue
        for path in sorted(root.rglob("*")):
            if any(part in _SKIP_PARTS for part in path.parts):
                continue
            if path.is_symlink():
                findings.append(f"{path.relative_to(REPO_ROOT).as_posix()}: unexpected symlink in repository")
                continue
            if not path.is_file():
                continue
            resolved = path.resolve(strict=True)
            if not resolved.is_relative_to(REPO_ROOT):
                findings.append(f"{path.name}: escapes repository root")
                continue
            if resolved.suffix.lower() not in _TEXT_EXTS:
                continue
            rel = resolved.relative_to(REPO_ROOT).as_posix()
            if resolved.suffix == ".py" and (rel.startswith("src/") or rel.startswith("scripts/")):
                findings.extend(_check_python_ast(resolved, rel))
            if resolved.name in _SKIP_PRIVACY_FILES:
                continue
            text = resolved.read_text(encoding="utf-8", errors="replace")
            leaks = find_private_leaks(text)
            if leaks:
                findings.append(f"{rel}: privacy/secret pattern matched ({', '.join(leaks)})")

    if findings:
        for item in findings:
            print(f"[SECURITY_FAIL] {item}", file=sys.stderr)
        return 1
    print("OK: security gate passed (0 shell=True and 0 suppressions in src/scripts; 0 privacy leaks)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
