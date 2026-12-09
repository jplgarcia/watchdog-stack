#!/bin/sh
# build-image.sh TAG [VERSION]: builds the image as TAG, for this machine's architecture, with the crisium
# submodule's commit and this repository's version (default dev) recorded in it.
set -eu
tag=${1:?usage: build-image.sh TAG [VERSION]}
version=${2:-dev}
here=$(cd "$(dirname "$0")/.." && pwd)
commit=$(git -C "$here/crisium" rev-parse HEAD) \
    || { echo "the crisium submodule is not checked out (git submodule update --init)" >&2; exit 1; }
docker build \
    --build-arg CRISIUM_COMMIT="$commit" \
    --build-arg WATCHDOG_STACK_VERSION="$version" \
    --label org.opencontainers.image.source=https://github.com/jplgarcia/watchdog-stack \
    --label org.opencontainers.image.version="$version" \
    --label org.opencontainers.image.revision="$(git -C "$here" rev-parse HEAD)" \
    --label org.opencontainers.image.description="watchdog-stack $version: crisium $commit as a PRT sentinel, with its alert handler" \
    -t "$tag" "$here"
# What the image says it carries, and that crisium and the handler load in it.
docker run --rm --entrypoint sh "$tag" -c '
set -eu
cat /usr/share/watchdog-stack/versions
echo "CRISIUM_COMMIT=$CRISIUM_COMMIT"
echo "WATCHDOG_STACK_VERSION=$WATCHDOG_STACK_VERSION"
crisium --version | head -n 1
lua5.4 -e "require(\"crisium_alerts\")"
[ "$(id -un)" = sentinel ]
'
