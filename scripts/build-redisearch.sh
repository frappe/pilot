#!/usr/bin/env bash
set -euo pipefail

if [ $# -ne 2 ]; then
    echo "usage: $0 <RediSearch tag> <output dir>" >&2
    exit 2
fi

version=$1
mkdir -p "$2"
out_dir=$(realpath "$2")
arch=$(uname -m)
source_dir=$(mktemp -d)

git clone --quiet --recursive --depth 1 --branch "$version" https://github.com/RediSearch/RediSearch.git "$source_dir"
(cd "$source_dir/.install" && ./install_script.sh)
# install_rust.sh adds cargo to the profile; this shell started before it existed.
export PATH="$HOME/.cargo/bin:$PATH"
make -C "$source_dir" build

module=$(find "$source_dir/bin" -path "*-release/search/redisearch.so" | head -n 1)
if [ -z "$module" ]; then
    echo "error: the build made no redisearch.so" >&2
    exit 1
fi

name="redisearch-$version-linux-$arch.so"
cp "$module" "$out_dir/$name"
(cd "$out_dir" && sha256sum "$name" > "$name.sha256")
echo "built $out_dir/$name"
