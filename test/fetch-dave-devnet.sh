#!/bin/sh
# fetch-dave-devnet.sh DIR: downloads the anvil state of the Dave release crisium/dependencies.lock pins
# into DIR (state.json and deployments/31337/), for the tests. Needs the gh CLI. Prints the release tag.
set -eu
dir=${1:?usage: fetch-dave-devnet.sh DIR}
here=$(cd "$(dirname "$0")/.." && pwd)
tag=$(sed -n 's/^DAVE_TAG?=//p' "$here/crisium/dependencies.lock")
[ -n "$tag" ] || { echo "crisium/dependencies.lock names no DAVE_TAG (is the submodule checked out?)" >&2; exit 1; }
mkdir -p "$dir/download"
gh release download "$tag" --repo cartesi/dave --pattern 'cartesi-rollups-prt-*-anvil-*.tar.gz' \
    --dir "$dir/download" --clobber
tar -xzf "$dir"/download/cartesi-rollups-prt-*-anvil-*.tar.gz -C "$dir"
rm -rf "$dir/download"
[ -f "$dir/state.json" ] && [ -f "$dir/deployments/31337/DaveAppFactory.txt" ] \
    || { echo "the archive of $tag has no state.json or no DaveAppFactory address" >&2; exit 1; }
echo "$tag"
