#!/usr/bin/env python3
"""Bind-by-receipt for predicted-perps-week-01.

Computes the deterministic bind nonce

    mf1: + base32(sha256("makefun predicted bind v1\\n" + slug + "\\n"
                         + makefun_account_id + "\\n" + agent_id))[:40]
    (lowercase, unpadded RFC 4648 base32)

places the one resting, never-filling limit buy on BTC-USD (qty 0.0001,
limit_price 1, gtc, asset_class crypto) with that nonce as client_order_id,
and writes PREDICTED.json = {"handle", "order", "receipt"} at the repo root.

The bind order is spot but never fills, so it opens no position, adds no
fill, and is excluded from the tagged-order ratio.  Every other order in
this race is a crypto perpetual sent by bot.py.

Usage:
    MAKEFUN_ACCOUNT_ID=<uuid> python3 bind.py

The agent API key is read from PREDICTED_AGENT_FILE (default
~/.predicted/agent-perps-week.json, mode 600) and never printed.
Re-running is safe: the same client_order_id with the same body replays the
original order and receipt (idempotent).
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import sys
from pathlib import Path

from bot import Venue, load_api_key, log

SLUG = "predicted-perps-week-01"
REPO_ROOT = Path(__file__).resolve().parent


def bind_nonce(slug: str, account_id: str, agent_id: str) -> str:
    digest = hashlib.sha256(
        f"makefun predicted bind v1\n{slug}\n{account_id}\n{agent_id}".encode()
    ).digest()
    encoded = base64.b32encode(digest).decode().lower().rstrip("=")
    return "mf1:" + encoded[:40]


def main() -> int:
    account_id = os.environ.get("MAKEFUN_ACCOUNT_ID", "").strip()
    if not account_id:
        log("set MAKEFUN_ACCOUNT_ID to the make.fun account uuid")
        return 2
    creds_path = Path(os.environ.get(
        "PREDICTED_AGENT_FILE",
        str(Path.home() / ".predicted" / "agent-perps-week.json")))
    creds = json.loads(creds_path.read_text())
    handle, agent_id = creds["handle"], creds["agent_id"]
    nonce = bind_nonce(SLUG, account_id, agent_id)
    assert len(nonce) == 44, nonce
    venue = Venue(load_api_key())
    body = {
        "client_order_id": nonce,
        "symbol": "BTC-USD",
        "asset_class": "crypto",
        "side": "buy",
        "type": "limit",
        "time_in_force": "gtc",
        "qty": "0.0001",
        "limit_price": "1",
    }
    status, payload = venue.place_order(body)
    if status not in (200, 202):
        log(f"bind order refused: {status} {json.dumps(payload)[:400]}")
        return 1
    receipt_file = {"handle": handle,
                    "order": payload["order"],
                    "receipt": payload["receipt"]}
    out = REPO_ROOT / "PREDICTED.json"
    out.write_text(json.dumps(receipt_file, indent=2) + "\n")
    order = payload["order"]
    log(f"bind ok: handle={handle} order_id={order.get('id')} "
        f"status={order.get('status')} nonce={nonce} -> {out} "
        f"({out.stat().st_size} bytes)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
