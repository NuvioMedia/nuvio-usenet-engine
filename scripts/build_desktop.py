#!/usr/bin/env python3
"""Build the desktop sidecar for one platform, with RapidYenc built from source.

Each target is built on its own operating system, because RapidYenc is C++
compiled by that platform's compiler. Writes build/desktop/nuvio-usenet-<target>
(.exe on Windows) and a SHA-256 file next to it, then checks what the binary
links: a desktop app ships it alone, so it may only need system libraries.
"""

import argparse
import hashlib
import json
import os
from pathlib import Path
import platform
import re
import shutil
import subprocess

from check_prebuilts import ROOT, source_digest

# The oldest macOS that Nuvio Desktop and Go 1.27 run on.
MACOS_MINIMUM = "12.0"

# target: (GOOS, GOARCH, RapidYenc TARGET_ARCH, archive named in third_party/rapidyenc/cgo.go)
TARGETS = {
    "windows-x64": ("windows", "amd64", "x86_64", "librapidyenc_windows_amd64.a"),
    "linux-x64": ("linux", "amd64", "x86_64", "librapidyenc_linux_amd64.a"),
    "macos-arm64": ("darwin", "arm64", "arm64", "librapidyenc_darwin.a"),
    "macos-x64": ("darwin", "amd64", "x86_64", "librapidyenc_darwin.a"),
}
HOSTS = {"Windows": "windows", "Linux": "linux", "Darwin": "darwin"}

# MinGW runtime libraries that a user's Windows does not have.
MINGW_RUNTIME = re.compile(r"(?i)^lib(stdc\+\+|gcc|winpthread)")


def build_rapidyenc(cmake, goos, arch, work):
    command = [cmake, "-S", str(ROOT / "third_party" / "rapidyenc-native"), "-B", str(work),
               "-DCMAKE_BUILD_TYPE=Release", "-DCMAKE_POLICY_VERSION_MINIMUM=3.5", f"-DTARGET_ARCH={arch}",
               "-DDISABLE_SHARED=ON", "-DDISABLE_TOOL=ON", "-DDISABLE_CRC=ON"]
    if shutil.which("ninja"):
        command += ["-G", "Ninja"]
    elif goos == "windows":
        command += ["-G", "MinGW Makefiles"]
    if goos == "windows":
        # cgo links with MinGW, so RapidYenc must not be built by MSVC.
        command += ["-DCMAKE_C_COMPILER=gcc", "-DCMAKE_CXX_COMPILER=g++"]
    if goos == "darwin":
        command += [f"-DCMAKE_OSX_ARCHITECTURES={arch}", f"-DCMAKE_OSX_DEPLOYMENT_TARGET={MACOS_MINIMUM}"]
    subprocess.run(command, check=True)
    subprocess.run([cmake, "--build", str(work), "--target", "rapidyenc_static", "-j", "4"], check=True)
    return work / "rapidyenc_static" / "librapidyenc.a"


def cgo_overlay(archive_name, archive, work):
    """Return a go build overlay that links [archive] in place of the vendored one.

    The vendored wrapper links prebuilt upstream archives. Release builds link
    the RapidYenc they just compiled instead, without changing tracked files.
    """
    source = ROOT / "third_party" / "rapidyenc" / "cgo.go"
    text = source.read_text()
    vendored = "${SRCDIR}/" + archive_name
    if text.count(vendored) != 1:
        raise RuntimeError(f"{source} no longer links {vendored} once; review the desktop build")
    replaced = work / "cgo.go"
    replaced.write_text(text.replace(vendored, archive.resolve().as_posix()))
    overlay = work / "overlay.json"
    overlay.write_text(json.dumps({"Replace": {str(source): str(replaced)}}))
    return overlay


def tool_output(command):
    return subprocess.run(command, check=True, capture_output=True, text=True).stdout


def check_linkage(goos, binary):
    """Print what [binary] loads and reject libraries a user's system lacks."""
    if goos == "windows":
        imports = re.findall(r"DLL Name: (\S+)", tool_output(["objdump", "-p", str(binary)]))
        print("Imports:", ", ".join(sorted(set(imports), key=str.lower)))
        bundled = [name for name in imports if MINGW_RUNTIME.match(name)]
        if bundled:
            raise RuntimeError(f"Links MinGW runtime DLLs a user's Windows lacks: {', '.join(bundled)}")
    elif goos == "linux":
        needed = re.findall(r"NEEDED\s+(\S+)", tool_output(["objdump", "-p", str(binary)]))
        print("Needs:", ", ".join(needed))
        symbols = tool_output(["objdump", "-T", str(binary)])
        for library in ("GLIBC", "GLIBCXX"):
            versions = set(re.findall(rf"\b{library}_([0-9.]+)\b", symbols))
            if versions:
                newest = max(versions, key=lambda v: tuple(int(part) for part in v.split(".")))
                print(f"Newest {library} symbol version: {newest}")
    else:
        libraries = [line.split()[0] for line in tool_output(["otool", "-L", str(binary)]).splitlines()[1:]]
        print("Links:", ", ".join(libraries))
        foreign = [path for path in libraries if not path.startswith(("/usr/lib/", "/System/"))]
        if foreign:
            raise RuntimeError(f"Links libraries outside the system: {', '.join(foreign)}")
        minimums = re.findall(r"^\s*minos\s+(\S+)", tool_output(["otool", "-l", str(binary)]), re.M)
        print("Minimum macOS:", ", ".join(minimums))
        if any(minimum != MACOS_MINIMUM for minimum in minimums):
            raise RuntimeError(f"Expected minimum macOS {MACOS_MINIMUM}, found {', '.join(minimums)}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--target", required=True, choices=sorted(TARGETS))
    parser.add_argument("--go", default="go")
    parser.add_argument("--cmake", default="cmake")
    args = parser.parse_args()
    goos, goarch, arch, archive_name = TARGETS[args.target]
    host = HOSTS.get(platform.system())
    if host != goos:
        raise SystemExit(f"Build {args.target} on {goos}: RapidYenc needs that platform's C++ compiler")

    before = source_digest()
    out = ROOT / "build" / "desktop"
    work = out / args.target
    shutil.rmtree(work, ignore_errors=True)
    work.mkdir(parents=True)
    archive = build_rapidyenc(args.cmake, goos, arch, work / "rapidyenc")
    overlay = cgo_overlay(archive_name, archive, work)

    env = dict(os.environ, GOOS=goos, GOARCH=goarch, CGO_ENABLED="1", GOTOOLCHAIN="local")
    if goos == "darwin":
        minimum = f"-mmacosx-version-min={MACOS_MINIMUM}"
        env.update(MACOSX_DEPLOYMENT_TARGET=MACOS_MINIMUM, CGO_CFLAGS=f"-O2 {minimum}", CGO_LDFLAGS=f"-O2 {minimum}")
    binary = out / ("nuvio-usenet-" + args.target + (".exe" if goos == "windows" else ""))
    subprocess.run([args.go, "build", "-trimpath", "-buildvcs=false", f"-overlay={overlay}",
                    "-ldflags=-s -w -buildid=", "-o", str(binary), "./cmd/nuvio-usenet"],
                   cwd=ROOT, env=env, check=True)
    if before != source_digest():
        raise RuntimeError("Usenet source changed during the build; discard this binary")

    check_linkage(goos, binary)
    digest = hashlib.sha256(binary.read_bytes()).hexdigest()
    Path(f"{binary}.sha256").write_text(f"{digest}  {binary.name}\n")
    print(f"{binary.name}: {binary.stat().st_size} bytes, SHA-256 {digest}, source {before[:16]}")


if __name__ == "__main__":
    main()
