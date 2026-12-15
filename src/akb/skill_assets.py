"""Read-only access to the packaged portable AKB agent skill assets."""

from importlib.resources import files
from importlib.resources.abc import Traversable

SKILL_NAME = "akb"


def skill_root() -> Traversable:
    """Return the packaged root directory for the portable AKB skill."""
    return files("akb").joinpath("skills", SKILL_NAME)


def skill_files() -> dict[str, Traversable]:
    """Return relative POSIX paths mapped to packaged Traversable files."""
    root = skill_root()
    entries: dict[str, Traversable] = {"SKILL.md": root.joinpath("SKILL.md")}
    refs = root.joinpath("references")
    if refs.is_dir():
        for item in sorted(refs.iterdir(), key=lambda entry: entry.name):
            if item.is_file() and item.name.endswith(".md"):
                entries[f"references/{item.name}"] = item
    return entries
