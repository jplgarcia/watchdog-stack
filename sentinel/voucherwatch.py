"""voucherwatch: applies an application's voucher rules to the outputs a rollups node serves.

An application bug that emits a wrong voucher is disputed by no one: every node runs the same code and
computes the same output. What a deployment can check is whether a voucher is one the application is
expected to emit: its destination, the function it calls and how much it moves. This process reads the
application's outputs from a rollups node's JSON-RPC (cartesi_listOutputs), every VOUCHER_INTERVAL seconds,
and applies a rules file (TOML) to each new voucher:

  [[destination]]         with at least one, a voucher to any other address is reported
    address, selectors    selectors: the calls allowed there ("0x" is an empty payload); omit for any call
  [eth]                   max_per_voucher, max_per_epoch: ETH carried as the vouchers' value
  [[token]]               address, decimals, max_per_voucher, max_per_epoch: amounts of the transfer,
                          transferFrom, approve and increaseAllowance vouchers sent to that ERC-20
  [delegate_call]         targets: a delegate-call voucher to any other address is reported

  voucher_rule_broken     a voucher breaks a rule; the message names the epoch, input, output and rule
  voucher_source_failed   the node did not answer two polls in a row, or what it lists changed: no voucher
                          is checked meanwhile
  voucherwatch_ok         the source answers again (severity self: log only by default)

Alarms go through the same handler as crisium's (crisium_alerts.lua, through emit.lua). The rules are
limits, not a proof that a voucher is correct. With this source the check trusts the node: a node that is
behind delays it, and a node that serves other outputs would pass it.

Each output is checked once: the position is kept in VOUCHERWATCH_STATE, so a restart does not repeat
alarms. Removing that file checks every output again. Notices are not checked.

Environment: NODE_RPC_URL (the rollups node's JSON-RPC), APPLICATION, VOUCHER_RULES (the rules file) or
VOUCHER_RULES_TOML (its content), VOUCHER_INTERVAL (30), VOUCHER_MAX_ALARMS (20 per poll; the rest is
counted in one more alarm and written to stderr), VOUCHERWATCH_REPEAT_SECONDS
(CRISIUM_ALERTS_DEDUPE_SECONDS, else 600), VOUCHERWATCH_STATE (default ./voucherwatch.json),
VOUCHERWATCH_STATUS (a file touched after every poll, for the healthcheck), VOUCHERWATCH_EMIT (emit command).
`voucherwatch.py --check` only validates the configuration; `--once` runs one poll and exits.
"""

import hashlib
import json
import os
import re
import subprocess
import sys
import time
import tomllib
import urllib.error
import urllib.parse
import urllib.request
from decimal import Decimal, InvalidOperation

SEL_VOUCHER = bytes.fromhex("237a816f")  # Voucher(address,uint256,bytes)
SEL_DELEGATE = bytes.fromhex("10321e8b")  # DelegateCallVoucher(address,bytes)
SEL_NOTICE = bytes.fromhex("c258d6e5")  # Notice(bytes)
# ERC-20 calls that move or expose an amount: selector -> (name, index of the amount argument).
ERC20 = {
    "0xa9059cbb": ("transfer", 1),
    "0x23b872dd": ("transferFrom", 2),
    "0x095ea7b3": ("approve", 1),
    "0x39509351": ("increaseAllowance", 1),
}
ADDRESS = re.compile(r"0x[0-9a-f]{40}")
WEI = 10**18
KEEP_EPOCHS = 4  # per-epoch totals kept in the state file


def env_int(name, default):
    v = os.environ.get(name, "").strip()
    return int(v) if v else default


def log(msg):
    print(f"voucherwatch: {msg}", file=sys.stderr, flush=True)


class ConfigError(Exception):
    pass


class SourceError(Exception):
    pass


class Rewound(SourceError):
    """What the source lists is no longer what was checked."""


class Malformed(Exception):
    pass


def units(amount, decimals):
    q = Decimal(amount) / (Decimal(10) ** decimals)
    return f"{q.normalize():f}"


def word(data, i):
    w = data[32 * i: 32 * (i + 1)]
    if len(w) != 32:
        raise Malformed("short data")
    return int.from_bytes(w, "big")


def abi_address(data, i):
    v = word(data, i)
    if v >> 160:
        raise Malformed("address with high bits set")
    return f"0x{v:040x}"


def abi_bytes(data, i):
    offset = word(data, i)
    if offset % 32 or offset + 32 > len(data):
        raise Malformed("bytes offset out of range")
    length = int.from_bytes(data[offset: offset + 32], "big")
    body = data[offset + 32: offset + 32 + length]
    if len(body) != length:
        raise Malformed("bytes longer than the output")
    return body


def selector_of(payload):
    return "0x" + payload[:4].hex() if len(payload) >= 4 else "0x"


class Rules:
    """The rules file. Unknown keys are errors, so a misspelled rule is not silently off."""

    def __init__(self, doc):
        self._keys(doc, "the rules file", {"destination", "eth", "token", "delegate_call"})
        self.destinations = {}
        for d in self._list(doc, "destination"):
            self._keys(d, "[[destination]]", {"address", "selectors"})
            sels = d.get("selectors")
            if sels is not None:
                if not isinstance(sels, list) or not all(
                        isinstance(s, str) and re.fullmatch(r"0x([0-9a-fA-F]{8})?", s) for s in sels):
                    raise ConfigError('[[destination]] selectors must be 4-byte hex strings like "0xa9059cbb" '
                                      '("0x" for an empty payload)')
                sels = {s.lower() for s in sels}
            self.destinations[self._address(d, "[[destination]]")] = sels
        eth = doc.get("eth", {})
        self._keys(eth, "[eth]", {"max_per_voucher", "max_per_epoch"})
        self.eth_voucher = self._amount(eth, "max_per_voucher", 18, "[eth]")
        self.eth_epoch = self._amount(eth, "max_per_epoch", 18, "[eth]")
        self.tokens = {}
        for t in self._list(doc, "token"):
            self._keys(t, "[[token]]", {"address", "decimals", "max_per_voucher", "max_per_epoch"})
            decimals = t.get("decimals")
            if not isinstance(decimals, int) or isinstance(decimals, bool) or not 0 <= decimals <= 77:
                raise ConfigError("[[token]] needs decimals, an integer")
            self.tokens[self._address(t, "[[token]]")] = {
                "decimals": decimals,
                "voucher": self._amount(t, "max_per_voucher", decimals, "[[token]]"),
                "epoch": self._amount(t, "max_per_epoch", decimals, "[[token]]"),
            }
        dc = doc.get("delegate_call", {})
        self._keys(dc, "[delegate_call]", {"targets"})
        targets = dc.get("targets", [])
        if not isinstance(targets, list):
            raise ConfigError("[delegate_call] targets must be a list of addresses")
        self.delegate_targets = {self._address({"address": t}, "[delegate_call] targets") for t in targets}

    @staticmethod
    def _keys(table, where, known):
        if not isinstance(table, dict):
            raise ConfigError(f"{where} must be a table")
        extra = sorted(set(table) - known)
        if extra:
            raise ConfigError(f"{where} has unknown key(s): {', '.join(extra)}")

    @staticmethod
    def _list(doc, key):
        v = doc.get(key, [])
        if not isinstance(v, list):
            raise ConfigError(f"{key} must be written as [[{key}]] tables")
        return v

    @staticmethod
    def _address(table, where):
        a = table.get("address")
        if not isinstance(a, str) or not ADDRESS.fullmatch(a.lower()):
            raise ConfigError(f"{where} needs address, 0x and 40 hex digits")
        return a.lower()

    @staticmethod
    def _amount(table, key, decimals, where):
        v = table.get(key)
        if v is None:
            return None
        if isinstance(v, bool) or not isinstance(v, (str, int)):
            raise ConfigError(f'{where} {key} must be a string or an integer, like "1.5"')
        try:
            raw = Decimal(str(v)) * (Decimal(10) ** decimals)
        except InvalidOperation:
            raise ConfigError(f"{where} {key} is not a number: {v}") from None
        if raw < 0 or raw != raw.to_integral_value():
            raise ConfigError(f"{where} {key} has more than {decimals} decimals or is negative: {v}")
        return int(raw)

    def describe(self):
        parts = []
        if self.destinations:
            parts.append(f"{len(self.destinations)} allowed destination(s)")
        if self.eth_voucher is not None or self.eth_epoch is not None:
            parts.append("ETH limits")
        if self.tokens:
            parts.append(f"limits for {len(self.tokens)} token(s)")
        parts.append(f"{len(self.delegate_targets)} allowed delegate-call target(s)")
        return ", ".join(parts)

    def check(self, raw, epoch, totals):
        """The rules one output breaks, as (rule, text). totals holds the epoch's sums and is updated."""
        kind = raw[:4]
        body = raw[4:]
        if kind == SEL_DELEGATE:
            try:
                target = abi_address(body, 0)
                abi_bytes(body, 1)
            except Malformed as e:
                return [("malformed", f"delegate-call voucher cannot be decoded: {e}")]
            if target not in self.delegate_targets:
                return [("delegate_call.targets", f"delegate-call voucher to {target}, not an allowed target")]
            return []
        if kind != SEL_VOUCHER:
            return []
        try:
            dest, value, payload = abi_address(body, 0), word(body, 1), abi_bytes(body, 2)
        except Malformed as e:
            return [("malformed", f"voucher cannot be decoded: {e}")]
        broken = []
        sel = selector_of(payload)
        if self.destinations:
            if dest not in self.destinations:
                broken.append(("destination", f"voucher to {dest}, not an allowed destination"))
            elif self.destinations[dest] is not None and sel not in self.destinations[dest]:
                what = f"calls {sel}" if sel != "0x" else "has an empty payload"
                broken.append(("destination.selectors", f"voucher to {dest} {what}, not allowed there"))
        if value:
            if self.eth_voucher is not None and value > self.eth_voucher:
                broken.append(("eth.max_per_voucher", f"voucher to {dest} carries {units(value, 18)} ETH, "
                               f"over {units(self.eth_voucher, 18)} ETH per voucher"))
            broken += self._epoch_total(totals, "eth", value, self.eth_epoch, 18, "ETH", "eth.max_per_epoch", epoch)
        token = self.tokens.get(dest)
        if token and sel in ERC20:
            name, arg = ERC20[sel]
            try:
                amount = word(payload[4:], arg)
            except Malformed:
                return broken + [("malformed", f"{name} voucher to token {dest} has a short payload")]
            d = token["decimals"]
            if token["voucher"] is not None and amount > token["voucher"]:
                broken.append(("token.max_per_voucher", f"{name} voucher of {units(amount, d)} of token {dest}, "
                               f"over {units(token['voucher'], d)} per voucher"))
            broken += self._epoch_total(totals, dest, amount, token["epoch"], d, f"of token {dest}",
                                        "token.max_per_epoch", epoch)
        return broken

    @staticmethod
    def _epoch_total(totals, key, amount, limit, decimals, unit, rule, epoch):
        """Adds to the epoch's sum and reports the limit once per epoch, on the voucher that crosses it."""
        sums, reported = totals.setdefault("sums", {}), totals.setdefault("reported", [])
        total = int(sums.get(key, "0")) + amount
        sums[key] = str(total)
        if limit is None or total <= limit or key in reported:
            return []
        reported.append(key)
        return [(rule, f"the vouchers of epoch {epoch} now add up to {units(total, decimals)} {unit}, "
                 f"over {units(limit, decimals)} per epoch")]


class NodeSource:
    """The outputs a rollups node serves through its JSON-RPC, in index order."""

    PAGE = 100

    def __init__(self, url, application):
        if urllib.parse.urlsplit(url).scheme not in ("http", "https"):
            raise ConfigError("NODE_RPC_URL must start with http:// or https://")
        self.url, self.application = url, application
        self.name = urllib.parse.urlsplit(url).hostname or "?"

    def call(self, method, params):
        body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params}).encode()
        req = urllib.request.Request(self.url, body, {"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                out = json.load(r)
        except urllib.error.HTTPError as e:
            raise SourceError(f"HTTP {e.code}") from None
        except urllib.error.URLError as e:
            raise SourceError(str(e.reason)) from None
        except (OSError, ValueError) as e:
            raise SourceError(type(e).__name__) from None
        if not isinstance(out, dict) or "result" not in out:
            message = out.get("error", {}).get("message", "no result") if isinstance(out, dict) else "no result"
            raise SourceError(str(message)[:200])
        return out["result"]

    def read(self, start, last_hash):
        """Outputs from index start on, as (index, epoch, input, digest, raw), digest being the SHA-256 of the
        output's data. The output before start is read again and must still be the one checked (last_hash):
        otherwise the list changed, and Rewound is raised."""
        offset = start - 1 if start > 0 else 0
        outputs = []
        while True:
            result = self.call("cartesi_listOutputs",
                               {"application": self.application, "limit": self.PAGE, "offset": offset})
            try:
                items, total = result["data"], int(result["pagination"]["total_count"])
                page = []
                for o in items:
                    raw = bytes.fromhex(o["raw_data"][2:])
                    # The node's own hash field is empty until the epoch closes: identify an output by its data.
                    page.append((int(o["index"], 16), int(o["epoch_index"], 16), int(o["input_index"], 16),
                                 hashlib.sha256(raw).hexdigest(), raw))
            except (KeyError, TypeError, ValueError) as e:
                raise SourceError(f"unexpected answer to cartesi_listOutputs ({type(e).__name__})") from None
            if total < start:
                raise Rewound(f"the node lists {total} outputs, fewer than the {start} already checked")
            for k, o in enumerate(page):
                if o[0] != offset + k:
                    raise SourceError(f"outputs are not listed in index order (index {o[0]} at position {offset + k})")
            outputs += page
            offset += len(page)
            if not page or offset >= total:
                break
        if start > 0:
            if not outputs or outputs[0][3] != last_hash:
                raise Rewound(f"output {start - 1} is no longer the one that was checked")
            outputs = outputs[1:]
        return outputs


class Watch:
    def __init__(self):
        self.application = os.environ.get("APPLICATION", "").strip().lower()
        if not ADDRESS.fullmatch(self.application):
            raise ConfigError("APPLICATION must be an address")
        url = os.environ.get("NODE_RPC_URL", "").strip()
        if not url:
            raise ConfigError("the voucher rules need NODE_RPC_URL, the rollups node's JSON-RPC")
        self.source = NodeSource(url, self.application)
        text = os.environ.get("VOUCHER_RULES_TOML", "")
        path = os.environ.get("VOUCHER_RULES", "").strip()
        if path:
            try:
                with open(path, encoding="utf-8") as f:
                    text = f.read()
            except OSError as e:
                raise ConfigError(f"cannot read VOUCHER_RULES ({path}): {e.strerror}") from None
        elif not text.strip():
            raise ConfigError("set VOUCHER_RULES (a file) or VOUCHER_RULES_TOML (its content)")
        try:
            self.rules = Rules(tomllib.loads(text))
        except tomllib.TOMLDecodeError as e:
            raise ConfigError(f"the rules file is not valid TOML: {e}") from None
        self.interval = env_int("VOUCHER_INTERVAL", 30)
        self.max_alarms = env_int("VOUCHER_MAX_ALARMS", 20)
        self.repeat = env_int("VOUCHERWATCH_REPEAT_SECONDS", env_int("CRISIUM_ALERTS_DEDUPE_SECONDS", 600))
        self.emit_cmd = os.environ.get("VOUCHERWATCH_EMIT", "lua5.4 /opt/watchdog-stack/sentinel/emit.lua").split()
        self.state_path = os.environ.get("VOUCHERWATCH_STATE", "").strip() or "voucherwatch.json"
        self.status = os.environ.get("VOUCHERWATCH_STATUS", "").strip() or None
        self.failures = 0
        self.failing_since = None  # time the source failure was last reported
        self.unknown_types = set()
        self.state = self.load()

    def load(self):
        fresh = {"application": self.application, "next": 0, "last_hash": None, "epochs": {}}
        try:
            with open(self.state_path, encoding="utf-8") as f:
                state = json.load(f)
        except FileNotFoundError:
            return fresh
        except (OSError, ValueError) as e:
            log(f"cannot read {self.state_path} ({type(e).__name__}): checking every output again")
            return fresh
        if state.get("application") != self.application:
            log("the state file is another application's: checking every output again")
            return fresh
        return state

    def save(self):
        tmp = self.state_path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(self.state, f)
        os.replace(tmp, self.state_path)

    def emit(self, kind, message):
        log(f"{kind}: {message}")
        try:
            subprocess.run(self.emit_cmd + [kind, message], timeout=30, check=False)
        except (OSError, subprocess.SubprocessError) as e:
            log(f"cannot run the handler: {type(e).__name__}")

    def source_failed(self, message, now):
        if self.failing_since is None or (self.repeat > 0 and now - self.failing_since >= self.repeat):
            self.emit("voucher_source_failed", message)
            self.failing_since = now

    def poll(self):
        now = time.time()
        try:
            outputs = self.source.read(self.state["next"], self.state["last_hash"])
        except Rewound as e:
            self.emit("voucher_source_failed",
                      f"the rollups node ({self.source.name}) changed its outputs: {e}; checking every output again")
            self.state.update(next=0, last_hash=None, epochs={})
            self.save()
            return
        except SourceError as e:
            self.failures += 1
            log(f"cannot read the outputs from {self.source.name}: {e}")
            if self.failures >= 2:
                self.source_failed(f"the rollups node ({self.source.name}) gave no outputs to {self.failures} "
                                   f"polls in a row: {e}", now)
            return
        if self.failing_since is not None:
            self.emit("voucherwatch_ok", f"voucher_source_failed cleared: {self.source.name} answers again")
        self.failures, self.failing_since = 0, None
        alarms = hidden = 0
        for index, epoch, inp, digest, raw in outputs:
            kind = raw[:4]
            if kind not in (SEL_VOUCHER, SEL_DELEGATE, SEL_NOTICE) and kind not in self.unknown_types:
                self.unknown_types.add(kind)
                log(f"output {index} has an unknown type (0x{kind.hex()}): not checked")
            totals = self.state["epochs"].setdefault(str(epoch), {})
            for rule, text in self.rules.check(raw, epoch, totals):
                message = f"at epoch {epoch}, input {inp}, output {index}: {text} (rule {rule})"
                if alarms < self.max_alarms:
                    self.emit("voucher_rule_broken", message)
                    alarms += 1
                else:
                    log(f"voucher_rule_broken (not sent): {message}")
                    hidden += 1
            self.state.update(next=index + 1, last_hash=digest)
        if hidden:
            self.emit("voucher_rule_broken", f"{hidden} more broken rule(s) in the same poll were written to "
                      f"the sentinel's log only (limit of {self.max_alarms} alarms per poll)")
        if outputs:
            for e in sorted(self.state["epochs"], key=int)[:-KEEP_EPOCHS]:
                del self.state["epochs"][e]
            self.save()
            log(f"checked outputs {outputs[0][0]} to {outputs[-1][0]}: {alarms + hidden} broken rule(s)")

    def run(self, once):
        log(f"watching: outputs of {self.application} from {self.source.name}, {self.rules.describe()}, "
            f"every {self.interval} s, from output {self.state['next']}")
        while True:
            try:
                self.poll()
            except Exception as e:  # keep watching whatever one poll does
                log(f"poll failed: {type(e).__name__}: {e}")
            if self.status:
                with open(self.status, "w") as f:
                    f.write(f"{int(time.time())}\n")
            if once:
                return
            time.sleep(self.interval)


if __name__ == "__main__":
    try:
        w = Watch()
    except ConfigError as e:
        sys.exit(f"voucherwatch: {e}")
    if sys.argv[1:] == ["--check"]:
        log(f"configuration ok: {w.rules.describe()}")
    else:
        w.run(once=sys.argv[1:] == ["--once"])
