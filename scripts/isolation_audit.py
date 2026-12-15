"""Compare content inventories for a vault or explicitly named private files."""

import argparse
import hashlib
import json
import os
from pathlib import Path


def capture(files: list[Path], vault: Path | None = None) -> dict:
    paths = {f"file/{index}/{path.name}": path for index, path in enumerate(files)}
    if vault is not None:
        for root, dirs, names in os.walk(vault, followlinks=False):
            folder = Path(root)
            dirs[:] = [name for name in dirs if not linked(folder / name) and name != ".trash"]
            for name in names:
                relative = (folder / name).relative_to(vault)
                if relative.parts[0] == ".obsidian" and (
                    name.startswith("workspace")
                    or "cache" in (part.lower() for part in relative.parts)
                ):
                    continue
                paths[f"vault/{relative.as_posix()}"] = folder / name
    result = {}
    for key, path in sorted(paths.items()):
        if not linked(path) and path.is_file():
            with path.open("rb") as handle:
                result[key] = hashlib.file_digest(handle, "sha256").hexdigest()
    return result


def linked(path: Path) -> bool:
    return path.is_symlink() or getattr(path, "is_junction", lambda: False)()


def differences(before: dict, after: dict) -> dict:
    return {
        "added": sorted(after.keys() - before.keys()),
        "removed": sorted(before.keys() - after.keys()),
        "modified": sorted(
            key for key in before.keys() & after.keys() if before[key] != after[key]
        ),
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--vault", type=Path)
    parser.add_argument("--file", type=Path, action="append", default=[])
    parser.add_argument("--compare", type=Path)
    args = parser.parse_args()
    inventory = capture(args.file, args.vault)
    if args.compare:
        inventory = differences(json.loads(args.compare.read_text(encoding="utf-8")), inventory)
    print(json.dumps(inventory, indent=2, ensure_ascii=True))


if __name__ == "__main__":
    main()
