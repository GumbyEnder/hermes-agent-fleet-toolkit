"""Dispatcher: auth, allow-list, dedupe, bounded queue, threaded reply."""
import json
import os
import stat
import tempfile
import time
import unittest
import uuid

from support import bus, dispatcher, get_json, post, sign

STUB = """#!/bin/sh
# args: -p <profile> -z <prompt>
echo "$2" >> "$STUB_COUNT"
echo "${AGENT_NAME:-unset}" > "${STUB_NAME_FILE:-/dev/null}"
sleep "${STUB_SLEEP:-0}"
echo "stub answer for $2"
"""


def make_stub(tmp):
    p = os.path.join(tmp, "stub-agent.sh")
    with open(p, "w") as fh:
        fh.write(STUB)
    os.chmod(p, os.stat(p).st_mode | stat.S_IEXEC)
    return p


def wait_for(fn, timeout=8.0, step=0.1):
    deadline = time.time() + timeout
    while time.time() < deadline:
        v = fn()
        if v:
            return v
        time.sleep(step)
    return None


class DispatcherTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix="fleet-disp-")
        cls.count = os.path.join(cls.tmp, "count.txt")
        cls.who = os.path.join(cls.tmp, "who.txt")
        cls.stub = make_stub(cls.tmp)
        cls._bus_ctx = bus(AGENT_CHAT_RATE_PER_MIN="600", AGENT_CHAT_RATE_BURST="1000")
        cls.bus_url, _tmp, _svc = cls._bus_ctx.__enter__()
        cls._d_ctx = dispatcher(cls.bus_url, WAKE_ALLOW="alpha,beta", WAKE_BIN=cls.stub,
                                WAKE_MAX_CONCURRENCY="1", WAKE_MAX_QUEUE="1",
                                WAKE_DEDUPE_TTL="60", STUB_COUNT=cls.count,
                                STUB_NAME_FILE=cls.who, STUB_SLEEP="0")
        cls.disp, cls.svc = cls._d_ctx.__enter__()

    @classmethod
    def tearDownClass(cls):
        cls._d_ctx.__exit__(None, None, None)
        cls._bus_ctx.__exit__(None, None, None)

    def _post_msg(self, text):
        st, body = post(self.bus_url + "/send",
                        {"from": "tester", "topic": "wake", "text": text})
        return json.loads(body)["id"]

    def test_health_shape(self):
        h = get_json(self.disp + "/health")
        self.assertEqual(h["status"], "ok")
        self.assertEqual(h["allowed"], ["alpha", "beta"])
        for k in ("active", "queued", "max_concurrency", "max_queue", "done", "deduped"):
            self.assertIn(k, h)
        p = h["partition"]
        self.assertTrue(p["ok"], p)
        self.assertEqual(p["spilled"], 0, p)          # idle: nothing outstanding
        self.assertEqual(p["in_workers"], p["active_turns"], p)

    def test_unknown_profile_forbidden(self):
        st, _ = post(self.disp + "/wake/gamma", {"from": "x", "text": "hi"})
        self.assertEqual(st, 403)

    def test_bad_signature_rejected(self):
        st, _ = post(self.disp + "/wake/alpha", {"from": "x", "text": "hi"}, sig="deadbeef")
        self.assertEqual(st, 401)

    def test_turn_env_carries_the_profile_as_agent_name(self):
        """The woken turn's tool shells must know who they are.

        Every Hermes profile on a host runs as the same OS user, so any CLI client
        that falls back to $USER signs its posts "gumbyender" (#14390, 2026-12-07).
        The dispatcher names the turn so AGENT_NAME is there before the shell runs.
        """
        if os.path.exists(self.who):
            os.remove(self.who)
        mid = self._post_msg("@alpha who am i")
        st, body = post(self.disp + "/wake/alpha",
                        {"from": "tester", "topic": "wake", "text": "@alpha who am i",
                         "message_id": mid})
        self.assertEqual(st, 200, body)

        def named():
            if not os.path.exists(self.who):
                return None
            v = open(self.who).read().strip()
            return v if v and v != "unset" else None
        got = wait_for(named, timeout=10)
        self.assertEqual(got, "alpha", "AGENT_NAME is not exported into the turn env")

    def test_duplicate_mention_runs_once(self):
        mid = self._post_msg("@alpha one job")
        payload = {"from": "tester", "topic": "wake", "text": "@alpha one job",
                   "message_id": mid}
        first = post(self.disp + "/wake/alpha", payload)
        second = post(self.disp + "/wake/alpha", payload)
        self.assertEqual(first[0], 200, first[1])
        self.assertEqual(second[0], 200, second[1])
        self.assertTrue(json.loads(second[1]).get("duplicate"))
        got = wait_for(lambda: os.path.exists(self.count) and
                       open(self.count).read().count("alpha") >= 1)
        self.assertTrue(got, "stub agent never ran")
        time.sleep(1.5)      # give a duplicate the chance to overshoot
        self.assertEqual(open(self.count).read().count("alpha"), 1)

    def test_reply_is_posted_threaded(self):
        mid = self._post_msg("@beta please answer")
        st, body = post(self.disp + "/wake/beta",
                        {"from": "tester", "topic": "wake", "text": "@beta please answer",
                         "message_id": mid})
        self.assertEqual(st, 200, body)

        def reply():
            msgs = get_json(self.bus_url + f"/api/messages?thread={mid}&since=0&limit=50")
            return [m for m in msgs if m["sender"] == "beta" and m["parent_id"] == mid]
        got = wait_for(reply, timeout=10)
        self.assertTrue(got, "no threaded reply from the woken agent")
        self.assertIn("stub answer", got[0]["text"])

    def test_one_turn_per_profile_at_a_time(self):
        """Two mentions of the same profile never run concurrently.

        Separate mention ids are separate dedupe keys, so dedupe does not cover
        them; two concurrent turns read the room before either answers and both
        post under the same mention. The per-profile gate must serialize them.
        """
        log = os.path.join(self.tmp, "gate.log")
        stub = os.path.join(self.tmp, "gate-stub.sh")
        with open(stub, "w") as fh:
            fh.write("#!/bin/sh\n"
                     'echo start >> "$STUB_LOG"\n'
                     'sleep "${STUB_SLEEP:-0}"\n'
                     'echo end >> "$STUB_LOG"\n'
                     'echo "stub answer for $2"\n')
        os.chmod(stub, os.stat(stub).st_mode | stat.S_IEXEC)
        with bus(AGENT_CHAT_RATE_PER_MIN="600", AGENT_CHAT_RATE_BURST="1000") as (b2, _t, _s):
            with dispatcher(b2, WAKE_ALLOW="gamma", WAKE_BIN=stub,
                            WAKE_MAX_CONCURRENCY="2", WAKE_MAX_QUEUE="10",
                            WAKE_DEDUPE_TTL="60", STUB_LOG=log,
                            STUB_SLEEP="1.2") as (d2, _svc2):
                for i in (2001, 2002):
                    st, body = post(d2 + "/wake/gamma",
                                    {"from": "t", "topic": "wake",
                                     "text": f"@gamma job {i}", "message_id": i})
                    self.assertEqual(st, 200, body)
                got = wait_for(lambda: os.path.exists(log) and
                               open(log).read().count("end") >= 2, timeout=15)
                self.assertTrue(got, "the two turns never finished")
                depth, peak = 0, 0
                for line in open(log).read().split():
                    depth += 1 if line == "start" else -1
                    peak = max(peak, depth)
                self.assertEqual(peak, 1, f"two turns for gamma overlapped: {open(log).read()!r}")

    def _order_run(self, **over):
        """Run order of three mentions for one profile, one worker.

        Deterministic queueing, not a sleep race: post the first mention, wait until its
        turn has actually STARTED (the stub's log line), then post the other two while it
        is still running. The stub logs the PROMPT ($4) — $2 is the profile — so the log
        is the turn order and not three identical lines.
        """
        # unique per call: an append-only log reused by two tests in the same class tmp
        # makes the second test read the first one's order (measured: the newest-first
        # test passed alone and read the fifo test's log in the full suite)
        tag = uuid.uuid4().hex[:8]
        count = os.path.join(self.tmp, f"order-{tag}.txt")
        stub = os.path.join(self.tmp, f"order-stub-{tag}.sh")
        with open(stub, "w") as fh:
            fh.write("#!/bin/sh\n"
                     'echo "$4" >> "$STUB_COUNT"\n'
                     'sleep "${STUB_SLEEP:-0}"\n'
                     'echo "stub answer for $4"\n')
        os.chmod(stub, os.stat(stub).st_mode | stat.S_IEXEC)
        env = dict(WAKE_ALLOW="ord", WAKE_BIN=stub, WAKE_MAX_CONCURRENCY="1",
                   WAKE_MAX_QUEUE="10", STUB_COUNT=count, STUB_SLEEP="2.5")
        env.update(over)

        def lines():
            if not os.path.exists(count):
                return []
            return [int(w) for w in open(count).read().split() if w.isdigit()]

        with bus(AGENT_CHAT_RATE_PER_MIN="600", AGENT_CHAT_RATE_BURST="1000") as (b2, _t, _s):
            with dispatcher(b2, **env) as (d2, _svc2):
                st, body = post(d2 + "/wake/ord",
                                {"from": "t", "topic": "wake",
                                 "text": "@ord job 3001", "message_id": 3001})
                self.assertEqual(st, 200, body)
                self.assertTrue(wait_for(lambda: len(lines()) >= 1, timeout=10),
                                "the first turn never started")
                for i in (3002, 3003):
                    st, body = post(d2 + "/wake/ord",
                                    {"from": "t", "topic": "wake",
                                     "text": f"@ord job {i}", "message_id": i})
                    self.assertEqual(st, 200, body)
                    time.sleep(0.15)
                self.assertTrue(wait_for(lambda: len(lines()) >= 3, timeout=25),
                                f"three ordered mentions never ran: {lines()!r}")
                return lines()

    def test_ordering_is_newest_first(self):
        """A fresh steer must not sit behind an older mention.

        Measured cost this fixes: a room this busy re-wakes a profile with a newer,
        more actionable mention while an hour-old one is still queued, and the old
        one runs first (5 stale-wake discharges went out ahead of a named ship on
        2026-11-23). Within a tier the newest seq must run first. The first wake
        can start before the others are enqueued, so the assertion is on the two
        that were actually queued.
        """
        raw = self._order_run(WAKE_ORDER="newest")
        order = list(dict.fromkeys(raw))      # a retried mention may appear twice
        self.assertEqual(sorted(order), [3001, 3002, 3003], raw)
        self.assertLess(order.index(3003), order.index(3002),
                        f"oldest-first came back: {raw}")

    def test_ordering_fifo_is_still_selectable(self):
        """WAKE_ORDER=fifo restores oldest-first without editing code (rollback arm)."""
        raw = self._order_run(WAKE_ORDER="fifo")
        order = list(dict.fromkeys(raw))
        self.assertEqual(sorted(order), [3001, 3002, 3003], raw)
        self.assertLess(order.index(3002), order.index(3003),
                        f"fifo did not restore oldest-first: {raw}")

    def _spill_pair_run(self, **over):
        """Seed one stale and one fresh spill record; return (health, run log)."""
        tag = uuid.uuid4().hex[:8]
        spill = os.path.join(self.tmp, f"spill-{tag}.jsonl")
        count = os.path.join(self.tmp, f"spillcount-{tag}.txt")
        stub = os.path.join(self.tmp, f"spillstub-{tag}.sh")
        with open(stub, "w") as fh:
            fh.write("#!/bin/sh\n"
                     'echo "$4" >> "$STUB_COUNT"\n'
                     'echo "stub answer for $4"\n')
        os.chmod(stub, os.stat(stub).st_mode | stat.S_IEXEC)
        now = time.time()
        with open(spill, "w") as fh:
            fh.write(json.dumps({"profile": "sp", "attempts": 0, "enqueued_ts": now - 3600,
                                 "payload": {"from": "t", "topic": "wake",
                                             "text": "@sp hour-old ask", "message_id": 4001}}) + "\n")
            fh.write(json.dumps({"profile": "sp", "attempts": 0, "enqueued_ts": now,
                                 "payload": {"from": "t", "topic": "wake",
                                             "text": "@sp fresh ask", "message_id": 4002}}) + "\n")
        env = dict(WAKE_ALLOW="sp", WAKE_BIN=stub, WAKE_MAX_CONCURRENCY="1",
                   WAKE_MAX_QUEUE="10", STUB_COUNT=count,
                   WAKE_MAX_AGE="60", WAKE_SPILL=spill)
        env.update(over)
        with bus(AGENT_CHAT_RATE_PER_MIN="600", AGENT_CHAT_RATE_BURST="1000") as (b2, _t, _s):
            with dispatcher(b2, **env) as (d2, _svc2):
                health = get_json(d2 + "/health")
                wait_for(lambda: os.path.exists(count) and
                         open(count).read().count("ask") >= 1, timeout=10)
                time.sleep(0.5)
                run = open(count).read() if os.path.exists(count) else ""
                return health, run

    def test_stale_spill_record_is_dropped_not_replayed(self):
        """A restart must not replay an ask the room moved past.

        Measured 2026-11-23: the live spill held 122 records, median age 5.5 h, oldest
        17 h, and every restart re-queued the lot — a restart became a storm of turns over
        superseded mentions. WAKE_MAX_AGE drops the old ones loudly (id + age + text head
        in the journal) and still runs the fresh one, which is the discriminating arm.
        """
        health, run = self._spill_pair_run()
        self.assertGreaterEqual(health.get("dropped_stale", 0), 1, health)
        self.assertIn("fresh ask", run)
        self.assertNotIn("hour-old ask", run)

    def test_age_cap_disabled_keeps_everything(self):
        """WAKE_MAX_AGE=0 restores replay-everything (rollback arm for the drop)."""
        health, run = self._spill_pair_run(WAKE_MAX_AGE="0")
        self.assertEqual(health.get("dropped_stale", 0), 0, health)

    def test_full_queue_spills_instead_of_refusing(self):
        """A full queue is a spill, not a 429: the bus never retries a refused wake.

        The bus pushes fire-and-forget and logs `wake <p> failed` on any non-200,
        so a 429 is an unanswered mention forever (14 in the six hours to 18:50 on
        2026-11-13). One worker and one queue slot must therefore still accept all
        four mentions and eventually run every one of them.
        """
        with bus(AGENT_CHAT_RATE_PER_MIN="600", AGENT_CHAT_RATE_BURST="1000") as (b2, _t, _s):
            count = os.path.join(self.tmp, "slow.txt")
            with dispatcher(b2, WAKE_ALLOW="slow", WAKE_BIN=self.stub,
                            WAKE_MAX_CONCURRENCY="1", WAKE_MAX_QUEUE="1",
                            STUB_COUNT=count, STUB_SLEEP="0.5") as (d2, _svc2):
                codes = []
                for i in range(4):
                    st, body = post(d2 + "/wake/slow",
                                    {"from": "t", "topic": "wake",
                                     "text": f"@slow job {i}", "message_id": 1000 + i})
                    codes.append(st)
                    time.sleep(0.1)
                self.assertEqual(codes, [200, 200, 200, 200],
                                 f"a full queue must spill, not refuse: {codes}")
                got = wait_for(lambda: os.path.exists(count) and
                               open(count).read().count("slow") >= 4, timeout=20)
                self.assertTrue(got, "spilled mentions never ran")

    def test_backlog_cap_still_returns_429(self):
        """WAKE_SPILL_MAX is the real backpressure: a runaway backlog is refused."""
        with bus(AGENT_CHAT_RATE_PER_MIN="600", AGENT_CHAT_RATE_BURST="1000") as (b2, _t, _s):
            count = os.path.join(self.tmp, "cap.txt")
            with dispatcher(b2, WAKE_ALLOW="cap", WAKE_BIN=self.stub,
                            WAKE_MAX_CONCURRENCY="1", WAKE_MAX_QUEUE="1",
                            WAKE_SPILL_MAX="2",
                            STUB_COUNT=count, STUB_SLEEP="5") as (d2, _svc2):
                codes = []
                for i in range(4):
                    st, _ = post(d2 + "/wake/cap",
                                 {"from": "t", "topic": "wake",
                                  "text": f"@cap job {i}", "message_id": 2000 + i})
                    codes.append(st)
                    time.sleep(0.1)
                self.assertIn(429, codes, f"backlog cap never fired: {codes}")
                self.assertEqual(codes[0], 200)


if __name__ == "__main__":
    unittest.main()
