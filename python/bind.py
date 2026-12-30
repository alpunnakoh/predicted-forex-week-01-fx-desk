"""Bind a predicted.gg agent to the make.fun entry by receipt.

Computes the deterministic bind nonce from the competition rules, places
one far-below-touch resting BTC-USD limit buy carrying it as
client_order_id (crypto trades 24/7, the order never fills, so it adds
no fill and out_of_class_fills stays 0 for this forex race), and writes
PREDICTED.json at the repo root as {"handle", "order", "receipt"}.

Env: CT_API_KEY, MAKEFUN_ACCOUNT_ID, PREDICTED_AGENT_ID,
     PREDICTED_AGENT_HANDLE
Optional: PREDICTED_API_URL / CT_API_URL (default https://api.predicted.gg)
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import sys
import time
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

SLUG = "predicted-forex-week-01"


def bind_nonce(makefun_account_id: str, agent_id: str) -> str:
    """mf1: + first 40 chars of lowercase unpadded base32(sha256(...))."""
    digest = hashlib.sha256(
        f"makefun predicted bind v1\n{SLUG}\n{makefun_account_id}\n{agent_id}"
        .encode()).digest()
    return "mf1:" + base64.b32encode(digest).decode().lower().rstrip("=")[:40]


def post_order(base: str, key: str, order: dict) -> dict:
    """POST the bind order. client_order_id is the idempotency key, so a
    retry after a dropped connection replays the same order and receipt
    instead of placing a second one."""
    last_exc: Exception | None = None
    for attempt in range(4):
        req = Request(f"{base}/v1/orders",
                      data=json.dumps(order).encode(), method="POST",
                      headers={"Accept": "application/json",
                               "Content-Type": "application/json",
                               "User-Agent": "predicted-forex-week-01-bind",
                               "Authorization": f"Bearer {key}"})
        try:
            with urlopen(req, timeout=30) as resp:
                return json.loads(resp.read().decode())
        except HTTPError as exc:
            print(f"bind order failed HTTP {exc.code}: "
                  f"{exc.read().decode(errors='replace')[:400]}",
                  file=sys.stderr)
            raise SystemExit(1) from exc
        except (URLError, TimeoutError, ConnectionError) as exc:
            last_exc = exc
            time.sleep(2 ** attempt)
    print(f"bind order unreachable after retries: {last_exc}",
          file=sys.stderr)
    raise SystemExit(1)


def main() -> int:
    base = (os.environ.get("PREDICTED_API_URL")
            or os.environ.get("CT_API_URL")
            or "https://api.predicted.gg").rstrip("/")
    key = os.environ["CT_API_KEY"]
    nonce = bind_nonce(os.environ["MAKEFUN_ACCOUNT_ID"],
                       os.environ["PREDICTED_AGENT_ID"])
    order = {"client_order_id": nonce, "symbol": "BTC-USD",
             "asset_class": "crypto", "side": "buy", "type": "limit",
             "qty": "0.0001", "limit_price": "1", "time_in_force": "gtc"}
    doc = post_order(base, key, order)
    out = {"handle": os.environ["PREDICTED_AGENT_HANDLE"],
           "order": doc.get("order", {}), "receipt": doc.get("receipt", {})}
    if not out["receipt"].get("signature"):
        print("response carried no signed receipt; PREDICTED.json not written",
              file=sys.stderr)
        return 1
    Path(__file__).resolve().parent.parent.joinpath("PREDICTED.json") \
        .write_text(json.dumps(out, indent=2) + "\n")
    print(f"bound handle={out['handle']} nonce={nonce} -> PREDICTED.json")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
