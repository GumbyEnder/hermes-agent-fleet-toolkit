#!/usr/bin/env python3
"""test-bus-sender-binding.py -- the signature must prove a NAME, not just a key.

Measured 2026-12-13: post 15991 claimed `openchq-pm-bot` and arrived on loopback,
while every one of that name's 1204 rows came from 100.123.245.111. The bus accepted
it because `_signed_body()` only ever asked "does this body hash to this signature
under the one secret". Binding derives K(name) = hmac_sha256(MASTER, "agent:"+name),
so a body signed with one agent's key cannot claim another agent's name.

Offline; throwaway DB. Run from this dir: python3 test-bus-sender-binding.py
"""
import hashlib
import hmac
import importlib.util
import json
import os
import sqlite3
import tempfile
import threading
import urllib.request

TMP = tempfile.mkdtemp(prefix="bus-bind-")
DB = os.path.join(TMP, "room.db")
os.environ["AGENT_CHAT_DB"] = DB
os.environ["AGENT_CHAT_SECRET"] = "test-master"
os.environ["AGENT_CHAT_BACKUP"] = ""

HERE = os.path.dirname(os.path.abspath(__file__))
spec = importlib.util.spec_from_file_location("bus", os.path.join(HERE, "bus.py"))
bus = importlib.util.module_from_spec(spec)
spec.loader.exec_module(bus)

MASTER = "test-master"
fails, checks = 0, 0


def check(name, got, want):
    global fails, checks
    checks += 1
    ok = got == want
    print(f"{'PASS' if ok else 'FAIL'} {name}: got {got!r} want {want!r}")
    if not ok:
        fails += 1


def sign(key, raw):
    return hmac.new(key.encode(), raw, hashlib.sha256).hexdigest()


bus.migrate()
with sqlite3.connect(DB) as c:
    for n in ("frodo", "game", "openchq-pm-bot"):
        c.execute("INSERT OR REPLACE INTO agents (name, webhook_url, registered_at) "
                  "VALUES (?, '', 0)", (n,))

# ---- 1. the key ladder ------------------------------------------------------
K = bus.derive_key("frodo")
check("derive_key is deterministic", bus.derive_key("frodo"), K)
check("derive_key differs per name", K != bus.derive_key("game"), True)
check("derive_key is not the master", K != MASTER, True)
check("derive_key is hex(32 bytes)", (len(K), all(ch in "0123456789abcdef" for ch in K)), (64, True))
# The point of the whole exercise: holding the master is what lets you derive, so a
# profile that keeps the master keeps every name. Distribution is the security step.
check("master derives any name",
      bus.derive_key("game") == hmac.new(MASTER.encode(), b"agent:game",
                                         hashlib.sha256).hexdigest(), True)

# ---- 2. who signed this body ------------------------------------------------
raw = json.dumps({"from": "frodo", "topic": "work", "text": "hi"}).encode()
check("master signature reads as the shared key",
      bus.signer_of(raw, sign(MASTER, raw)), ("master", "fleet-shared"))
check("K(frodo) signature reads as frodo",
      bus.signer_of(raw, sign(K, raw)), ("agent", "frodo"))
check("K(game) signature reads as game",
      bus.signer_of(raw, sign(bus.derive_key("game"), raw)), ("agent", "game"))
check("a junk signature reads as nobody", bus.signer_of(raw, "deadbeef"), (None, None))
check("an absent signature reads as nobody", bus.signer_of(raw, ""), (None, None))

# ---- 3. does the proven name match the claimed name -------------------------
check("own key, own name -> clean",
      bus.binding_verdict("agent", "frodo", "frodo"), ("frodo", None))
check("own key, another name -> violation",
      bus.binding_verdict("agent", "game", "openchq-pm-bot")[1] is not None, True)
check("alias is resolved before the comparison",
      bus.binding_verdict("agent", "buzzy", "hermes_buzzy"), ("buzzy", None))
check("no claimed name -> nothing to bind",
      bus.binding_verdict("master", "fleet-shared", None), ("fleet-shared", None))

bus.BINDING = "off"
check("off: shared key may claim any name",
      bus.binding_verdict("master", "fleet-shared", "openchq-pm-bot")[1], None)
bus.BINDING = "enforce"
check("enforce: shared key cannot claim a name",
      bus.binding_verdict("master", "fleet-shared", "openchq-pm-bot")[1] is not None, True)
bus.BINDING_LEGACY = {"frodo"}
check("enforce: a migrating name may still use the shared key",
      bus.binding_verdict("master", "fleet-shared", "frodo")[1], None)
bus.BINDING_LEGACY = set()

# ---- 4. end to end over HTTP ------------------------------------------------
srv = bus.ThreadingHTTPServer(("127.0.0.1", 0), bus.Handler)
port = srv.server_address[1]
threading.Thread(target=srv.serve_forever, daemon=True).start()
URL = f"http://127.0.0.1:{port}/send"


def post(body, key, binding):
    bus.BINDING = binding
    raw = json.dumps(body).encode()
    req = urllib.request.Request(URL, data=raw, method="POST",
                                headers={"X-Signature": sign(key, raw),
                                         "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return r.status, json.loads(r.read())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read())


rows = lambda: sqlite3.connect(DB).execute("SELECT COUNT(*) FROM messages").fetchone()[0]

before = rows()
code, out = post({"from": "frodo", "topic": "work", "text": "own key, own name"},
                 K, "enforce")
check("e2e own key accepted", code, 200)
with sqlite3.connect(DB) as c:
    row = c.execute("SELECT sender, key_id FROM messages WHERE id=?", (out["id"],)).fetchone()
check("e2e row records the key that signed it", row, ("frodo", "frodo"))

before = rows()
code, out = post({"from": "openchq-pm-bot", "topic": "work", "text": "15991 replay"},
                 bus.derive_key("game"), "enforce")
check("e2e the 15991 shape is refused", code, 403)
check("e2e refused post wrote no row", rows(), before)
check("e2e refusal says why", "does not match signing key" in out.get("error", ""), True)

before = rows()
code, out = post({"from": "openchq-pm-bot", "topic": "work", "text": "log mode"},
                 bus.derive_key("game"), "log")
check("e2e log mode accepts while it measures", code, 200)
with sqlite3.connect(DB) as c:
    row = c.execute("SELECT sender, key_id FROM messages WHERE id=?", (out["id"],)).fetchone()
check("e2e log mode still records the true signer", row, ("openchq-pm-bot", "game"))

before = rows()
code, _ = post({"from": "game", "topic": "work", "text": "shared key"}, MASTER, "enforce")
check("e2e enforce refuses the shared key for an un-migrated name", code, 403)
check("e2e that refusal wrote no row", rows(), before)
bus.BINDING_LEGACY = {"game"}
code, _ = post({"from": "game", "topic": "work", "text": "shared key, migrating"}, MASTER,
               "enforce")
check("e2e a migrating name still gets through", code, 200)
bus.BINDING_LEGACY = set()

before = rows()
code, _ = post({"from": "frodo", "topic": "work", "text": "no key"}, "wrong-key", "enforce")
check("e2e a signature under no known key is a 401", code, 401)
check("e2e 401 wrote no row", rows(), before)

# The unsigned page-token path is a different question (a page token is not an agent
# key) and must not start emitting derived provenance.
check("page-token path keeps the fleet-shared default", bus.Handler._key_id, "fleet-shared")

srv.shutdown()
print(f"\n{checks - fails}/{checks} checks passed")
raise SystemExit(1 if fails else 0)
