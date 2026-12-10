# watchdog-stack

A stack of watchdogs for a Cartesi application that settles with PRT on Dave: [crisium](https://github.com/cartesi/crisium)
running as a sentinel, its anomaly handler, and the checks that work outside crisium. You give it an
Ethereum RPC, the application's address and a URL to the application's template.

| Piece | What it does | State |
|---|---|---|
| crisium, as a sentinel | Replays every epoch from the chain, computes the honest claims itself and reports anomalies | Runs today |
| Anomaly handler (`handler/`) | Turns each anomaly into a JSON-lines log entry and an optional Discord or Slack alert | Runs today |
| `chainwatch` | Watches crisium's RPC (head age, a second RPC) and the defenders' balances | Runs today |
| Voucher rules (`voucherwatch`) | Applies an application's rules file to the vouchers a rollups node serves | Runs today, when a rules file is given |
| Node check | Compares a rollups node with the chain and the replay | To be implemented |

What needs the replay or the tournament state belongs in crisium. What needs only the chain, a node or
logs is a service here.

The sentinel signs nothing and needs no key. crisium does not talk to a rollups node or a sling: it reads
only `eth_*` methods from the RPC. That keeps it independent of the validators it watches. The voucher
rules are the one piece that reads a rollups node, and only when you turn them on.

## What it watches

These are crisium's anomalies. The handler adds a severity, the recipients, a summary and a suggested
action to each. On the webhook, each alarm is a colored embed (Discord) or attachment (Slack):
- **guardian** (red): every field, the full hashes and crisium's raw message;
- **operator** (orange) and **warn** (yellow): a compact card with short hashes and the next step;
- **self** (gray): log only, unless `CRISIUM_ALERTS_WEBHOOK_MIN=self`.

| Situation | Anomaly |
|---|---|
| A rival joins with a commitment different from the one crisium computed | `conflicting_claim` |
| A match of the honest commitment is lost | `lost_match` |
| A wrong result is staged (state hash or outputs root differs from the replay) | `staged_tournament_result_mismatch` |
| A sentry votes a different state, or has not voted | `sentry_claim_mismatch`, `sentry_claim_missing` |
| A move the honest side must make is still missing near its window's end, or the window closed | `deadline_near`, `missed_deadline` |
| A move without a window (staging, acceptance, cleanup) is overdue | `stalled_action` |
| The honest claim was never joined | `unjoined_claim` |
| The machine wrote an outputs root that differs from its outputs | `outputs_merkle_root_mismatch` |
| The replay stopped (halt, exception, cycle limit) | `execution_stopped` |
| An oversized output or a delegate-call voucher was emitted | `oversized_output`, `delegate_call_voucher` |

Next to crisium, `sentinel/chainwatch.py` checks what crisium does not, through the same handler (same
log, same webhook). A condition is reported when it starts, again every 10 minutes while it lasts, and
once more (`chainwatch_ok`, log only) when it clears:

| Situation | Anomaly |
|---|---|
| crisium's RPC does not answer two polls in a row | `rpc_unreachable` |
| crisium's RPC answers, but its latest block is older than `RPC_MAX_HEAD_AGE`. With `RPC_URL_2`, the message says whether the second source is ahead (the provider is stuck) or at the same block (the chain stopped) | `rpc_stale` |
| crisium's RPC is more than `RPC_MAX_LAG` blocks behind `RPC_URL_2` | `rpc_behind` |
| A defender's signer (`SIGNER_ADDRESS`, the sling's) holds less than one bond of the current tournament plus gas for `SIGNER_GAS_RESERVE` gas at the current gas price | `signer_low_balance` |

crisium reads a single RPC and trusts it, so a stuck provider silences every anomaly above while the
healthcheck stays green. In sentinel mode crisium sends no transactions and never sees the defenders'
wallets: without this check, a defender out of ETH shows up only as `deadline_near` once its move is late.

### Voucher rules

An application bug that emits a wrong voucher is disputed by no one: every node runs the same code and
computes the same output. `sentinel/voucherwatch.py` checks instead whether each voucher is one the
application is expected to emit. It reads the application's outputs from a rollups node's JSON-RPC
(`cartesi_listOutputs`) and applies a rules file to each new voucher, through the same handler. It runs
when `VOUCHER_RULES` is set, and then needs `NODE_RPC_URL`.

The rules file is TOML ([`rules/vouchers.example.toml`](rules/vouchers.example.toml)). Every section is
optional, and a rule that is not written is not checked:

| Section | Rule |
|---|---|
| `[[destination]]` | With at least one, a voucher to any other address is reported. `selectors` lists the calls allowed at that address, as 4-byte selectors (`"0x"` is an empty payload) |
| `[eth]` | `max_per_voucher` and `max_per_epoch`: the ETH vouchers carry as their value |
| `[[token]]` | `max_per_voucher` and `max_per_epoch` for one ERC-20, in token units: the amounts of the `transfer`, `transferFrom`, `approve` and `increaseAllowance` vouchers sent to it |
| `[delegate_call]` | `targets`: a delegate-call voucher to any other address is reported |

| Situation | Anomaly |
|---|---|
| A voucher breaks a rule. The message names the epoch, the input, the output and the rule | `voucher_rule_broken` |
| The node did not answer two polls in a row, or lists another output where one was already checked. No voucher is checked meanwhile | `voucher_source_failed` |
| The node answers again (log only) | `voucherwatch_ok` |

- **Once per output:** the position is kept in `/data/voucherwatch.json`, so a restart repeats no alarm. The
  first start checks every output the node has. Removing that file checks them all again, for example
  after tightening the rules.
- **Per-epoch limits:** reported once per epoch, on the voucher that crosses the limit.
- **Input numbers:** the node's, counted from the application's first input.
- **Limits, not proof:** a voucher inside the rules can still be wrong, and one outside them can be expected
  if the rules are out of date. A voucher cannot be executed before its epoch is accepted, which is the
  time there is to look at it.
- **It trusts the node:** a node that is behind delays the check, and a node that serves other outputs
  would pass it. Reading the outputs from crisium's replay instead is planned
  ([issue #4](https://github.com/jplgarcia/watchdog-stack/issues/4)).

Not covered here:
- a lying RPC, one that serves wrong data at a fresh head. Use your own node or a provider other than the
  validators', and a second provider in `RPC_URL_2`;
- a rollups node that is behind or computes other hashes ([issue #5](https://github.com/jplgarcia/watchdog-stack/issues/5));
- sequencer state.

## The template

The template is the application's machine as it was deployed: a stored machine (the directory with
`config.json`), stopped at its first yield and waiting for its first input. Its hash is what the
application contract returns from `getTemplateHash()`. crisium starts epoch 0 from it, so it needs that
exact machine.

`TEMPLATE_URL` is a `.tar.gz` of that directory, with the machine at the archive's root or in one
directory inside it:

```bash
cartesi-machine-stored-hash template     # must print the application's getTemplateHash()
tar -czf template.tar.gz -C template .
sha256sum template.tar.gz                # TEMPLATE_SHA256
```

Whoever deployed the application has this machine, because its hash was an argument of the deployment.
The simplest arrangement is that they publish the tarball once, next to the application's address, and
every sentinel, validator and auditor uses the same file. Where it is hosted does not matter: a machine
with another hash stops the container at start.

**A machine stored at cycle 0 is not the template.** Some applications read deployment data (an address,
a token) at their first boot. They release one machine stored at cycle 0 and derive one template for each
deployment from it: load it, replace the range that holds the deployment data, run it to its first yield
and store it. Give the sentinel the derived machine. The cycle-0 machine has another hash, and the
container stops with "TEMPLATE_URL is not this application's template".

There are three ways to hand the tarball over:
- **A URL:** `TEMPLATE_URL=https://...`. This works on every platform.
- **A mounted file:** with Docker Compose, put it in `./template` (mounted at `/template`) and set
  `TEMPLATE_URL=file:///template/<file>.tar.gz`.
- **Inside the image:** for a platform that mounts no folders, when the tarball has no URL. See
  "The template inside the image" under "Fly.io".

## Parameters

| Variable | Required | Meaning |
|---|---|---|
| `RPC_URL` | yes | Ethereum JSON-RPC, `http://` or `https://`. It must serve `eth_getLogs` and `finalized` blocks. crisium's own client speaks plain HTTP only, so for `https://` the container runs a local TLS proxy (`sentinel/rpc-proxy.py`) that verifies the provider's certificate and never logs the URL. |
| `APPLICATION` | yes | The application contract. Its consensus, tournament factory and template hash are read from it. |
| `TEMPLATE_URL` | yes | A `.tar.gz` of the application's template, as an `https://`, `http://` or `file://` URL. See "The template". |
| `TEMPLATE_SHA256` | recommended | The tarball's SHA-256. If it differs, the container stops before running anything. |
| `LABEL` | no | Name in logs and alerts (default `sentinel`). |
| `CRISIUM_ALERTS_WEBHOOK` | no | Discord or Slack webhook. If empty, alerts go to the log only. Keep it in a secret, not in a file under version control. |
| `CRISIUM_ALERTS_WEBHOOK_MIN` | no | Lowest severity posted: `guardian`, `operator`, `warn` (default) or `self`. |
| `CRISIUM_ALERTS_WEBHOOK_FORMAT` | no | `discord` (default) or `slack`. |
| `CRISIUM_ALERTS_RUNBOOK` | no | A runbook URL added to each alarm; `{kind}` is replaced by the anomaly kind. |
| `CRISIUM_ALERTS_MENTION` | no | Text posted above guardian alarms, for example a Discord role mention `<@&ROLE_ID>`. |
| `WS_URL` | no | The provider's WebSocket endpoint, which pushes new heads, instead of polling. |
| `WARNING_BLOCKS`, `FIRST_EPOCH`, `POLL_INTERVAL` | no | crisium's `--warning-blocks`, `--first-epoch` and `--poll-interval`. Set `POLL_INTERVAL` to the chain's block time (12 on Ethereum and Sepolia): the default of 1 second spends provider quota for nothing. |
| `CRISIUM_ARGS` | no | Any other crisium options, separated by spaces. |
| `STATUS_MAX_AGE` | no | Healthcheck limit, in seconds without a finished pass (default 300). |
| `RPC_URL_2` | no | A second provider for `chainwatch`: tells a stuck RPC from a stopped chain, and gives `rpc_behind`. Never logged; alarms name its host only. |
| `SIGNER_ADDRESS` | no | The defenders' signer addresses (the sling's), separated by commas. Without it there is no balance check. |
| `SIGNER_MIN_BALANCE` | no | A fixed limit in ETH, instead of one bond plus the gas reserve. |
| `SIGNER_GAS_RESERVE` | no | Gas units kept for the defender's moves, priced at `eth_gasPrice` (default 20,000,000). |
| `RPC_MAX_HEAD_AGE` | no | Seconds before a head is stale (default 120; `0` turns the check off). Keep it above the chain's block time. |
| `RPC_MAX_LAG` | no | Blocks behind `RPC_URL_2` before `rpc_behind` (default 5). |
| `WATCH_INTERVAL` | no | Seconds between `chainwatch` polls (default 30). |
| `CHAIN_WATCH` | no | `0` turns `chainwatch` off. |
| `VOUCHER_RULES` | no | The voucher rules file, for example `/rules/vouchers.toml` (Compose mounts `./rules` at `/rules`). Setting it turns the voucher rules on. |
| `VOUCHER_RULES_TOML` | no | The rules themselves, instead of a file, for a platform where no file can be mounted. |
| `NODE_RPC_URL` | with the voucher rules | The rollups node's JSON-RPC, `http://` or `https://`, where the outputs are read. |
| `VOUCHER_INTERVAL` | no | Seconds between polls of the node (default 30). |
| `VOUCHER_MAX_ALARMS` | no | Alarms per poll (default 20). Further broken rules in the same poll are counted in one more alarm and written to the container's log. |

Other handler variables (`CRISIUM_ALERTS_*`, listed at the top of `handler/crisium_alerts.lua`) pass
through. The entrypoint fills in four of them:
- `CRISIUM_ALERTS_SOURCE`;
- `CRISIUM_ALERTS_VERSION`;
- `CRISIUM_ALERTS_TEMPLATE_HASH`;
- `CRISIUM_ALERTS_PROVIDER`: the RPC host only, never the full URL, which may carry an API key.

## What happens at start

1. **Template.** The template is downloaded once per `TEMPLATE_URL` and checked against `TEMPLATE_SHA256`.
   A new URL replaces the template, the checkpoints and the state.
   Its `MARCHID` must be this image's emulator's (23 for v0.23.0). A template built for another release
   stops the container with both values.
2. **Preflight** (`sentinel/preflight.lua`). It reads the application's `getTemplateHash()`. A wrong
   `RPC_URL` or `APPLICATION` stops the container here, with one line that says which. It then computes
   the template's hash from its contents. A template that is not the application's stops the container
   with both hashes ("TEMPLATE_URL is not this application's template"), and the message says so when
   the machine is not waiting for its first input, as a machine stored at cycle 0 is not.
3. **crisium.** It checks the emulator's uarch against the on-chain verifier and stores the epoch-0
   checkpoint from the template, which it checks against the application again. It then replays from
   epoch 0 until it reaches the chain. On an application with many epochs this first catch-up takes a
   while; the healthcheck's start period is 30 minutes.

Everything it keeps lives in `/data` (template, checkpoints, state, `alerts.jsonl`, `status.json`). Mount a
volume there and a restart resumes where it stopped. crisium keeps only the newest finished epoch's files
(`--keep-epochs=1`), so the volume stays a few times the template's size.

The healthcheck (`sentinel/healthcheck.sh`) fails when `status.json` is older than `STATUS_MAX_AGE`. crisium
rewrites it after every pass, so a stuck process or an unreachable RPC turns the container unhealthy. It
also fails when `chainwatch.status`, which `chainwatch` rewrites after every poll, is older than that, and
the same for `voucherwatch.status` when the voucher rules run.

## Versions

The image carries one consistent set, and the `crisium` submodule decides all of it:
- **crisium:** the [cartesi/crisium](https://github.com/cartesi/crisium) commit the submodule points
  at, installed with crisium's own `make install` (the `crisium` command, its Lua modules and the ABIs of
  Dave's contracts). The submodule follows crisium's `main`.
- **machine-emulator:** the release `crisium/dependencies.lock` pins. Its `.deb` is installed with the
  SHA-256 from the same file.
- **Dave:** the release `crisium/dependencies.lock` pins, whose ABIs crisium ships.
- **The handler:** `handler/crisium_alerts.lua`, in this repository.

`/usr/share/watchdog-stack/versions` in the image lists the set, and the `CRISIUM_COMMIT` build argument
records the submodule's commit.

The application must have been built for the same emulator (the same `MARCHID`) and deployed with the
same Dave release. crisium refuses to start if the emulator's uarch differs from the one the
application's contracts verify against.

To move to another set, move the submodule to another crisium commit and rebuild. Nothing else in this
repository repeats those versions.

```bash
git submodule update --init
sh test/build-image.sh watchdog-stack     # docker build, with the submodule's commit recorded in the image
```

## Releases

A release is a tag `vX.Y.Z` on `main`. The release workflow builds the image on amd64 and arm64, runs
each one as a sentinel against a local chain, and pushes the images that were tested. It publishes:
- **The image:** `ghcr.io/jplgarcia/watchdog-stack:vX.Y.Z`, for both architectures, with build provenance
  attested (`gh attestation verify oci://ghcr.io/jplgarcia/watchdog-stack:vX.Y.Z --owner jplgarcia`).
  `latest` follows the newest tag without a suffix; a tag such as `v1.2.0-rc.1` is a pre-release.
- **The deploy bundle:** `watchdog-stack-vX.Y.Z-deploy.tar.gz`, attached to the GitHub release with its
  SHA-256. It holds a `compose.yaml` with the image pinned by digest, `.env.example` and a short
  `README.txt`.
- **The notes:** the set the image carries (crisium's commit, machine-emulator, Dave).

On a server:

```bash
tar -xzf watchdog-stack-vX.Y.Z-deploy.tar.gz && cd watchdog-stack-vX.Y.Z-deploy
cp .env.example .env     # fill in RPC_URL, APPLICATION, TEMPLATE_URL, TEMPLATE_SHA256
docker compose up -d
```

To cut a release, from an up-to-date `main`:

```bash
git tag v0.1.0 && git push origin v0.1.0
```

## Docker Compose from a clone


```bash
cp .env.example .env     # fill in RPC_URL, APPLICATION, TEMPLATE_URL, TEMPLATE_SHA256
docker compose up -d --build
docker compose logs -f sentinel
docker compose exec sentinel tail -f /data/alerts.jsonl
```

To watch several applications, run one project per application, each with its own env file:

```bash
docker compose -p app-a --env-file app-a.env up -d
```

This works the same on a VM (for example AWS EC2) or a laptop. Size it like this:
- **CPU:** 2 vCPUs;
- **memory:** the template's RAM plus a few GB;
- **disk:** a few times the template's size.

Measured on 2026-12-09 on Sepolia, for an application with a Linux guest, about 300 inputs and 10 epochs:
the first start caught up in about 5 minutes, the data volume took about 6 GB (each epoch kept is about
2.4 GB, and crisium keeps the last ones) and the container used about 700 MB of memory.

### On a public network

- **Finality:** crisium processes an input when its block is final, about 15 minutes after the input on
  Ethereum and Sepolia. An alarm about an input does not come sooner than that.
- **Polling:** set `POLL_INTERVAL` to the block time.
- **A restart repeats the active alarms:** crisium remembers what it reported in memory only.
- **`falling_behind`** goes to the log only: crisium reports it for a batch of two inputs, not for a delay.

## Fly.io

One Fly app per monitored application, with a volume at `/data`. Fly pulls the released image, so there
is nothing to build and no clone is needed, only `deploy/fly/fly.toml`. Replace `vX.Y.Z` with a release
and `watchdog-stack-myapp` with your app's name:

```bash
curl -fsSLO https://raw.githubusercontent.com/jplgarcia/watchdog-stack/vX.Y.Z/deploy/fly/fly.toml
fly apps create watchdog-stack-myapp
fly volumes create sentinel_data --size 20 --region iad -a watchdog-stack-myapp
fly secrets set -a watchdog-stack-myapp RPC_URL=... APPLICATION=0x... TEMPLATE_URL=https://... \
    TEMPLATE_SHA256=... CRISIUM_ALERTS_WEBHOOK=...
fly deploy --config fly.toml --image ghcr.io/jplgarcia/watchdog-stack:vX.Y.Z -a watchdog-stack-myapp
```

Fly mounts no folders, so:
- **Template:** `TEMPLATE_URL` is an `https://` URL, or the tarball goes inside the image (below).
- **Voucher rules:** pass the file's content as a secret:
  `fly secrets set -a watchdog-stack-myapp NODE_RPC_URL=... VOUCHER_RULES_TOML="$(cat rules/vouchers.toml)"`.

`-a` overrides the `app` name in `fly.toml`. The volume's region must match `primary_region` in that file
(`iad` there). `fly logs -a watchdog-stack-myapp` follows crisium; the alerts also go to your webhook.
The sentinel serves no ports, so the Fly config has no services. Adjust the region and the VM size in
`fly.toml`.

### The template inside the image

When the template has no URL, put the tarball in the image. In a folder with `fly.toml` and
`template.tar.gz`, write this `Dockerfile`:

```dockerfile
FROM ghcr.io/jplgarcia/watchdog-stack:vX.Y.Z
COPY template.tar.gz /template.tar.gz
ENV TEMPLATE_URL=file:///template.tar.gz
```

Deploy from that folder without `--image`, and leave `TEMPLATE_URL` out of the secrets:

```bash
fly deploy --config fly.toml -a watchdog-stack-myapp
```

Fly's remote builder builds the image, so you need neither Docker nor a registry. For a new release,
change the tag in `FROM` and deploy again.

### A build from a clone

To run a commit that has no release, deploy from the repository root, in a clone that has its submodule
(the image installs crisium from `crisium/`):

```bash
git clone --recurse-submodules https://github.com/jplgarcia/watchdog-stack.git && cd watchdog-stack
fly deploy . --config deploy/fly/fly.toml --dockerfile Dockerfile -a watchdog-stack-myapp
```

See "Tested" for what ran on Fly: the build from a clone did, up to crisium's start. The two ways above
that use the released image were not run on Fly.

## Other platforms

The image only needs:
- the environment variables above;
- a persistent volume at `/data`;
- outbound HTTPS (the RPC, the template URL, the webhook).

On AWS ECS, use an EFS volume or an EBS-backed EC2 task for `/data`, and pass the secrets from Secrets
Manager. Run one task per application and never two against the same volume.

## Layout

| Path | What |
|---|---|
| `Dockerfile` | Image: crisium from the submodule, the emulator release it pins, handler, entrypoint |
| `sentinel/entrypoint.sh` | Downloads the template, runs the preflight, starts `chainwatch`, the voucher rules and crisium |
| `sentinel/preflight.lua` | Reads the application's template hash and checks the template against it; fails on a wrong RPC, address or template |
| `sentinel/healthcheck.sh` | Healthy while `status.json`, `chainwatch.status` and `voucherwatch.status` keep being rewritten |
| `sentinel/chainwatch.py`, `sentinel/emit.lua` | RPC head age, second RPC, signer balances; alarms through the handler |
| `sentinel/voucherwatch.py` | The voucher rules over a rollups node's outputs; alarms through the handler |
| `rules/vouchers.example.toml` | An example rules file |
| `test/voucherwatch-test.py` | The voucher rules against a stand-in node, each rule and alarm provoked (needs `lua5.4`, `python3` 3.11 or newer) |
| `test/chainwatch-test.sh` | `chainwatch` against a local anvil with Dave's state, each alarm provoked (needs foundry, `lua5.4`, `python3`) |
| `test/build-image.sh` | Builds the image and checks what it carries |
| `test/e2e-test.sh` | The image as a sentinel against a local anvil: start, inputs, an alarm, a wrong template (needs docker, foundry, `python3`) |
| `test/fetch-dave-devnet.sh` | Downloads the anvil state of the Dave release crisium pins, for the two tests above (needs `gh`) |
| `deploy/bundle.py` | Makes a release's deploy bundle |
| `.github/workflows/` | `ci.yml` on every push to `main` and pull request; `release.yml` on a `v*` tag |
| `compose.yaml`, `.env.example` | Docker Compose deployment |
| `deploy/fly/fly.toml` | Fly.io deployment |
| `crisium/` | Submodule: [cartesi/crisium](https://github.com/cartesi/crisium) |
| `handler/` | The anomaly handler (`crisium_alerts.lua`) and its tests (`sh handler/test.sh`, needs `lua5.4`, `python3`, `curl`) |

## Tested

2026-12-10, the template check, on Sepolia, against an application that derives its template for each
deployment from a machine stored at cycle 0:
- **Cycle-0 machine as the template:** the container stopped. With the `v0.1.0-rc.2` image the stop was
  crisium's assertion ("initial machine is not waiting on an rx-accepted manual yield") and a stack
  trace. With the preflight's check it is one line with both hashes, and a second line that says the
  machine is not waiting for its first input.
- **Derived template:** the check passed in about a second, crisium started and processed the inputs, and
  a restart did not repeat the check.
- **Template inside the image:** the three-line `Dockerfile` of the Fly.io section, built with Docker on
  a laptop from the `v0.1.0-rc.2` image, started and processed inputs. It was not deployed on Fly.
- **Another application's template:** `test/e2e-test.sh` expects the preflight's line where it expected
  crisium's.

2026-12-10, the voucher rules, against a rollups node 2.0.0-beta.1 on Sepolia that serves one application
with 53 outputs, all of them vouchers calling `transfer` on one ERC-20:
- **Matching rules:** one allowed destination with one selector, no ETH, and token limits above what the
  application moves. The 53 outputs were checked with no alarm, and a second run checked none again.
- **Tight rules:** token limits below the real amounts. Two vouchers over the per-voucher limit and one
  epoch total were reported, each with its epoch, input and output (log only, no webhook).
- **In the image:** a sentinel on the same application started with `VOUCHER_RULES_TOML` and
  `NODE_RPC_URL`, checked the 53 outputs next to crisium and `chainwatch`, and stayed healthy.
- **Each rule:** `test/voucherwatch-test.py` provokes every rule and alarm against a stand-in node,
  including the node going down and the node listing another output where one was checked.

2026-12-09, the image built from the `crisium` submodule (crisium 0.1.0 at `9b639fd`, machine-emulator
`v0.23.0`), on a local anvil (1 s blocks) loaded with Dave `v3.0.0-beta.1`'s state:
- **Application:** crisium's fixture application (`crisium/tests/fixture`), deployed through the
  `DaveAppFactory` with a 20-block staging period. No validator and no node ran.
- **Start:** the preflight read `getTemplateHash()`, and crisium stored the epoch-0 checkpoint from the
  downloaded template and started. The healthcheck was healthy.
- **Inputs:** three inputs were processed in epoch 1.
- **Alarm:** with nobody joining epoch 0's tournament, `unjoined_claim` reached `alerts.jsonl` through the
  handler once the joining window closed.
- **chainwatch:** `test/chainwatch-test.sh` passed on the same Dave state (drained signer, stuck provider,
  provider down, chain stopped).

The runs below used the earlier image, with crisium from machine-emulator `v0.23.0`'s recipes.

2026-11-26, on a local anvil devnet (1 s blocks), with:
- the Go node alpha.14 branch built for emulator 0.23;
- Dave `v3.0.0-alpha.8-test1` contracts and an honest sling;
- an echo application deployed with `--prt` and a 60-block staging period.

The sentinel got only `RPC_URL`, `APPLICATION` and a `TEMPLATE_URL` served over HTTP. Results:
- **Wrong checksum:** a wrong `TEMPLATE_SHA256` stopped the container (exit 1) before anything ran.
- **Start:** the preflight matched the template against `getTemplateHash()` and stored the epoch-0
  checkpoint. crisium started, and the healthcheck turned healthy about 20 s later.
- **Restart:** a restart at block 307 kept the template and the checkpoint ("already present") and
  resumed.
- **Settlement:** epochs 0 and 1 were settled by the sling and finished in crisium. The only anomaly was
  `delegate_call_voucher` (the app emits one), and the container stayed healthy until the end (block 1681).

2026-11-26, on Fly.io (`iad`, `shared-cpu-2x`, 2 GB), against an application deployed on Sepolia, with an
Alchemy `https://` RPC:
- **Build:** the remote builder built the amd64 image from a clone with the submodule; the emulator package
  checksum passed. The context uploaded was 1.1 MB.
- **Secrets and volume:** they reached the machine. The template was downloaded once to the volume, and
  later restarts reused it.
- **Stop:** the application's template was built for emulator 0.22 (MARCHID 22), so the container stopped
  with that message before running crisium, as designed. crisium itself did not run there.

2026-11-30, `chainwatch`, on the same kind of local devnet (Go node built for emulator 0.23, Dave
`v3.0.0-alpha.8-test1`, an honest sling). The sentinel read the chain through a proxy that can freeze at one
block (`test/freeze-proxy.py`), with anvil itself as `RPC_URL_2` and the sling's signer as `SIGNER_ADDRESS`
(5 s polls, 20 s head age limit, lag limit 5):
- **Quiet:** one input and 60 s with no `chainwatch` alarm; healthy.
- **Signer:** drained to 0.01 ETH, `signer_low_balance` came 2 s later, with the limit read from the chain
  (one bond 0.36115 ETH + 20,000,000 gas at 1 gwei); refilled, `chainwatch_ok`.
- **Stuck provider:** frozen at block 133, `rpc_behind` came at block 142 and `rpc_stale` at 157 ("the second
  source is at block 157"); released, both cleared. crisium itself kept finishing passes on the frozen view,
  so the healthcheck stayed healthy throughout: this is the case only `chainwatch` reports.
- **Provider down:** `rpc_unreachable` after two polls; back, `chainwatch_ok`.

`test/chainwatch-test.sh` repeats these on a bare anvil, plus a chain that stops (`rpc_stale` with "the second
source is at block N too").
