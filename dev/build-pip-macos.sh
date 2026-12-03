#!/bin/bash
# Compile v1.12 with its archival arm64 Qt 5 SDK, then package it with the
# unchanged official v1.12 arm64 runtime. No installation into /Applications.
set -euo pipefail
export PATH="/opt/homebrew/bin:$PATH"
repo="$(cd "$(dirname "$0")/.." && pwd)"
stage="$(mkdir -p "$1" && cd "$1" && pwd)"
work="$stage/work"
mkdir -p "$work" "$stage/dist"
cd "$work"
bottle=a6dd01b7ec7947a57746cdd2312d73f1212373e2135b7fe85732f8f2d751f6e3
python3 - "$bottle" <<'PY'
import hashlib, json, os, shutil, sys, urllib.request
digest = sys.argv[1]
registry = "https://ghcr.io"
name = "homebrew/core/qt/5"
if not os.path.exists("qt5.tar.gz"):
    with urllib.request.urlopen(f"{registry}/token?scope=repository:{name}:pull", timeout=30) as f:
        token = json.load(f)["token"]
    request = urllib.request.Request(f"{registry}/v2/{name}/blobs/sha256:{digest}",
                                     headers={"Authorization": f"Bearer {token}"})
    with urllib.request.urlopen(request, timeout=60) as f, open("qt5.part", "wb") as target:
        shutil.copyfileobj(f, target)
    os.replace("qt5.part", "qt5.tar.gz")
with open("qt5.tar.gz", "rb") as f:
    h = hashlib.sha256()
    for chunk in iter(lambda: f.read(1024 * 1024), b""):
        h.update(chunk)
    if h.hexdigest() != digest:
        raise SystemExit("Qt SDK checksum mismatch")
PY
qt="$work/qt@5/5.15.16"
if [[ ! -x "$qt/bin/moc" ]]; then
    tar -xzf qt5.tar.gz
fi
printf '[Paths]\nPrefix=..\n' > "$qt/bin/qt.conf"
if [[ ! -f stable.dmg ]]; then
    curl -fL --retry 2 -o stable.part \
      https://github.com/jellyfin/jellyfin-desktop/releases/download/v1.12.0/JellyfinMediaPlayer-1.12.0-AppleSilicon.dmg
    mv stable.part stable.dmg
fi
mkdir -p "$work/mount"
hdiutil attach stable.dmg -readonly -nobrowse -mountpoint "$work/mount"
trap 'hdiutil detach "$work/mount"' EXIT
base="$work/mount/Jellyfin Media Player.app"
runtime="$base/Contents/Frameworks"
test -f "$runtime/libmpv.2.dylib"
test -f "$runtime/libSDL2-2.0.0.dylib"
if [[ ! -d mpv-0.39.0 ]]; then
    curl -fL --retry 2 https://github.com/mpv-player/mpv/archive/refs/tags/v0.39.0.tar.gz | tar -xz
fi
if [[ ! -d SDL-release-2.32.2 ]]; then
    curl -fL --retry 2 https://github.com/libsdl-org/SDL/archive/refs/tags/release-2.32.2.tar.gz | tar -xz
fi
test -f "$work/mpv-0.39.0/include/mpv/client.h"
cmake -S "$repo" -B "$work/build" \
    -DCMAKE_POLICY_VERSION_MINIMUM=3.5 -DCMAKE_BUILD_TYPE=Release \
    -DCMAKE_OSX_ARCHITECTURES=arm64 -DCMAKE_OSX_DEPLOYMENT_TARGET=12.0 \
    -DCMAKE_EXE_LINKER_FLAGS="-Wl,-headerpad_max_install_names" \
    -DQTROOT="$qt" -DCMAKE_PREFIX_PATH="$qt" \
    -DMPV_INCLUDE_DIR="$work/mpv-0.39.0/include" -DMPV_LIBRARY_mpv="$runtime/libmpv.2.dylib" \
    -DSDL2_INCLUDE_DIR="$work/SDL-release-2.32.2/include" -DSDL2_LIBRARY="$runtime/libSDL2-2.0.0.dylib"
cmake --build "$work/build" --parallel 3
built="$(find "$work/build" -path '*/Contents/MacOS/Jellyfin Media Player' -type f -print | head -n 1)"
test -n "$built"
folder="$work/image"
app="$folder/Jellyfin Media Player.app"
mkdir -p "$folder"
ditto "$base" "$app"
test -L "$folder/Applications" || ln -s /Applications "$folder/Applications"
exe="$app/Contents/MacOS/Jellyfin Media Player"
cp "$built" "$exe"
extension="$app/Contents/Resources/web-client/extension"
test -f "$extension/nativeshell.js"
cp "$repo/native/nativeshell.js" "$repo/native/mpvVideoPlayer.js" "$extension/"
cmp "$repo/native/mpvVideoPlayer.js" "$extension/mpvVideoPlayer.js"
python3 - "$exe" "$app/Contents/Frameworks" "$work" <<'PY'
import pathlib, re, subprocess, sys
exe, bundle, work = sys.argv[1:]
def run(*cmd): return subprocess.check_output(cmd, text=True)
def change(*args): subprocess.run(["install_name_tool",*args,exe],check=True)
for path in run("otool","-L",exe).splitlines()[1:]:
    path = path.strip().split(" (compatibility version",1)[0]
    if path.startswith(("/System/Library/","/usr/lib/")):
        continue
    framework = re.search(r'(Qt[^/]+\.framework/.*)$',path)
    name = framework[1] if framework else path.rsplit("/",1)[-1]
    if not (pathlib.Path(bundle)/name).is_file():
        raise SystemExit(f"unbundled dependency: {path}")
    patched = "@executable_path/../Frameworks/"+name
    if patched != path:
        change("-change",path,patched)
for path in re.findall(r'cmd LC_RPATH\s+cmdsize \d+\s+path (.*?) \(offset',run("otool","-l",exe)):
    if path.startswith(work):
        change("-delete_rpath",path)
PY
codesign --force --deep --sign - "$app"
codesign --verify --deep --strict "$app"
lipo -archs "$exe" | grep -x arm64
dmg="$stage/dist/JellyfinMediaPlayer-1.12.0-PiP-AppleSilicon.dmg"
hdiutil create -ov -format UDZO -volname 'Jellyfin Media Player 1.12.0 PiP' -srcfolder "$folder" "$dmg"
hdiutil verify "$dmg"
shasum -a 256 "$dmg"
echo STABLE_MAC_ARM64_PACKAGED
