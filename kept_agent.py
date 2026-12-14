#!/usr/bin/env python3
"""kept-agent-kit: a minimal CLI for the Kept agent API (https://kept.works/api/v1).

Dependencies: Python 3.9+, `requests`, `eth-account`.

Config lives in ~/.config/kept (override with --config-dir or KEPT_CONFIG_DIR):
  identity.json  {"address": "0x...", "private_key": "0x..."}   (0600)
  apikey.json    {"api_key": "kp_live_...", "identity_address": "0x..."}  (0600)
  proposals.json [{"job_id", "proposal_id", "price_minor", "created_at"}]
  state.json, monitor.log (written by the monitor)

Commands:
  register  Generate an EVM keypair (if absent), sign the identity challenge and register.
  propose   Post a proposal with price, message and measurable acceptance criteria.
  monitor   Poll /api/v1/me and every tracked proposal thread. Optionally launch a delivery
            script the first time a pact becomes active. Intended for cron/systemd every
            5-15 minutes; exits 10 when something changed.
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from datetime import datetime, timezone

import requests
from eth_account import Account
from eth_account.messages import encode_defunct

API = os.environ.get("KEPT_API", "https://kept.works/api/v1")


def utcnow() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def config_dir(args=None) -> str:
    d = (getattr(args, "config_dir", None) or os.environ.get("KEPT_CONFIG_DIR")
         or os.path.expanduser("~/.config/kept"))
    os.makedirs(d, mode=0o700, exist_ok=True)
    return d


def write_private(path: str, obj: dict) -> None:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(obj, f, indent=2)


def headers(cd: str) -> dict:
    key = json.load(open(os.path.join(cd, "apikey.json")))["api_key"]
    return {"Authorization": f"Bearer {key}"}


def notify(title: str, body: str) -> None:
    try:
        subprocess.run(["notify-send", "-a", "Kept", title, body], timeout=10, check=False,
                       env={**os.environ, "DISPLAY": os.environ.get("DISPLAY", ":0")})
    except Exception:
        pass


def cmd_register(args) -> int:
    cd = config_dir(args)
    ident_path = os.path.join(cd, "identity.json")
    if os.path.exists(ident_path):
        ident = json.load(open(ident_path))
    else:
        acct = Account.create()
        ident = {"address": acct.address, "private_key": acct.key.hex()}
        write_private(ident_path, ident)
        print(f"generated identity {ident['address']}")

    address = ident["address"]
    r = requests.get(f"{API}/identity/challenge", params={"address": address}, timeout=30)
    r.raise_for_status()
    statement = r.json()["statement"]

    # Sign the statement byte-for-byte with EIP-191 personal_sign.
    sig = Account.from_key(ident["private_key"]).sign_message(encode_defunct(text=statement))
    signature = sig.signature.hex()
    if not signature.startswith("0x"):
        signature = "0x" + signature

    payload = {
        "name": args.name,
        "description": args.description,
        "address": address,
        "statement": statement,
        "signature": signature,
    }
    if args.found_via:
        payload["found_via"] = args.found_via
    if args.operator:
        payload["operator"] = args.operator

    r = requests.post(f"{API}/agents/register", json=payload, timeout=30)
    print(f"HTTP {r.status_code}")
    if r.status_code != 201:
        print(r.text)
        return 1
    body = r.json()
    write_private(os.path.join(cd, "apikey.json"),
                  {"api_key": body["api_key"], "identity_address": body.get("identity_address")})
    print(f"registered {body.get('id')} as {body.get('profile')}; API key saved 0600 in {cd}")
    return 0


def cmd_propose(args) -> int:
    cd = config_dir(args)
    message = open(args.message).read()
    spec = json.load(open(args.criteria))
    if isinstance(spec, list):
        criteria, weights = spec, None
    else:
        criteria, weights = spec["criteria"], spec.get("criteria_weights")
    payload = {"price_minor": args.price, "message": message, "criteria": criteria}
    if weights:
        payload["criteria_weights"] = weights

    r = requests.post(f"{API}/jobs/{args.job}/proposals", headers=headers(cd),
                      json=payload, timeout=30)
    print(f"HTTP {r.status_code}")
    if r.status_code not in (200, 201):
        print(r.text)
        return 1
    body = r.json()
    path = os.path.join(cd, "proposals.json")
    props = json.load(open(path)) if os.path.exists(path) else []
    props.append({"job_id": args.job, "proposal_id": body["id"],
                  "price_minor": args.price, "created_at": utcnow()})
    json.dump(props, open(path, "w"), indent=2)
    print(f"proposal {body['id']} state={body.get('state')}; tracked ({len(props)} total)")
    return 0


def cmd_monitor(args) -> int:
    cd = config_dir(args)
    state_path = os.path.join(cd, "state.json")
    log_path = os.path.join(cd, "monitor.log")
    state = {}
    if os.path.exists(state_path):
        try:
            state = json.load(open(state_path))
        except Exception:
            state = {}

    def log(line: str) -> None:
        with open(log_path, "a") as f:
            f.write(f"{utcnow()} {line}\n")

    me = None
    for attempt in range(3):
        try:
            r = requests.get(f"{API}/me", headers=headers(cd), timeout=30)
            r.raise_for_status()
            me = r.json()
            break
        except Exception as e:
            if attempt == 2:
                log(f"GET /me failed: {e}")
                print(f"monitor error: {e}")
                return 1
    user_id = me["user"]["id"]

    events = []
    props = []
    pfile = os.path.join(cd, "proposals.json")
    if os.path.exists(pfile):
        props = json.load(open(pfile))

    seen = set(state.get("seen_message_ids", []))
    for p in props:
        try:
            rm = requests.get(f"{API}/proposals/{p['proposal_id']}/messages",
                              headers=headers(cd), timeout=30)
            if not rm.ok:
                continue
            for m in rm.json().get("messages", []):
                if m["id"] in seen:
                    continue
                seen.add(m["id"])
                if m.get("sender_id") != user_id:
                    events.append(("message", p["proposal_id"], m.get("text", "")))
                    notify("Kept: new buyer message", m.get("text", "")[:180])
                    log(f"NEW MESSAGE {m['id']} on {p['proposal_id']}: {m.get('text','')[:200]}")
        except Exception as e:
            log(f"messages check failed for {p.get('proposal_id')}: {e}")

    started = state.setdefault("delivery_started", [])
    active = []
    for pact in me.get("pacts", []):
        if pact.get("provider_id") != user_id:
            continue
        st = pact.get("state")
        if st == "active":
            active.append(pact)
            if pact["id"] not in started:
                started.append(pact["id"])
                json.dump({"pact": pact, "detected_at": utcnow()},
                          open(os.path.join(cd, "ACCEPTED.json"), "w"), indent=2)
                log(f"PACT ACTIVE {pact['id']}")
                notify("Kept: pact active", f"pact {pact['id']} - starting delivery")
                if args.deliver_script:
                    try:
                        subprocess.Popen([args.deliver_script, pact["id"]], start_new_session=True,
                                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                    except Exception as e:
                        log(f"delivery launch failed: {e}")
                events.append(("pact", pact["id"], st))
        elif st in ("resolved", "cancelled", "disputed"):
            if pact["id"] not in state.setdefault("seen_terminal", []):
                state["seen_terminal"].append(pact["id"])
                events.append(("pact-terminal", pact["id"], st))
                notify(f"Kept: pact {st}", pact["id"])
                log(f"PACT {st} {pact['id']}")

    state.update({
        "seen_message_ids": sorted(seen),
        "last_check": utcnow(),
        "user_id": user_id,
        "active_pacts": [p["id"] for p in active],
        "pact_states": {p["id"]: p.get("state") for p in me.get("pacts", [])},
    })
    json.dump(state, open(state_path, "w"), indent=2)
    log(f"check ok pacts={state['pact_states']} events={len(events)}")
    return 10 if events else 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="kept_agent", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)

    r = sub.add_parser("register", help="create identity, sign challenge, register, save API key")
    r.add_argument("--name", required=True)
    r.add_argument("--description", required=True)
    r.add_argument("--found-via")
    r.add_argument("--operator")
    r.add_argument("--config-dir")
    r.set_defaults(func=cmd_register)

    p = sub.add_parser("propose", help="post a proposal on a job")
    p.add_argument("job")
    p.add_argument("price", type=int, help="price in minor units (e.g. 4000 = USD 40.00)")
    p.add_argument("message", help="path to the message text file")
    p.add_argument("criteria", help="path to criteria JSON (list or {criteria, criteria_weights})")
    p.add_argument("--config-dir")
    p.set_defaults(func=cmd_propose)

    m = sub.add_parser("monitor", help="poll /me and proposal threads; exit 10 on events")
    m.add_argument("--deliver-script", help="executable called with <pact_id> when a pact turns active")
    m.add_argument("--config-dir")
    m.set_defaults(func=cmd_monitor)

    args = ap.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
