"""Check installed files against the payload manifest without network access or writes."""

import argparse
import hashlib
import json
from pathlib import Path, PurePosixPath


def digest(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def verify(root: Path, trusted_manifest: Path | None = None) -> dict:
    root = root.resolve(strict=True)
    manifest = root / "MANIFEST.sha256.json"
    if trusted_manifest and digest(manifest) != digest(trusted_manifest):
        raise ValueError("The installed manifest differs from the supplied build manifest.")
    files = json.loads(manifest.read_text(encoding="utf-8"))
    required = {"runtime/python.exe", "runtime/pythonw.exe", "run_offline.py", "app/main.py"}
    if not isinstance(files, dict) or not required.issubset(files):
        raise ValueError("Incomplete payload manifest.")
    mismatches = []
    for name, expected in files.items():
        path = PurePosixPath(name)
        if path.is_absolute() or ".." in path.parts or "\\" in name or ":" in name:
            raise ValueError("Invalid manifest path.")
        target = (root / path).resolve()
        if not target.is_relative_to(root) or not target.is_file() or digest(target) != expected:
            mismatches.append(name)
    return {"files_checked": len(files), "mismatches": mismatches}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", nargs="?", type=Path, default=Path(__file__).resolve().parent)
    parser.add_argument("--trusted-manifest", type=Path, help="Separate MANIFEST.sha256.json from the build")
    args = parser.parse_args()
    result = verify(args.directory, args.trusted_manifest)
    print(json.dumps(result))
    raise SystemExit(1 if result["mismatches"] else 0)
