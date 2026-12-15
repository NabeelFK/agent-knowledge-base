from importlib.resources import files
from pathlib import Path

from akb.paths import managed_child

TEMPLATES = {
    "source-note.md": "Source.md",
    "knowledge-note.md": "Knowledge.md",
}


def initialize(vault: Path) -> int:
    """Create missing scaffold entries without replacing existing files."""
    scaffold = files("akb").joinpath("scaffold")
    vault.mkdir(parents=True, exist_ok=True)
    for line in scaffold.joinpath("vault-directories.txt").read_text(encoding="utf-8").splitlines():
        current = vault
        for part in line.split("/"):
            current = managed_child(current, part)
            current.mkdir(exist_ok=True)
    templates = vault / "99 - System" / "Templates"
    created = 0
    for packaged, filename in TEMPLATES.items():
        try:
            with (templates / filename).open("x", encoding="utf-8", newline="\n") as output:
                output.write(scaffold.joinpath(packaged).read_text(encoding="utf-8"))
            created += 1
        except FileExistsError:
            pass
    return created
