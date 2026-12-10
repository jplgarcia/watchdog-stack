#!/usr/bin/env bash
# e2e-test.sh IMAGE DEVNET_DIR: runs the image as a sentinel against a local anvil and checks what it does.
#   IMAGE: the watchdog-stack image to test.
#   DEVNET_DIR: the anvil state of the Dave release crisium pins (test/fetch-dave-devnet.sh DIR).
# Needs docker, anvil and cast (foundry), python3 and openssl. No validator and no node run: the sentinel is
# alone with the chain, which is what it is for.
#   1. builds crisium's fixture application (crisium/tests/fixture) and stores its template, in the image;
#   2. deploys an application for that template through the DaveAppFactory, and serves the template;
#   3. the sentinel starts: preflight, epoch-0 checkpoint from the template, healthy;
#   4. three inputs are processed in epoch 1;
#   5. a restart resumes: the template is not downloaded again and the inputs are still there;
#   6. nobody joins epoch 0's tournament: unjoined_claim reaches alerts.jsonl through the handler;
#   7. a second application names another template hash: the sentinel stops and says so.
set -euo pipefail
IMAGE=${1:?usage: e2e-test.sh IMAGE DEVNET_DIR}
DEVNET=$(cd "${2:?usage: e2e-test.sh IMAGE DEVNET_DIR}" && pwd)
H=$(cd "$(dirname "$0")/.." && pwd)
T=$(mktemp -d); A=${ANVIL_PORT:-48945}; W=${WWW_PORT:-48946}
NAME=watchdog-stack-e2e-$$
RPC=http://127.0.0.1:$A
cleanup() {
    docker rm -f "$NAME" "$NAME-wrong" >/dev/null 2>&1 || true
    # shellcheck disable=SC2046 # the job list is a list
    kill $(jobs -p) 2>/dev/null || true
    rm -rf "$T"
}
trap cleanup EXIT
fail() { echo "FAIL: $*" >&2; docker logs "$NAME" 2>&1 | tail -40 >&2 || true; exit 1; }
# logs_have CONTAINER TEXT: the container's log has the text. grep reads the whole log: with -q it would
# stop at the first match and, under pipefail, fail the pipeline when docker is still writing.
logs_have() { docker logs "$1" 2>&1 | grep -F -- "$2" >/dev/null; }
# wait_for SECONDS COMMAND...: runs the command once a second until it succeeds.
wait_for() {
    local n=$1; shift
    until "$@" >/dev/null 2>&1; do
        n=$((n - 1)); [ "$n" -gt 0 ] || return 1
        sleep 1
    done
}

echo "== fixture template"
mkdir -p "$T/fixture" "$T/www"
docker run --rm -u root --entrypoint bash -e OWNER="$(id -u):$(id -g)" \
    -v "$H/crisium:/crisium:ro" -v "$T/fixture:/out" "$IMAGE" -c '
set -euo pipefail
apt-get update -qq >/dev/null
apt-get install -y -qq --no-install-recommends gcc-riscv64-unknown-elf make >/dev/null 2>&1
cp -r /crisium /work && cd /work
make -s fixture-app-data fixture-app-compile FIXTURE_APP_DIR=/work/build/fixture FIXTURE_APP=/work/build/fixture/app.bin
cd /out
cartesi-machine --no-init-splash --ram-image=/work/build/fixture/app.bin --ram-length=1Mi --no-bootargs \
    --no-root-flash-drive --assert-rolling-template --final-hash --store=template >/dev/null 2>&1
lua5.4 -e "local c = require(\"cartesi\"); local m <close> = c.machine(\"template\"); print(c.tohex(m:get_root_hash()))" > template.hash
chown -R "$OWNER" /out
'
TEMPLATE_HASH=$(cat "$T/fixture/template.hash")
tar -czf "$T/www/app.tar.gz" -C "$T/fixture" template
SHA=$(python3 -c 'import hashlib,sys; print(hashlib.sha256(open(sys.argv[1],"rb").read()).hexdigest())' "$T/www/app.tar.gz")
echo "template $TEMPLATE_HASH"

echo "== chain and application"
anvil --host 0.0.0.0 --port "$A" --chain-id 31337 --block-time 1 --slots-in-an-epoch 1 --silent \
    --load-state "$DEVNET/state.json" &
wait_for 60 cast block-number -r "$RPC" || fail "anvil did not start"
python3 -m http.server "$W" --bind 0.0.0.0 --directory "$T/www" > "$T/www.log" 2>&1 &
MN="test test test test test test test test test test test junk"
KEY=$(cast wallet private-key "$MN" 0)
USER_KEY=$(cast wallet private-key "$MN" 1)
FACTORY=$(cat "$DEVNET/deployments/31337/DaveAppFactory.txt")
INPUT_BOX=$(cat "$DEVNET/deployments/31337/InputBox.txt")
SIG="(bytes32,uint256,address,address[],(address,uint8,uint8,uint64,address),bytes32)"
ZERO=0x0000000000000000000000000000000000000000
# deploy TEMPLATE_HASH: deploys an application with a 20-block staging period and prints its address.
deploy() {
    local args=("$1" 20 "$ZERO" "[]" "($ZERO,0,0,0,$ZERO)" "0x$(openssl rand -hex 32)")
    cast call -r "$RPC" "$FACTORY" "calculateDaveAppAddress$SIG(address,address)" "${args[@]}" | sed -n 1p
    cast send -r "$RPC" --private-key "$KEY" "$FACTORY" "newDaveApp$SIG" "${args[@]}" >/dev/null
}
APP=$(deploy "$TEMPLATE_HASH")
echo "application $APP"
# sentinel NAME APPLICATION: starts the image as a sentinel for the application.
sentinel() {
    docker run -d --name "$1" --add-host host.docker.internal:host-gateway \
        -e RPC_URL="http://host.docker.internal:$A" -e APPLICATION="$2" \
        -e TEMPLATE_URL="http://host.docker.internal:$W/app.tar.gz" -e TEMPLATE_SHA256="$SHA" \
        -e LABEL=e2e -e WARNING_BLOCKS=5 -e STATUS_MAX_AGE=60 "$IMAGE" >/dev/null
}

echo "== start"
sentinel "$NAME" "$APP"
wait_for 120 logs_have "$NAME" "starting crisium" || fail "crisium did not start"
logs_have "$NAME" "preflight ok: application $(echo "$APP" | tr 'A-F' 'a-f'), template $TEMPLATE_HASH" \
    || fail "the preflight did not report the application and its template"
wait_for 120 docker exec "$NAME" test -d /data/checkpoints/epoch-0 || fail "no epoch-0 checkpoint"
wait_for 120 docker exec "$NAME" /opt/watchdog-stack/sentinel/healthcheck.sh || fail "the healthcheck is not healthy"
echo "ok: started, epoch-0 checkpoint stored, healthy"

echo "== inputs"
for payload in '6*2^1024 + 3*2^512' 'invalid input' '2^2048'; do
    cast send -r "$RPC" --private-key "$USER_KEY" "$INPUT_BOX" 'addInput(address,bytes)(bytes32)' "$APP" \
        "0x$(printf '%s\n' "$payload" | od -An -tx1 | tr -d ' \n')" >/dev/null
done
three_inputs() {
    docker exec "$NAME" cat /data/status.json \
        | python3 -c 'import json,sys; sys.exit(0 if json.load(sys.stdin)["epochs"]["1"]["inputs"] == 3 else 1)'
}
wait_for 180 three_inputs || fail "epoch 1 does not show three inputs"
echo "ok: three inputs processed in epoch 1"

echo "== restart"
docker restart "$NAME" >/dev/null
# count_logs TEXT: how many log lines have the text.
count_logs() { docker logs "$NAME" 2>&1 | grep -cF -- "$1" || true; }
restarted() { [ "$(count_logs "starting crisium")" -ge 2 ]; }
wait_for 120 restarted || fail "crisium did not start again after the restart"
[ "$(count_logs "downloading the template")" = 1 ] || fail "the template was downloaded again after the restart"
wait_for 120 three_inputs || fail "epoch 1 lost its inputs across the restart"
wait_for 120 docker exec "$NAME" /opt/watchdog-stack/sentinel/healthcheck.sh || fail "not healthy after the restart"
echo "ok: resumed after a restart, with the same template and inputs"

echo "== nobody joins"
alarm() { docker exec "$NAME" grep -q '"kind":"unjoined_claim"' /data/alerts.jsonl; }
rounds=0
until alarm 2>/dev/null; do
    rounds=$((rounds + 1)); [ "$rounds" -le 40 ] || fail "no unjoined_claim after $((rounds * 100)) mined blocks"
    cast rpc -r "$RPC" anvil_mine 0x64 >/dev/null
    sleep 5
done
docker exec "$NAME" grep '"kind":"unjoined_claim"' /data/alerts.jsonl \
    | python3 -c 'import json,sys; a=json.loads(sys.stdin.read().splitlines()[0]); assert a["severity"] and a["source"] == "crisium sentinel (e2e)", a'
echo "ok: unjoined_claim at block $(cast block-number -r "$RPC")"
[ "$(docker inspect -f '{{.State.Status}}' "$NAME")" = running ] || fail "the sentinel is not running at the end"

echo "== another template"
WRONG=$(deploy "0x$(printf '11%.0s' {1..32})")
sentinel "$NAME-wrong" "$WRONG"
stopped() { [ "$(docker inspect -f '{{.State.Status}}' "$NAME-wrong")" = exited ]; }
wait_for 120 stopped || { docker logs "$NAME-wrong" 2>&1 | tail -20 >&2; fail "the sentinel kept running with a template that is not the application's"; }
logs_have "$NAME-wrong" "is not this application's template" \
    || { docker logs "$NAME-wrong" 2>&1 | tail -20 >&2; fail "the stop does not name the template"; }
[ "$(docker inspect -f '{{.State.ExitCode}}' "$NAME-wrong")" != 0 ] || fail "exit code 0 on a wrong template"
echo "ok: stopped on a template that is not the application's"
echo "all ok"
