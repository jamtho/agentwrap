#!/usr/bin/env bash
# Build the matching coordinator only. The standalone Codex CLI still supplies each worker.
set -euo pipefail
umask 077
here=$(cd "$(dirname "$0")" && pwd)
build=$(mktemp -d)
trap 'rm -rf -- "$build"' EXIT
version=0.172.0
tag="agentwrap-codex-attachment-builder:$version"
dest="$HOME/.local/lib/agentwrap/codex-$version"
if [[ $(uname -sm) != "Linux x86_64" ]]; then
    echo "This build recipe targets Linux x86_64." >&2
    exit 1
fi
curl --fail --location --retry 3 "https://codeload.github.com/openai/codex/tar.gz/refs/tags/rust-v$version" --output "$build/source.tgz"
(cd "$build" && sha256sum --check <<<"8a4a4bd174f87394ed7a63c8fe1bf8207d9d691468e465fe56e418018ecc5549  source.tgz")
mkdir "$build/src"
tar -xzf "$build/source.tgz" --strip-components=1 -C "$build/src"
patch -d "$build/src" -p1 < "$here/app-server.patch"
cp "$here/attachments.rs" "$build/src/codex-rs/app-server/src/"
# The release tag sets the workspace version, but its lockfile still uses 0.0.0
# for workspace crates. Keep third-party registry and git dependencies pinned.
python3 - "$build/src/codex-rs/Cargo.lock" <<'PY'
from pathlib import Path
import re
import sys
lock = Path(sys.argv[1])
blocks = re.split(r"(?=\[\[package\]\])", lock.read_text())
lock.write_text("".join(
    block.replace('version = "0.0.0"\n', 'version = "0.172.0"\n', 1)
    if block.startswith("[[package]]") and "\nsource = " not in block else block
    for block in blocks
))
PY
(cd "$build/src/codex-rs" && sha256sum --check <<<"0c017d96dae581ea09834ddbda7c572dd48e771cf86e9f87f8b3bcb4ab16f686  Cargo.lock")
docker build --tag "$tag" --file - "$here" < "$here/Dockerfile"
docker run --rm --user "$(id -u):$(id -g)" --mount "type=bind,src=$build,dst=/build" \
    -e HOME=/tmp -e CARGO_HOME=/build/cache -e CARGO_TARGET_DIR=/build/target -e CARGO_INCREMENTAL=0 \
    -e PROTOC=/usr/bin/protoc -e RUSTUP_TOOLCHAIN=1.99.1 \
    -e 'CARGO_TARGET_X86_64_UNKNOWN_LINUX_GNU_RUSTFLAGS=-C link-arg=-fuse-ld=lld' \
    --workdir /build/src/codex-rs "$tag" cargo build --locked --profile dev-small \
    --jobs "${CARGO_BUILD_JOBS:-4}" -p codex-app-server --bin codex-app-server
mkdir -p "$dest"
temp_binary=$(mktemp "$dest/.app-server.XXXXXXXX")
install -m 755 "$build/target/dev-small/codex-app-server" "$temp_binary"
mv -T "$temp_binary" "$dest/codex-app-server"
