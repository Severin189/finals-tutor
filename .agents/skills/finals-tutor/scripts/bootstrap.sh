#!/bin/sh
# POSIX assistant entry point for a computer without Python or media readers.
set -eu
umask 077
root=''
pixi=''
install=no
media=no
render=no
while [ "$#" -gt 0 ]; do
    case "$1" in
        --install) install=yes ;;
        --media) media=yes ;;
        --render) render=yes ;;
        --root) shift; root=$1 ;;
        --pixi) shift; pixi=$1 ;;
        *) printf 'Unknown argument: %s\n' "$1" >&2; exit 2 ;;
    esac
    shift
done
os=$(uname -s)
arch=$(uname -m)
if [ -z "$root" ]; then
    if [ -n "${FINALS_TUTOR_CACHE_DIR:-}" ]; then root=$FINALS_TUTOR_CACHE_DIR/tools
    elif [ "$os" = Darwin ]; then root=$HOME/Library/Caches/finals-tutor/tools
    elif [ -n "${XDG_CACHE_HOME:-}" ]; then root=$XDG_CACHE_HOME/finals-tutor/tools
    else root=$HOME/.cache/finals-tutor/tools; fi
fi
case "$root" in /*) ;; *) root=$PWD/$root ;; esac
case "$os-$arch" in
    Darwin-arm64|Darwin-aarch64)
        target=aarch64-apple-darwin; platform=osx-arm64
        digest=ea7b162dc8be92d8d7aa104cf8e4a8f53864535dc4c06f9c00d8ae302012414f ;;
    Darwin-x86_64)
        target=x86_64-apple-darwin; platform=osx-64
        digest=0783094b1e62459077cc4734f967a1e78c6a9bb9591662d92b32d66b889f1bc6 ;;
    Linux-aarch64|Linux-arm64)
        target=aarch64-unknown-linux-musl; platform=linux-aarch64
        digest=48e8d872a91128a0340cab0a3daa0318fc725196a243b1405ce1c3be77b49325 ;;
    Linux-x86_64)
        target=x86_64-unknown-linux-musl; platform=linux-64
        digest=2cc953162d7e5d2023d2063743c7c7a1a1f3230d603e25203943246309803479 ;;
    *) echo 'Unsupported OS/architecture. Use an existing Python 3.10+.' >&2; exit 1 ;;
esac
cached=$root/bin/pixi
project=$root/runtime
manifest=$project/pixi.toml
marker='# finals-tutor private runtime v1'
if [ -e "$manifest" ]; then
    [ "$(head -n 1 "$manifest")" = "$marker" ] || { echo 'Please specify a different --root.' >&2; exit 1; }
    if grep -q '^ffmpeg =' "$manifest"; then media=yes; fi
    if grep -q '^poppler =' "$manifest"; then render=yes; fi
fi
if [ -z "$pixi" ]; then
    if [ -x "$cached" ]; then pixi=$cached; else pixi=$(command -v pixi || :); fi
fi
if [ "$install" != yes ]; then
    printf 'pixi=%s\nmanifest=%s\nmedia=%s\nrender=%s\n' "$pixi" "$manifest" "$media" "$render"
    exit 0
fi
if [ -z "$pixi" ]; then
    mkdir -p "$root/bin"
    work=$(mktemp -d "$root/bin/download.XXXXXXXX")
    trap 'rm -f "$work/pixi.tar.gz" "$work/pixi"; rmdir "$work"' EXIT
    file=$work/pixi.tar.gz
    curl -fLsS --proto '=https' --max-time 180 "https://github.com/prefix-dev/pixi/releases/download/v0.86.0/pixi-$target.tar.gz" -o "$file"
    if command -v sha256sum >/dev/null 2>&1; then actual=$(sha256sum < "$file")
    else actual=$(shasum -a 256 < "$file"); fi
    [ "$(printf '%s' "$actual" | cut -d ' ' -f 1)" = "$digest" ] || { echo 'Pixi checksum mismatch.' >&2; exit 1; }
    tar -xzf "$file" -C "$work" pixi
    chmod 700 "$work/pixi"
    ln "$work/pixi" "$cached"
    pixi=$cached
fi
mkdir -p "$project"
{
    printf '%s\n' "$marker" '[workspace]' 'name = "finals-tutor-tools"' 'channels = ["conda-forge"]'
    printf 'platforms = ["%s"]\n' "$platform"
    printf '%s\n' '[dependencies]' 'python = "3.12.*"' 'pip = "*"'
    if [ "$media" = yes ]; then echo 'ffmpeg = "*"'; fi
    if [ "$render" = yes ]; then echo 'poppler = "*"'; fi
} > "$manifest"
"$pixi" install --manifest-path "$manifest"
"$pixi" run --manifest-path "$manifest" python -I -c 'import sys; print(sys.version.split()[0])'
printf 'pixi=%s\nmanifest=%s\n' "$pixi" "$manifest"
