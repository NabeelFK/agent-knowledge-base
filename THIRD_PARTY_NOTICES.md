# AKB v0.1.0 third-party notices

AKB code and original artwork are distributed under the MIT License in LICENSE. The terms below apply separately to third-party material. The browser package contains the AKB extension and icons. The framework-dependent HiveMind module requires HiveMind and its Windows runtime. Neither package includes the host application.

## Windows installer

The per-user installation folder contains a payload directory with LICENSE, this file and the notices listed below. The default location is %LOCALAPPDATA%/Programs/AKB/payload.

- CPython 3.13 and the standard library are distributed by the Python Software Foundation. See runtime/LICENSE.txt for the PSF license, Python's historical licenses, libffi and other component notices. SQLite is in the public domain.
- OpenSSL is copyright The OpenSSL Project Authors and distributed under Apache License 2.0. See the Apache license in runtime/LICENSE.txt and the cryptography distribution. [OpenSSL acknowledgements](https://www.openssl.org/).
- The .NET and WPF runtime packs are copyright .NET Foundation and Contributors. See the microsoft.netcore.app.runtime.win-x64 and microsoft.windowsdesktop.app.runtime.win-x64 license files beside this notice, including the .NET third-party notices. Microsoft Visual C++ runtime components accompanying official runtime distributions retain their separate terms.
- The [NSIS installer](https://nsis.sourceforge.io/License) uses zlib compression. NSIS and its contributors retain copyright under the zlib/libpng license.

## Python packages

The Windows bundle retains upstream copyright, license and disclaimer files in runtime/Lib/site-packages, generally under each distribution's .dist-info/licenses directory, including files named COPYING. Refer to those texts for exact terms. The wheel and source release declare optional dependencies separately.

- MIT and MIT-0 families include annotated-types, anyio, attrs, cffi, h11, jsonschema, jsonschema-specifications, mcp, mcp-types, pydantic, pydantic_core, PyJWT, referencing, rpds-py, truststore, typing-inspection and wcwidth.
- BSD-family packages include click, httpcore2, httpx2, idna, prompt_toolkit, pycparser, sse-starlette, starlette and uvicorn.
- opentelemetry-api and python-multipart use Apache License 2.0. cryptography offers Apache License 2.0 or BSD-3-Clause. typing_extensions uses PSF-2.0.
- pywin32 includes separate terms for code by Mark Hammond, Greg Stein and other contributors, PythonWin, Scintilla, IDLE, ISAPI and the Microsoft MAPI Stub Library. See the pywin32 distribution's licenses directory. Its adodbapi library by Henrik Ekelund and Vernon Cole is supplied as unmodified Python source under LGPL 2.1 or later. Its source and license are in runtime/Lib/site-packages/adodbapi. You may modify and replace that library under its terms.

## Integrations and assets

[HiveMind](https://hive-mind.us/) was created by Jefferson Kline. Screenshots show the AKB integration running in HiveMind. The host, third-party marks and product names belong to their respective owners. No host license is granted by AKB.

Obsidian, browsers, Telegram, external provider clients, Ollama, model weights, FFmpeg, Whisper, yt-dlp and PaddleOCR are separate products. AKB does not redistribute them in these packages. See the installation guide for optional tools and their upstream projects.
