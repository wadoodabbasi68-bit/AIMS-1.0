"""Create or verify the SHA-256 manifest consumed by the native launcher."""
from __future__ import annotations

import argparse
import hashlib
from pathlib import Path, PurePosixPath
import sys

MANIFEST_NAME = "manifest.sha256"
EXCLUDED_DIRS = {
    ".git", ".venv", "__pycache__", ".pytest_cache", ".mypy_cache",
    ".ruff_cache", "state", "build", "packages", "bin", "obj", ".vs",
    "htmlcov",
}
EXCLUDED_NAMES = {MANIFEST_NAME, ".coverage"}
EXCLUDED_SUFFIXES = {".pyc", ".pyo", ".sqlite3", ".log", ".sys", ".pdb"}
REQUIRED_FILES = {
    "src/aims_orbit_core.py",
    "driver/runtime/AimsOrbitGameRuntime.c",
    "data/dumps/AllDumpedRVA.txt",
    "data/dumps/TYPEINFO_DUMP.txt",
}


def included_files(root: Path) -> list[Path]:
    files = []
    for path in root.rglob("*"):
        if not path.is_file():
            continue
        relative = path.relative_to(root)
        if any(part in EXCLUDED_DIRS for part in relative.parts):
            continue
        if path.name in EXCLUDED_NAMES or path.suffix.lower() in EXCLUDED_SUFFIXES:
            continue
        files.append(path)
    return sorted(files, key=lambda item: item.relative_to(root).as_posix().casefold())


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def write_manifest(root: Path) -> int:
    entries = []
    for path in included_files(root):
        relative = path.relative_to(root).as_posix()
        entries.append(f"{sha256(path)}  ./{relative}")
    (root / MANIFEST_NAME).write_text("\n".join(entries) + "\n", encoding="utf-8")
    return len(entries)


def verify_manifest(root: Path) -> tuple[int, list[str]]:
    manifest = root / MANIFEST_NAME
    if not manifest.is_file():
        return 0, [f"Missing {MANIFEST_NAME}"]
    errors: list[str] = []
    seen: set[str] = set()
    checked = 0
    for line_number, line in enumerate(manifest.read_text(encoding="utf-8").splitlines(), 1):
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        if len(line) < 66 or line[64:66] != "  ":
            errors.append(f"Line {line_number}: malformed SHA-256 entry")
            continue
        expected = line[:64].lower()
        rel_text = line[66:].strip()
        pure = PurePosixPath(rel_text.removeprefix("./"))
        if len(expected) != 64 or any(char not in "0123456789abcdef" for char in expected):
            errors.append(f"Line {line_number}: invalid SHA-256 digest")
            continue
        if not rel_text.startswith("./") or pure.is_absolute() or ".." in pure.parts:
            errors.append(f"Line {line_number}: unsafe relative path")
            continue
        relative = pure.as_posix()
        if relative in seen:
            errors.append(f"Line {line_number}: duplicate path {relative}")
            continue
        seen.add(relative)
        target = root.joinpath(*pure.parts)
        try:
            resolved_root = root.resolve(strict=True)
            resolved_target = target.resolve(strict=True)
            resolved_target.relative_to(resolved_root)
        except (OSError, ValueError):
            errors.append(f"Line {line_number}: missing file or path escapes project: {relative}")
            continue
        if not target.is_file():
            errors.append(f"Line {line_number}: not a regular file: {relative}")
            continue
        actual = sha256(target)
        if actual != expected:
            errors.append(f"Line {line_number}: SHA-256 mismatch: {relative}")
            continue
        checked += 1
    missing_required = REQUIRED_FILES - seen
    if missing_required:
        errors.append("Required files absent from manifest: " + ", ".join(sorted(missing_required)))
    expected_paths = {path.relative_to(root).as_posix() for path in included_files(root)}
    missing_entries = expected_paths - seen
    if missing_entries:
        errors.append("Project files absent from manifest: " + ", ".join(sorted(missing_entries)))
    stale_entries = seen - expected_paths
    if stale_entries:
        errors.append("Manifest contains stale file entries: " + ", ".join(sorted(stale_entries)))
    if checked < 4:
        errors.append("Manifest has too few verified entries")
    return checked, errors


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--write", action="store_true", help="regenerate manifest.sha256")
    args = parser.parse_args(argv)
    root = Path(__file__).resolve().parents[1]
    if args.write:
        count = write_manifest(root)
        print(f"Wrote {MANIFEST_NAME}: {count} files")
        return 0
    count, errors = verify_manifest(root)
    if errors:
        for error in errors:
            print(f"FAIL: {error}", file=sys.stderr)
        return 1
    print(f"PASS: {count} files match {MANIFEST_NAME}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
