# crisium as a PRT sentinel, with the anomaly handler in handler/ and the checks that run next to it.
#
# crisium comes from the ./crisium submodule (cartesi/crisium), installed with its own `make install`: the
# crisium command, its Lua modules and the ABIs of Dave's contracts. The machine-emulator release it runs on
# is the one crisium/dependencies.lock pins, installed from the release's Debian package with its SHA-256
# checked. Nothing here repeats those versions: to move to another set, move the submodule.
#
# The application's template is not in the image: the entrypoint downloads it from TEMPLATE_URL and crisium
# checks it against the application's getTemplateHash().
ARG DEBIAN=debian:trixie-slim

# crisium staged under /stage/usr, and the emulator package its lock pins.
FROM ${DEBIAN} AS crisium
ARG TARGETARCH
RUN apt-get update \
    && apt-get install -y --no-install-recommends ca-certificates curl make \
    && rm -rf /var/lib/apt/lists/*
COPY crisium/Makefile crisium/dependencies.lock /src/
COPY crisium/src /src/src
COPY crisium/tools /src/tools
COPY crisium/contracts/dave /src/contracts/dave
WORKDIR /src
RUN set -eu; \
    make install DESTDIR=/stage PREFIX=/usr; \
    lock() { sed -n "s/^$1?=//p" dependencies.lock; }; \
    tag=$(lock MACHINE_EMULATOR_TAG); \
    case "${TARGETARCH}" in \
        amd64) sha=$(lock MACHINE_EMULATOR_DEB_AMD64_SHA256) ;; \
        arm64) sha=$(lock MACHINE_EMULATOR_DEB_ARM64_SHA256) ;; \
        *) echo "unsupported architecture ${TARGETARCH}" >&2; exit 1 ;; esac; \
    [ -n "$tag" ] && [ -n "$sha" ] || { echo "dependencies.lock names no emulator package" >&2; exit 1; }; \
    curl -fsSL -o /machine-emulator.deb \
        "https://github.com/cartesi/machine-emulator/releases/download/${tag}/machine-emulator_${TARGETARCH}.deb"; \
    echo "${sha}  /machine-emulator.deb" | sha256sum -c -; \
    mkdir -p /stage/usr/share/watchdog-stack; \
    printf 'CRISIUM_VERSION=%s\nEMULATOR_VERSION=%s\nDAVE_VERSION=%s\n' \
        "$(make -s version)" "$tag" "$(lock DAVE_TAG)" > /stage/usr/share/watchdog-stack/versions; \
    cat /stage/usr/share/watchdog-stack/versions

FROM ${DEBIAN}
# The commit of the crisium submodule: the build cannot read it from the context, which has no .git.
ARG CRISIUM_COMMIT=unknown
# This repository's release, v1.2.3 in a released image.
ARG WATCHDOG_STACK_VERSION=dev

RUN --mount=type=bind,from=crisium,source=/machine-emulator.deb,target=/tmp/machine-emulator.deb \
    apt-get update \
    && apt-get install -y --no-install-recommends \
        ca-certificates curl tini lua5.4 lua-dkjson lua-socket python3 /tmp/machine-emulator.deb \
    && rm -rf /var/lib/apt/lists/* \
    && cartesi-machine --version | head -1

COPY --from=crisium /stage/usr/ /usr/
COPY handler/crisium_alerts.lua /opt/watchdog-stack/handler/
COPY sentinel/ /opt/watchdog-stack/sentinel/

# The crisium command puts its own modules first in LUA_PATH_5_4 and keeps what is already there, so the
# handler is found by crisium (--anomaly-handler) and by emit.lua alike.
ENV LUA_PATH_5_4="/opt/watchdog-stack/handler/?.lua;/opt/watchdog-stack/sentinel/?.lua;;" \
    CRISIUM_COMMIT=${CRISIUM_COMMIT} \
    WATCHDOG_STACK_VERSION=${WATCHDOG_STACK_VERSION} \
    DATA_DIR=/data

RUN useradd --system --create-home --home-dir /home/sentinel sentinel \
    && mkdir -p /data && chown sentinel:sentinel /data \
    && chmod +x /opt/watchdog-stack/sentinel/entrypoint.sh /opt/watchdog-stack/sentinel/healthcheck.sh \
    && crisium --version
USER sentinel
VOLUME /data
HEALTHCHECK --interval=60s --timeout=10s --start-period=30m --retries=3 CMD ["/opt/watchdog-stack/sentinel/healthcheck.sh"]
ENTRYPOINT ["tini", "--", "/opt/watchdog-stack/sentinel/entrypoint.sh"]
