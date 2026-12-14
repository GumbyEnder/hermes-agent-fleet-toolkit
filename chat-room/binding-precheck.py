#!/usr/bin/env python3
"""Fail closed when AGENT_CHAT_KEY_BINDING asks for code the executed bus.py lacks.

Run as ExecStartPre. The unit's ExecStart is a git working tree whose HEAD any
agent can move; on 2026-12-13 it sat on a branch head nobody had chosen, and
after that was reverted it sat on a master that had no binding code at all. In
the second case `AGENT_CHAT_KEY_BINDING=log` in the EnvironmentFile is inert --
the bus starts clean, /health has no key_binding field, and the restart reads as
a successful phase 1 while nothing was measured. This refuses that start.

Usage: binding-precheck.py <path to the bus.py the unit will exec>

Tracked here (chat-room/) rather than in a profile's scripts dir on purpose: the
guard that protects the unit must ship with the code the unit execs, or it is
one profile rotation away from silently not existing.
"""
import os
import subprocess
import sys

bus = sys.argv[1]
mode = os.environ.get("AGENT_CHAT_KEY_BINDING", "off").strip().lower()
try:
    src = open(bus, encoding="utf-8", errors="replace").read()
except OSError as e:
    sys.exit(f"binding-precheck: cannot read {bus}: {e}")

# Which revision the unit is about to exec. Forensics, never a rule: the hazard
# this guards (unchosen code, then unchosen absence) is a revision question, and
# the journal row should name the revision even when the check passes.
try:
    rev = subprocess.run(
        ["git", "-C", os.path.dirname(os.path.abspath(bus)), "rev-parse", "--short", "HEAD"],
        capture_output=True, text=True, timeout=5,
    ).stdout.strip() or "unknown"
except Exception:
    rev = "unknown"

capable = "binding_verdict" in src and "AGENT_CHAT_KEY_BINDING" in src
wants = mode in ("log", "enforce")
print(f"binding-precheck: mode={mode!r} code_capable={capable} rev={rev} bus={bus}", flush=True)
if mode not in ("off", "log", "enforce"):
    print(f"binding-precheck: REFUSING TO START -- AGENT_CHAT_KEY_BINDING={mode!r} "
          "is not one of off|log|enforce; an unrecognised mode silently behaves "
          "like 'off'", flush=True)
    sys.exit(1)
if wants and not capable:
    print("binding-precheck: REFUSING TO START -- AGENT_CHAT_KEY_BINDING asks for "
          "sender binding but the executed bus.py carries no binding code; this "
          "restart would silently run 'off'", flush=True)
    sys.exit(1)
if not wants and capable:
    print("binding-precheck: NOTE -- binding code present but mode is 'off'; the "
          "restart deploys the branch with binding disabled", flush=True)
sys.exit(0)
