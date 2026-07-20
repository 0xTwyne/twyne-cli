#!/usr/bin/env python
"""Build the ``executeLeverage`` calldata for StrataPendleLeverageOperator_FL.

The FL operator's leverage is a single Pendle swap of the whole (seed + flashloan) notional. To make
that swap route through Pendle's order book instead of the AMM curve, ``LeverageParams.limit`` must
carry signed maker orders from Pendle's hosted SDK — there is no on-chain source. This script:

  1. computes the srUSDe the operator will mint (srUSDe.previewDeposit(seed + flashloan)),
  2. fetches the Pendle SDK quote for that srUSDe -> PT swap (guessPtOut + order-book limit),
  3. ABI-encodes executeLeverage(LeverageParams) and prints the calldata.

Feed the calldata to forge-safe-propose's ProposeStrataLeverageFL via LEVERAGE_CALLDATA. With
``--amm-only`` the limit is empty (a single large AMM swap — the worst case; prefer the no-FL loop).

Usage:
  uv run python scripts/build_strata_fl_batch.py --cv 0xCV --seed 5000 --flashloan 10000 \
      [--slippage-pct 0.5] [--deadline-secs 604800] [--amm-only] [--rpc $RPC_URL_1] [--export]
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
import time

from eth_abi import encode

WAD = 10**18
SRUSDE = "0x3d7d6fdf07EE548B939A80edbc9B2256d0cdc003"
PT = "0x59bC9FaE5D62B19d4f8d07D758047aCb9EE19d34"
SRUSDE_MARKET = "0x66Ec657C59cdcaf171aB43B83da3942758bF8a97"
ZERO = "0x0000000000000000000000000000000000000000"
# The Pendle markets/{market}/swap endpoint rejects a zero receiver ("Invalid receiver address"); the
# value doesn't affect the returned limit/guess data (the operator overrides the on-chain receiver), so
# quote with a non-zero placeholder.
QUOTE_RECEIVER = "0x000000000000000000000000000000000000dEaD"
SEL_EXECUTE_LEVERAGE_FL = "934bb94d"

# executeLeverage((address,uint256,uint256,address,uint256,uint256,APPROX,LIMIT))
_APPROX = "(uint256,uint256,uint256,uint256,uint256)"
_ORDER = "(uint256,uint256,uint256,uint8,address,address,address,address,uint256,uint256,uint256,bytes)"
_FILL = f"({_ORDER},bytes,uint256)"
_LIMIT = f"(address,uint256,{_FILL}[],{_FILL}[],bytes)"
_LEVERAGE_PARAMS = f"(address,uint256,uint256,address,uint256,uint256,{_APPROX},{_LIMIT})"


def cast_call(rpc: str, to: str, sig: str, *args: str) -> int:
    out = subprocess.run(["cast", "call", to, sig, *args, "--rpc-url", rpc], capture_output=True, text=True)
    if out.returncode != 0:
        raise SystemExit(f"cast call failed: {out.stderr.strip()}")
    return int(out.stdout.strip().split()[0])


def sdk_quote(market: str, srusde_wad: int, slippage: float) -> dict:
    url = (
        f"https://api-v2.pendle.finance/core/v2/sdk/1/markets/{market}/swap"
        f"?receiver={QUOTE_RECEIVER}&slippage={slippage}&tokenIn={SRUSDE}&tokenOut={PT}&amountIn={srusde_wad}"
    )
    out = subprocess.run(["curl", "-s", "--max-time", "40", url], capture_output=True, text=True).stdout
    d = json.loads(out)
    if "contractCallParams" not in d:
        raise SystemExit(f"Pendle SDK error: {d.get('message', d)}")
    return d


def order_tuple(o: dict) -> tuple:
    return (
        int(o["salt"]),
        int(o["expiry"]),
        int(o["nonce"]),
        int(o["orderType"]),
        o["token"],
        o["YT"],
        o["maker"],
        o["receiver"],
        int(o["makingAmount"]),
        int(o["lnImpliedRate"]),
        int(o["failSafeRate"]),
        bytes.fromhex(o["permit"][2:] if o["permit"].startswith("0x") else o["permit"]),
    )


def fill_tuple(f: dict) -> tuple:
    return (
        order_tuple(f["order"]),
        bytes.fromhex(f["signature"][2:] if f["signature"].startswith("0x") else f["signature"]),
        int(f["makingAmount"]),
    )


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--cv", required=True)
    ap.add_argument("--seed", type=float, required=True, help="user equity in USDe (human)")
    ap.add_argument("--flashloan", type=float, required=True, help="flashloan size in USDe (human) = debt added")
    ap.add_argument("--market", default=SRUSDE_MARKET)
    ap.add_argument("--slippage-pct", type=float, default=0.5)
    ap.add_argument("--deadline-secs", type=int, default=604800)
    ap.add_argument("--amm-only", action="store_true", help="empty limit (AMM-only, worst case)")
    ap.add_argument("--rpc", default=None)
    ap.add_argument("--export", action="store_true", help="print `export SEED=... LEVERAGE_CALLDATA=...`")
    args = ap.parse_args()

    rpc = args.rpc or __import__("os").environ.get("RPC_URL_1")
    if not rpc:
        raise SystemExit("set --rpc or RPC_URL_1")

    seed_wad = int(round(args.seed * WAD))
    fl_wad = int(round(args.flashloan * WAD))
    slippage = args.slippage_pct / 100.0

    # 1) srUSDe the operator will mint from (seed + flashloan) USDe (srUSDe is ERC4626).
    srusde_out = cast_call(rpc, SRUSDE, "previewDeposit(uint256)(uint256)", str(seed_wad + fl_wad))
    print(f"srUSDe minted from {args.seed + args.flashloan:,.2f} USDe: {srusde_out / WAD:,.4f}", file=sys.stderr)

    # 2) guessPtOut + limit + minPtOut.
    if args.amm_only:
        guess = (0, srusde_out * 2, 0, 256, 10**14)
        limit = (ZERO, 0, [], [], b"")
        min_pt = 0
        print("routing: AMM-only (empty limit)", file=sys.stderr)
    else:
        q = sdk_quote(args.market, srusde_out, slippage)
        g = q["contractCallParams"][3]
        lim = q["contractCallParams"][5]
        guess = (int(g["guessMin"]), int(g["guessMax"]), int(g["guessOffchain"]), int(g["maxIteration"]), int(g["eps"]))
        nf = [fill_tuple(f) for f in (lim.get("normalFills") or [])]
        ff = [fill_tuple(f) for f in (lim.get("flashFills") or [])]
        limit = (lim["limitRouter"], int(lim["epsSkipMarket"]), nf, ff, b"")
        amount_out = int(q["data"]["amountOut"])
        min_pt = int(amount_out * (1 - slippage))
        print(
            f"routing: order-book | PT out ~{amount_out / WAD:,.2f} | "
            f"fills n={len(nf) + len(ff)} | minPtOut {min_pt / WAD:,.2f}",
            file=sys.stderr,
        )

    deadline = int(time.time()) + args.deadline_secs
    params = (args.cv, seed_wad, fl_wad, args.market, min_pt, deadline, guess, limit)
    calldata = "0x" + SEL_EXECUTE_LEVERAGE_FL + encode([_LEVERAGE_PARAMS], [params]).hex()

    if args.export:
        print(f"export SEED={seed_wad}")
        print(f"export LEVERAGE_CALLDATA={calldata}")
    else:
        print(calldata)


if __name__ == "__main__":
    main()
