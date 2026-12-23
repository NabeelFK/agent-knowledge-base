"""Assemble an offline Windows installer from local, prebuilt inputs."""

import argparse
import base64
import csv
import hashlib
import json
import re
import shutil
import subprocess
import sys
from pathlib import Path
from zipfile import ZipFile

ROOT = Path(__file__).resolve().parents[2]
HERE = Path(__file__).resolve().parent
ZIP_START = b"PK\x03\x04"


def digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def check(command, **kwargs):
    return subprocess.run([str(arg) for arg in command], check=True, **kwargs)


def repoint_launchers(site):
    """Let pip's launchers start the bundled Python, wherever AKB is installed.

    pip writes the path of the Python that built the payload into each launcher. That Python is not
    on the user's computer, or it is one without AKB.
    """
    target = rb"#!<launcher_dir>\..\..\..\python.exe"
    changed = {}
    for path in sorted((site / "bin").glob("*.exe")):
        # A launcher is a program, then one #! line, then a ZIP archive.
        program, mark, rest = path.read_bytes().rpartition(b"\n" + ZIP_START)
        start = program.rfind(b"#!")
        if not mark or start < 0:
            raise ValueError(f"Unexpected launcher format: {path.name}")
        data = program[:start] + target + mark + rest
        path.write_bytes(data)
        value = base64.urlsafe_b64encode(hashlib.sha256(data).digest()).rstrip(b"=").decode()
        changed[f"../../bin/{path.name}"] = [f"sha256={value}", str(len(data))]
    for record in site.glob("*.dist-info/RECORD"):
        with record.open(encoding="utf-8", newline="") as fp:
            rows = [[r[0], *changed.pop(r[0], r[1:])] for r in csv.reader(fp)]
        with record.open("w", encoding="utf-8", newline="") as fp:
            csv.writer(fp).writerows(rows)
    if changed:
        raise ValueError("A launcher is missing from its package record.")


def build(args):
    output = args.output.resolve()
    output.mkdir()
    payload = output / "payload"
    runtime = payload / "runtime"
    with ZipFile(args.python) as archive:
        if any(Path(name).name != name for name in archive.namelist()):
            raise ValueError("Use the official flat Windows embeddable Python archive.")
        archive.extractall(runtime)
    (path_file,) = runtime.glob("python*._pth")
    path_file.write_text(
        f"{path_file.stem}.zip\n.\nLib/site-packages\nimport site\n",
        encoding="ascii",
    )
    check(
        [
            sys.executable,
            "-m",
            "pip",
            "install",
            "--no-index",
            "--disable-pip-version-check",
            "--ignore-installed",
            "--no-compile",
            "--find-links",
            args.wheelhouse,
            "--target",
            runtime / "Lib/site-packages",
            f"{args.wheel.resolve()}[onboarding,mcp,telegram]",
        ]
    )
    # pip records the local build path for direct wheel installs. Keep the
    # installed RECORD accurate without shipping the builder's private paths.
    site = runtime / "Lib/site-packages"
    for origin in site.glob("*.dist-info/direct_url.json"):
        record = origin.with_name("RECORD")
        with record.open(encoding="utf-8", newline="") as fp:
            rows = list(csv.reader(fp))
        origin.unlink()
        with record.open("w", encoding="utf-8", newline="") as fp:
            csv.writer(fp).writerows(r for r in rows if r[0] != origin.relative_to(site).as_posix())
    repoint_launchers(site)
    # Run before bundled .pth initializers, which can import packages before sitecustomize.
    (runtime / "Lib/site-packages/00-akb-settings.pth").write_text(
        "import sys; sys.dont_write_bytecode = True\n", encoding="ascii"
    )
    python = runtime / "python.exe"
    check(
        [
            python,
            "-c",
            "import sys, akb.onboarding, prompt_toolkit, mcp, cryptography, win32api; "
            "assert sys.dont_write_bytecode",
        ]
    )
    installed = check([python, "-m", "akb", "-V"], capture_output=True, text=True).stdout.strip()
    for name in ("akb", "akb-mcp", "akb-tray"):
        check([site / "bin" / f"{name}.exe", "--help"], cwd=output, capture_output=True)
    launched = check([site / "bin/akb.exe", "-V"], cwd=output, capture_output=True, text=True)
    if launched.stdout.strip() != installed:
        raise ValueError("The bundled akb.exe does not start the bundled runtime.")
    if any(runtime.rglob("*.pyc")):
        raise ValueError("The embedded runtime wrote loose bytecode during verification.")
    version = installed.removeprefix("akb ")
    if not re.fullmatch(r"\d+\.\d+\.\d+", version):
        raise ValueError("The Windows installer requires a three-part release version.")
    shutil.copytree(args.gui, payload / "gui")
    if not (payload / "gui/AKB.Setup.exe").is_file() or not (payload / "gui/coreclr.dll").is_file():
        raise ValueError("Publish the WPF application as a self-contained win-x64 folder first.")
    shutil.copyfile(ROOT / "assets/brand/akb-icon.ico", payload / "akb-icon.ico")
    (payload / "akb-install.marker").write_text("AKB installer payload\n", encoding="ascii")
    shutil.copyfile(HERE / "retire_payload.py", payload / "retire_payload.py")
    shutil.copyfile(HERE / "lock_owners.py", payload / "lock_owners.py")
    for name in ("LICENSE", "THIRD_PARTY_NOTICES.md"):
        shutil.copyfile(ROOT / name, payload / name)
    frameworks = json.loads((payload / "gui/AKB.Setup.runtimeconfig.json").read_bytes())
    for framework in frameworks["runtimeOptions"]["includedFrameworks"]:
        package = framework["name"].lower() + ".runtime.win-x64"
        pack = args.nuget_packages / package / framework["version"]
        for name in ("LICENSE", "LICENSE.TXT", "THIRD-PARTY-NOTICES.TXT"):
            if (pack / name).is_file():
                shutil.copyfile(pack / name, payload / f"{package}-{name}")
        if not list(payload.glob(f"{package}-LICENSE*")):
            raise ValueError(f"Missing license for {package}")
    if not list(payload.glob("*-THIRD-PARTY-NOTICES.TXT")):
        raise ValueError("Missing .NET notices")
    owned = sorted(
        p.relative_to(payload).as_posix()
        for p in payload.rglob("*")
        if p.is_file() and p.name != "akb-install.marker"
    )
    (payload / "owned-files.json").write_text(json.dumps(owned), encoding="utf-8")
    manifest = output / "payload.nsh"
    files = sorted(p for p in payload.rglob("*") if p.is_file())
    folders = sorted(
        (p for p in payload.rglob("*") if p.is_dir()),
        key=lambda p: (-len(p.parts), str(p)),
    )
    if any(any(char in str(p.relative_to(payload)) for char in '$"\n\r') for p in files + folders):
        raise ValueError("Payload contains an unsupported filename.")
    lines = ["!macro RemovePayload Base"]
    lines += [f'  Delete "${{Base}}\\{p.relative_to(payload)}"' for p in files]
    lines += [f'  RMDir "${{Base}}\\{p.relative_to(payload)}"' for p in folders]
    lines += ['  RMDir "${Base}"', "!macroend"]
    manifest.write_text("\n".join(lines) + "\n", encoding="utf-8")
    installer = output / f"AKB-{version}-win-x64.exe"
    definitions = {
        "VERSION": version,
        "WINDOWS_VERSION": version + ".0",
        "OUTPUT": installer,
        "PAYLOAD": payload,
        "MANIFEST": manifest,
        "ICON": payload / "akb-icon.ico",
        "PRODUCT": args.product,
    }
    if args.stage_only:
        print(f"Staged {version} payload: {payload}")
        return
    check([args.makensis, "/V2", *(f"/D{k}={v}" for k, v in definitions.items()), HERE / "akb.nsi"])
    provenance = {
        "installer": installer.name,
        "size_bytes": installer.stat().st_size,
        "sha256": digest(installer),
        "python_sha256": digest(args.python),
        "source_wheel_sha256": digest(args.wheel),
        "wheels": {p.name: digest(p) for p in sorted(args.wheelhouse.glob("*.whl"))},
    }
    (output / "build.json").write_text(json.dumps(provenance, indent=2) + "\n", encoding="utf-8")
    print(f"{installer}: {provenance['size_bytes']:,} bytes")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--nuget-packages", type=Path, default=Path.home() / ".nuget/packages")
    for option in ("python", "wheel", "wheelhouse", "gui", "output"):
        parser.add_argument(f"--{option}", type=Path, required=True)
    parser.add_argument("--makensis", type=Path)
    parser.add_argument(
        "--stage-only", action="store_true", help="Prepare inputs for a cross-compiler"
    )
    parser.add_argument(
        "--product", default="AKB", help="Use a unique name for a disposable test install"
    )
    args = parser.parse_args()
    if not re.fullmatch(r"[A-Za-z0-9 -]{1,60}", args.product):
        parser.error("Use a simple Windows product name.")
    if not args.stage_only and args.makensis is None:
        parser.error("Pass --makensis or --stage-only.")
    build(args)


if __name__ == "__main__":
    main()
