#!/usr/bin/env python3
"""voucherwatch-test.py: runs sentinel/voucherwatch.py against a local stand-in for a rollups node's
JSON-RPC and checks each alarm, through the real handler (needs python3 3.11+ and lua 5.4).

  1. outputs inside the rules: no alarm, and the position is kept;
  2. one output per rule: each rule is reported once, with its epoch, input and output; a restart repeats none;
  3. more broken rules than VOUCHER_MAX_ALARMS: the rest is counted in one more alarm;
  4. the node down, then back: voucher_source_failed, then voucherwatch_ok;
  5. the node listing another output where one was checked: voucher_source_failed, and every output again;
  6. a misspelled rule, a bad amount and a missing NODE_RPC_URL: --check fails.
"""

import http.server
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time

H = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
LUA = os.environ.get("LUA") or shutil.which("lua5.4") or shutil.which("lua")
PORT = 48771
APP = "0x" + "aa" * 20
TOKEN = "0x" + "c0" * 20
VAULT = "0x" + "d0" * 20
OTHER = "0x" + "e0" * 20
LIB = "0x" + "f0" * 20
WHO = "0x" + "11" * 20


def w(n):
    return n.to_bytes(32, "big")


def addr(a):
    return bytes(12) + bytes.fromhex(a[2:])


def dyn(b):
    return w(len(b)) + b + bytes(-len(b) % 32)


def voucher(dest, value=0, payload=b""):
    return bytes.fromhex("237a816f") + addr(dest) + w(value) + w(0x60) + dyn(payload)


def delegate(dest, payload=b""):
    return bytes.fromhex("10321e8b") + addr(dest) + w(0x40) + dyn(payload)


def notice(payload):
    return bytes.fromhex("c258d6e5") + w(0x20) + dyn(payload)


def transfer(amount):
    return bytes.fromhex("a9059cbb") + addr(WHO) + w(amount)


def approve(amount):
    return bytes.fromhex("095ea7b3") + addr(WHO) + w(amount)


class Node:
    """cartesi_listOutputs over a list of (epoch, input, raw); down=True refuses every request."""

    def __init__(self):
        self.outputs, self.down = [], False
        node = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                req = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                if node.down:
                    self.send_response(502)
                    self.end_headers()
                    return
                assert req["method"] == "cartesi_listOutputs" and req["params"]["application"] == APP, req
                off, lim = req["params"]["offset"], min(req["params"]["limit"], 3)  # small pages on purpose
                data = [{"index": hex(i), "epoch_index": hex(e), "input_index": hex(n), "hash": None,
                         "raw_data": "0x" + raw.hex()}
                        for i, (e, n, raw) in list(enumerate(node.outputs))[off: off + lim]]
                body = json.dumps({"jsonrpc": "2.0", "id": 1, "result": {
                    "data": data, "pagination": {"total_count": len(node.outputs), "limit": lim, "offset": off}}})
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(body.encode())

            def log_message(self, *a):
                pass

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()


RULES = f"""
[[destination]]
address = "{TOKEN}"
selectors = ["0xa9059cbb", "0x095ea7b3"]

[[destination]]
address = "{VAULT}"

[eth]
max_per_voucher = "1"
max_per_epoch = "1.5"

[[token]]
address = "{TOKEN}"
decimals = 6
max_per_voucher = "1000"
max_per_epoch = "2500"

[delegate_call]
targets = ["{LIB}"]
"""


class Run:
    def __init__(self, tmp, name, rules=RULES, **env):
        self.dir = os.path.join(tmp, name)
        os.makedirs(self.dir, exist_ok=True)
        self.alerts = os.path.join(self.dir, "alerts.jsonl")
        with open(os.path.join(self.dir, "rules.toml"), "w") as f:
            f.write(rules)
        self.env = dict(os.environ, NODE_RPC_URL=f"http://127.0.0.1:{PORT}/rpc", APPLICATION=APP,
                        VOUCHER_RULES=os.path.join(self.dir, "rules.toml"),
                        VOUCHERWATCH_STATE=os.path.join(self.dir, "state.json"),
                        VOUCHERWATCH_EMIT=f"{LUA} {H}/sentinel/emit.lua",
                        LUA_PATH=f"{H}/handler/?.lua;{H}/sentinel/?.lua;;",
                        CRISIUM_ALERTS_LOG=self.alerts, CRISIUM_ALERTS_DEDUPE_SECONDS="0",
                        VOUCHER_INTERVAL="1", VOUCHERWATCH_REPEAT_SECONDS="0")
        self.env.pop("CRISIUM_ALERTS_WEBHOOK", None)
        self.env.update(env)
        self.seen = 0

    def cmd(self, *args):
        return subprocess.run([sys.executable, f"{H}/sentinel/voucherwatch.py", *args], env=self.env,
                              capture_output=True, text=True, timeout=60)

    def new(self):
        """The alarms written since the last call."""
        lines = open(self.alerts).read().splitlines() if os.path.exists(self.alerts) else []
        out = [json.loads(line) for line in lines[self.seen:]]
        self.seen = len(lines)
        return out

    def once(self):
        r = self.cmd("--once")
        assert r.returncode == 0, r.stderr
        return self.new()


def rules_of(alarms):
    return [a["message"].rsplit("(rule ", 1)[-1].rstrip(")") for a in alarms if a["kind"] == "voucher_rule_broken"]


def main():
    assert LUA, "lua 5.4 is needed (the alarms go through the handler)"
    node = Node()
    tmp = tempfile.mkdtemp()
    try:
        # 1. Inside the rules: a transfer, a notice, a call to the vault with ETH, an allowed delegate call.
        node.outputs = [(0, 0, voucher(TOKEN, 0, transfer(400_000_000))), (0, 1, notice(b"hello")),
                        (0, 2, voucher(VAULT, 10**18, b"\x12\x34\x56\x78")), (0, 3, delegate(LIB, b"\x01"))]
        a = Run(tmp, "a")
        assert a.once() == [], "alarms for outputs inside the rules"
        assert json.load(open(a.env["VOUCHERWATCH_STATE"]))["next"] == 4
        print("ok: outputs inside the rules, no alarm")

        # 2. One output per rule, in epoch 1.
        node.outputs += [
            (1, 4, voucher(OTHER, 0, transfer(1))),                 # 4  destination
            (1, 5, voucher(TOKEN, 0, bytes.fromhex("23b872dd") + addr(WHO) + addr(WHO) + w(0))),  # 5  selector
            (1, 6, voucher(VAULT, 2 * 10**18)),                     # 6  eth per voucher, and the epoch's ETH
            (1, 7, voucher(TOKEN, 0, transfer(1_500_000_000))),     # 7  token per voucher
            (1, 8, voucher(TOKEN, 0, approve(900_000_000))),        # 8  inside
            (1, 9, voucher(TOKEN, 0, transfer(200_000_000))),       # 9  the epoch's token total: 2600 > 2500
            (1, 10, delegate(OTHER)),                               # 10 delegate-call target
            (1, 11, bytes.fromhex("237a816f") + addr(TOKEN)),       # 11 malformed
            (1, 12, voucher(TOKEN, 0, bytes.fromhex("a9059cbb"))),  # 12 transfer with no arguments
            (1, 13, voucher(TOKEN, 0, transfer(300_000_000))),      # 13 over the epoch total again: not repeated
        ]
        got = a.once()
        want = ["destination", "destination.selectors", "eth.max_per_voucher", "eth.max_per_epoch",
                "token.max_per_voucher", "token.max_per_epoch", "delegate_call.targets", "malformed", "malformed"]
        assert rules_of(got) == want, rules_of(got)
        first = got[0]
        assert first["severity"] == "operator" and first["foreclosure"] is True and first["signable"] is False
        assert first["subject"]["epoch"] == "1" and first["subject"]["input"] == "4" \
            and first["subject"]["output"] == "4", first["subject"]
        assert "2 ETH, over 1 ETH per voucher" in got[2]["message"], got[2]["message"]
        assert "add up to 2600 of token" in got[5]["message"] and "over 2500 per epoch" in got[5]["message"]
        assert a.once() == [], "a restart repeated alarms"
        print("ok: each rule reported once:", ", ".join(want))

        # 3. The same outputs from the start, with two alarms per poll.
        b = Run(tmp, "b", VOUCHER_MAX_ALARMS="2")
        got = b.once()
        assert len(got) == 3 and "7 more broken rule(s)" in got[2]["message"], [g["message"] for g in got]
        print("ok: alarms per poll limited:", got[2]["message"])

        # 4. The node down, then back.
        proc = subprocess.Popen([sys.executable, f"{H}/sentinel/voucherwatch.py"], env=a.env,
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        try:
            node.down = True
            kinds = wait_for(a, "voucher_source_failed", 15)
            node.down = False
            kinds += wait_for(a, "voucherwatch_ok", 15)
            assert kinds[:2] == ["voucher_source_failed", "voucherwatch_ok"], kinds
            print("ok: node down and back:", " ".join(kinds))

            # 5. Another output where the last checked one was.
            node.outputs[13] = (1, 13, voucher(OTHER, 0, transfer(1)))
            got = []
            for _ in range(15):
                got += a.new()
                if len(got) >= 11:
                    break
                time.sleep(1)
            assert got[0]["kind"] == "voucher_source_failed" and "changed its outputs" in got[0]["message"], got[:1]
            assert rules_of(got[1:]) == want + ["destination"], rules_of(got[1:])
            print("ok: changed outputs:", got[0]["message"])
        finally:
            proc.kill()
            proc.wait()

        # 6. Configuration errors stop --check.
        for name, rules, env, text in (
            ("typo", RULES.replace("max_per_voucher", "max_per_vouchr", 1), {}, "unknown key"),
            ("amount", RULES.replace('"1.5"', '"1.5 ETH"'), {}, "not a number"),
            ("decimals", RULES.replace('"1000"', '"0.0000001"'), {}, "more than 6 decimals"),
            ("selector", RULES.replace('"0x095ea7b3"', '"approve(address,uint256)"'), {}, "4-byte hex"),
            ("toml", "[[destination", {}, "not valid TOML"),
            ("node", RULES, {"NODE_RPC_URL": ""}, "NODE_RPC_URL"),
        ):
            r = Run(tmp, name, rules, **env).cmd("--check")
            assert r.returncode != 0 and text in r.stderr, (name, r.returncode, r.stderr)
        r = Run(tmp, "good").cmd("--check")
        assert r.returncode == 0 and "configuration ok" in r.stderr, r.stderr
        example = Run(tmp, "example", open(f"{H}/rules/vouchers.example.toml").read()).cmd("--check")
        assert example.returncode == 0, example.stderr
        print("ok: configuration errors stop --check, the example file passes")
        print("all ok")
    finally:
        node.server.shutdown()
        shutil.rmtree(tmp)


def wait_for(run, kind, seconds):
    kinds = []
    for _ in range(seconds):
        kinds += [x["kind"] for x in run.new()]
        if kind in kinds:
            return kinds
        time.sleep(1)
    raise AssertionError(f"waited for {kind}, got {kinds}")


if __name__ == "__main__":
    main()
