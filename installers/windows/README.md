# Build the Windows installer

The Windows x64 installer bundles the AKB wheel, embedded Python, and the self-contained AKB Setup application. It installs per user and leaves the configuration, credentials, workspace, and vault in place on uninstall. Use a disposable Windows account or VM to test installation and upgrades.

Prepare a Windows x64 Python 3.13 embeddable ZIP and a local wheelhouse for that interpreter. Include the AKB wheel and wheels for the `onboarding`, `mcp`, and `telegram` extras. Verify the input versions and checksums before building.

```powershell
dotnet publish installers/windows/AKB.Setup -c Release -r win-x64 --self-contained true -o path/to/staging/gui
python installers/windows/build.py --python path/to/python-embed.zip --wheel path/to/akb.whl --wheelhouse path/to/wheels --gui path/to/staging/gui --makensis path/to/makensis.exe --output path/to/new/output
```

Use a new output directory. The build checks that bundled Python can import the required packages and that the WPF output includes its runtime. It records the installer size, digest, and input wheel digests in `build.json`. For a cross-compiler, use `--stage-only` and compile `akb.nsi` with the generated `payload.nsh`, the staged payload directory, and the equivalent NSIS definitions.

The Start Menu entry **AKB Setup** opens first-time setup or edits the saved configuration. **Open configuration…** selects another existing file. The **AKB Tray** entry starts the separately installed tray utility. Keep the installation folder available if a browser has loaded the unpacked extension from it.

The build copies the project license, third-party notices and matching .NET runtime pack licenses. Pass --nuget-packages if the runtime packs are outside the default NuGet cache. Keep upstream wheel notices intact. Release installers are unsigned. Verify the final payload and publish its SHA-256 digest.
