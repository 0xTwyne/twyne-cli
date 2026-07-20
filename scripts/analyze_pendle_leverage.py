#!/usr/bin/env python
"""Analyze a Twyne leveraged-Pendle transaction on a mainnet fork.

Given a candidate EVC-batch transaction (``batch(BatchItem[])``) that levers a
Pendle PT collateral vault — via the Aave/Euler ``LeverageOperator`` (Morpho
flashloan) or the ``StrataPendleLoopOperator`` (borrow-recycling loop), with an
optional ``depositUnderlying`` PT-equity leg — this tool forks mainnet at the
**latest** block, simulates the tx, and reports:

  * the impact on the **collateral vault** (positionStats: collateral / reserved
    credit / debt, each in native token units *and* USD, plus LTVs and HFs),
  * the impact on the **borrower's wallet** balances (native + USD),
  * every **Pendle swap** with its realized price impact and fee, and
  * the **net USD loss/gain** under two valuation bases:
      - *Twyne / Aave oracle* — how the protocol marks the position (what the
        dashboard shows), and
      - *Pendle-fair oracle* — the genuine economic value of the PT
        (``PendlePYLpOracle.getPtToAssetRate``), which strips out the
        conservative on-chain markdown.

All protocol state (collateral/debt/LTV/HF/USD) comes from the on-chain
``HealthStatViewer.positionStats`` and on-chain oracles — no protocol math is
re-implemented here (CLAUDE.md §2.1). Only a local anvil fork is mutated.

Usage:
    uv run python scripts/analyze_pendle_leverage.py --tx-file tx.json [--json]

The CV and borrower are auto-detected from the batch; pass ``--cv`` / ``--from``
to override. Forks at the latest block by default; ``--block`` pins a block.

Reuses the fork/impersonate/positionStats engine from ``twyne_cli.simulate``.
"""

from __future__ import annotations

import argparse
import json
import sys
from dataclasses import asdict, dataclass, field
from pathlib import Path

# Allow ``python scripts/...`` as well as ``uv run`` (editable install).
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from eth_abi import decode as abi_decode  # noqa: E402
from eth_utils import keccak, to_checksum_address  # noqa: E402

from twyne_cli.simulate import (  # noqa: E402
    DEFAULT_HSV,
    AnvilFork,
    CVState,
    ExecResult,
    _w3,
    execute_calldata,
    load_tx_file,
    read_cv_state,
    render_report,
    resolve_fork_url,
)

# ---------------------------------------------------------------------------
# Constants — the only hardcoded address is the (immutable) Pendle oracle.
# ---------------------------------------------------------------------------
PENDLE_PY_LP_ORACLE = "0x9a9Fa8338dd5E5B2188006f1Cd2Ef26d921650C2"  # PendlePYLpOracle (mainnet)
SRUSDE = "0x3d7d6fdf07EE548B939A80edbc9B2256d0cdc003"  # srUSDe (Strata senior)
TWAP_WINDOW = 900  # 900s TWAP for the Pendle fair price

# EVC batch + inner-call selectors (hex, no 0x).
SEL_BATCH = "c16ae7a4"  # EVC.batch(BatchItem[])
SEL_SET_OPERATOR = "9f5c462a"  # EVC.setAccountOperator(address,address,bool)
SEL_EXECUTE_LEVERAGE = "9a053b5e"  # (Aave/Euler)LeverageOperator.executeLeverage(...)
SEL_EXECUTE_LOOP = "ed16e5f9"  # StrataPendleLoopOperator.executeLoop(LoopParams) — LoopStep gained a
# PendleLimitOrderData `limit` field (limit-order routing), moving the selector from the old c855b350.
SEL_EXECUTE_LEVERAGE_FL = "934bb94d"  # StrataPendleLeverageOperator_FL.executeLeverage(LeverageParams)
SEL_DEPOSIT_UNDERLYING = "b9f5be41"  # CollateralVault.depositUnderlying(uint256)

# Reusable ABI type fragments for the Pendle order-book structs shared by executeLoop and the FL
# operator's executeLeverage. Kept as strings so both decoders stay in sync with the on-chain structs.
_APPROX = "(uint256,uint256,uint256,uint256,uint256)"  # PendleApproxParams
_ORDER = "(uint256,uint256,uint256,uint8,address,address,address,address,uint256,uint256,uint256,bytes)"
_FILL = f"({_ORDER},bytes,uint256)"  # PendleFillOrderParams
_LIMIT = f"(address,uint256,{_FILL}[],{_FILL}[],bytes)"  # PendleLimitOrderData
_LOOP_STEP = f"(uint256,uint256,{_APPROX},{_LIMIT})"  # LoopStep {borrowUSDe, minPtOut, guessPtOut, limit}
_LOOP_PARAMS = f"(address,uint256,address,uint256,{_LOOP_STEP}[])"
# LeverageParams {cv, seedUSDe, flashloanUSDe, market, minPtOut, deadline, guessPtOut, limit}
_LEVERAGE_PARAMS = f"(address,uint256,uint256,address,uint256,uint256,{_APPROX},{_LIMIT})"

KNOWN_OPERATORS = {
    "0x451949bde57abe2f5dbd4758cd50c6dcfc093a4c": "AaveV3LeverageOperator",
    "0x335ab81f1c3d9f72639004d3e982902458cf29b3": "EulerLeverageOperator",
    "0x4dbe6ef549e9650f15cfc87f78438af8762667e2": "StrataPendleLoopOperator",
    "0x4d9c89819d87d2d5014b864c1eedcc068f0ecb65": "StrataPendleLeverageOperator_FL",
}

# ABI fragments for the few reads not already covered by the bundled ABIs.
_ORACLE_ABI = [
    {
        "name": "getPtToAssetRate",
        "type": "function",
        "stateMutability": "view",
        "inputs": [{"type": "address"}, {"type": "uint32"}],
        "outputs": [{"type": "uint256"}],
    },
    {
        "name": "getPtToSyRate",
        "type": "function",
        "stateMutability": "view",
        "inputs": [{"type": "address"}, {"type": "uint32"}],
        "outputs": [{"type": "uint256"}],
    },
]
_ERC20_ABI = [
    {
        "name": "balanceOf",
        "type": "function",
        "stateMutability": "view",
        "inputs": [{"type": "address"}],
        "outputs": [{"type": "uint256"}],
    },
    {"name": "symbol", "type": "function", "stateMutability": "view", "inputs": [], "outputs": [{"type": "string"}]},
    {"name": "decimals", "type": "function", "stateMutability": "view", "inputs": [], "outputs": [{"type": "uint8"}]},
    {"name": "asset", "type": "function", "stateMutability": "view", "inputs": [], "outputs": [{"type": "address"}]},
    {
        "name": "targetAsset",
        "type": "function",
        "stateMutability": "view",
        "inputs": [],
        "outputs": [{"type": "address"}],
    },
    {
        "name": "latestAnswer",
        "type": "function",
        "stateMutability": "view",
        "inputs": [],
        "outputs": [{"type": "int256"}],
    },
]

TRANSFER_TOPIC = "0x" + keccak(text="Transfer(address,address,uint256)").hex()
SWAP_TOPIC = "0x" + keccak(text="Swap(address,address,int256,int256,uint256,uint256)").hex()

ZERO = "0x0000000000000000000000000000000000000000"


# ---------------------------------------------------------------------------
# 1) EVC batch decode + operator classification
# ---------------------------------------------------------------------------
@dataclass
class BatchInfo:
    op_type: str | None = None  # executeLeverage | executeLoop | unknown
    operator: str | None = None
    operator_name: str | None = None
    borrower: str | None = None
    cv: str | None = None
    flashloan: int | None = None  # executeLeverage
    seed: int | None = None  # executeLoop (seed USDe)
    deposit_underlying: int | None = None  # depositUnderlying PT equity leg
    min_out: int | None = None  # min PT out (leverage) or Σ minPtOut (loop)
    deadline: int | None = None
    pendle_market: str | None = None  # only present for executeLoop calldata
    loop_steps: int | None = None
    order_book: bool | None = None  # limit-order routing: any step/leg carries a non-empty limit


def decode_evc_batch(data_hex: str) -> BatchInfo:
    data = bytes.fromhex(data_hex[2:] if data_hex.startswith("0x") else data_hex)
    if data[:4].hex() != SEL_BATCH:
        raise ValueError(f"not an EVC batch() call (selector 0x{data[:4].hex()})")
    items = abi_decode(["(address,address,uint256,bytes)[]"], data[4:])[0]

    info = BatchInfo()
    for target, on_behalf, _value, item_data in items:
        if len(item_data) < 4:
            continue
        sel = item_data[:4].hex()
        if sel == SEL_SET_OPERATOR:
            account, operator, _auth = abi_decode(["address", "address", "bool"], item_data[4:])
            info.borrower = to_checksum_address(account)
            info.operator = to_checksum_address(operator)
            info.operator_name = KNOWN_OPERATORS.get(operator.lower())
        elif sel == SEL_EXECUTE_LEVERAGE:
            cv, _uc, _c, flash, minout, deadline, _swap = abi_decode(
                ["address", "uint256", "uint256", "uint256", "uint256", "uint256", "bytes[]"], item_data[4:]
            )
            info.op_type = "executeLeverage"
            info.cv = to_checksum_address(cv)
            info.flashloan, info.min_out, info.deadline = flash, minout, deadline
            if on_behalf != ZERO:
                info.borrower = to_checksum_address(on_behalf)
        elif sel == SEL_EXECUTE_LOOP:
            params = abi_decode([_LOOP_PARAMS], item_data[4:])[0]
            cv, seed, market, deadline, steps = params
            info.op_type = "executeLoop"
            info.cv = to_checksum_address(cv)
            info.seed, info.deadline = seed, deadline
            info.pendle_market = to_checksum_address(market)
            info.loop_steps = len(steps)
            info.min_out = sum(s[1] for s in steps)  # Σ per-step minPtOut
            # Book-routed iff any step carries a non-empty limit (limitRouter != 0-address).
            info.order_book = any(s[3][0] != ZERO for s in steps)
            if on_behalf != ZERO:
                info.borrower = to_checksum_address(on_behalf)
        elif sel == SEL_EXECUTE_LEVERAGE_FL:
            cv, seed, flash, market, minout, deadline, _guess, limit = abi_decode([_LEVERAGE_PARAMS], item_data[4:])[0]
            info.op_type = "executeLeverage_FL"
            info.cv = to_checksum_address(cv)
            info.seed, info.flashloan, info.min_out, info.deadline = seed, flash, minout, deadline
            info.pendle_market = to_checksum_address(market)
            info.order_book = limit[0] != ZERO  # limitRouter set => order-book routed
            if on_behalf != ZERO:
                info.borrower = to_checksum_address(on_behalf)
        elif sel == SEL_DEPOSIT_UNDERLYING:
            (amt,) = abi_decode(["uint256"], item_data[4:])
            info.deposit_underlying = amt
            info.cv = info.cv or to_checksum_address(target)
    if info.op_type is None:
        info.op_type = "unknown (no leverage operator call found)"
    return info


# ---------------------------------------------------------------------------
# 2) Token balances (native + USD) and Pendle oracle reads
# ---------------------------------------------------------------------------
@dataclass
class TokenBal:
    token: str
    symbol: str
    decimals: int
    before_raw: int
    after_raw: int

    @property
    def before(self) -> float:
        return self.before_raw / 10**self.decimals

    @property
    def after(self) -> float:
        return self.after_raw / 10**self.decimals

    @property
    def delta(self) -> float:
        return self.after - self.before


def _erc20(w3, addr: str):
    return w3.eth.contract(address=w3.to_checksum_address(addr), abi=_ERC20_ABI)


def _meta(w3, token: str) -> tuple[str, int]:
    c = _erc20(w3, token)
    try:
        dec = int(c.functions.decimals().call())
    except Exception:  # noqa: BLE001
        dec = 18
    try:
        sym = c.functions.symbol().call()
    except Exception:  # noqa: BLE001
        sym = token[:8]
    return sym, dec


def read_balances(
    w3, borrower: str, tokens: list[str], before_block: int, after_block: str = "latest"
) -> list[TokenBal]:
    out: list[TokenBal] = []
    acct = w3.to_checksum_address(borrower)
    for t in tokens:
        c = _erc20(w3, t)
        sym, dec = _meta(w3, t)
        try:
            b = c.functions.balanceOf(acct).call(block_identifier=before_block)
        except Exception:  # noqa: BLE001
            b = 0
        try:
            a = c.functions.balanceOf(acct).call(block_identifier=after_block)
        except Exception:  # noqa: BLE001
            a = 0
        out.append(TokenBal(token=t.lower(), symbol=sym, decimals=dec, before_raw=b, after_raw=a))
    return out


def pendle_rates(w3, market: str, block) -> tuple[float, float] | None:
    """(ptToAsset, ptToSy) as floats, or None if the oracle can't price it."""
    o = w3.eth.contract(address=w3.to_checksum_address(PENDLE_PY_LP_ORACLE), abi=_ORACLE_ABI)
    try:
        pta = o.functions.getPtToAssetRate(w3.to_checksum_address(market), TWAP_WINDOW).call(block_identifier=block)
        pts = o.functions.getPtToSyRate(w3.to_checksum_address(market), TWAP_WINDOW).call(block_identifier=block)
        return pta / 1e18, pts / 1e18
    except Exception:  # noqa: BLE001
        return None


def wrapper_latest_answer_usd(w3, wrapper: str, block) -> float | None:
    """AaveV3ATokenWrapper.latestAnswer() (1e8 USD) → USD/token. The exact mark the CV reads."""
    try:
        la = _erc20(w3, wrapper).functions.latestAnswer().call(block_identifier=block)
        return la / 1e8
    except Exception:  # noqa: BLE001
        return None


# ---------------------------------------------------------------------------
# 3) Pendle swap parsing (from receipt logs)
# ---------------------------------------------------------------------------
@dataclass
class Swap:
    market: str
    pt_out: float  # PT received (positive)
    sy_in: float  # SY paid (positive)
    fee_sy: float  # netSyFee (SY)

    @property
    def price_sy_per_pt(self) -> float:
        return self.sy_in / self.pt_out if self.pt_out else 0.0


def parse_swaps(logs: list[dict]) -> list[Swap]:
    swaps: list[Swap] = []
    for lg in logs:
        topics = lg.get("topics") or []
        if not topics or topics[0].lower() != SWAP_TOPIC:
            continue
        data = bytes.fromhex(lg["data"][2:] if lg["data"].startswith("0x") else lg["data"])
        net_pt_out, net_sy_out, net_sy_fee, _reserve = abi_decode(["int256", "int256", "uint256", "uint256"], data)
        # swapExactTokenForPt: PT leaves the pool to the receiver (net_pt_out > 0),
        # SY enters the pool (net_sy_out < 0). netSyFee is already folded into net_sy_out.
        swaps.append(
            Swap(
                market=to_checksum_address(lg["address"]),
                pt_out=net_pt_out / 1e18,
                sy_in=-net_sy_out / 1e18,
                fee_sy=net_sy_fee / 1e18,
            )
        )
    return swaps


def _borrower_tokens_from_logs(logs: list[dict], borrower: str) -> set[str]:
    """ERC20 contracts that emit a Transfer touching the borrower."""
    b = borrower.lower()[2:].rjust(64, "0")
    seen: set[str] = set()
    for lg in logs:
        topics = lg.get("topics") or []
        if len(topics) >= 3 and topics[0].lower() == TRANSFER_TOPIC:
            if topics[1][-40:].lower() == b[-40:] or topics[2][-40:].lower() == b[-40:]:
                seen.add(lg["address"].lower())
    return seen


# ---------------------------------------------------------------------------
# 4) Valuation + net USD P&L (dual basis)
# ---------------------------------------------------------------------------
@dataclass
class PnL:
    usde_price: float
    pt_price_twyne: float | None
    pt_price_pendle: float | None
    srusde_price: float | None
    twyne_net_pnl: float | None
    pendle_net_pnl: float | None
    wallet_pnl_twyne: float | None
    wallet_pnl_pendle: float | None
    cv_equity_before_twyne: float | None
    cv_equity_after_twyne: float | None
    cv_equity_before_pendle: float | None
    cv_equity_after_pendle: float | None
    unpriced_tokens: list[str] = field(default_factory=list)


def compute_pnl(
    before: CVState,
    after: CVState,
    balances: list[TokenBal],
    *,
    usde_addr: str,
    wrapper_addr: str,
    pt_addr: str | None,
    pt_pendle_usd: float | None,
    pt_twyne_usd: float | None,
    usde_usd: float,
    srusde_usd: float | None,
) -> PnL:
    pt_like = {wrapper_addr.lower()}
    if pt_addr:
        pt_like.add(pt_addr.lower())

    unpriced: list[str] = []

    def price(token: str, basis: str) -> float | None:
        t = token.lower()
        if t == usde_addr.lower():
            return usde_usd
        if t in pt_like:
            return pt_pendle_usd if basis == "pendle" else pt_twyne_usd
        if t == SRUSDE.lower():
            return srusde_usd
        if token not in unpriced:
            unpriced.append(token)
        return None

    def wallet_value(basis: str) -> float | None:
        total = 0.0
        ok = False
        for tb in balances:
            p = price(tb.token, basis)
            if p is None:
                continue
            ok = True
            # value the *delta* — before/after use the same (fixed) price so the
            # figure isolates this tx's effect, not market drift.
            total += tb.delta * p
        return total if ok else 0.0

    def cv_equity(state: CVState, basis: str) -> float | None:
        if basis == "twyne":
            return state.collateral_usd - state.borrow_usd
        if pt_pendle_usd is None:
            return None
        return state.collateral_native * pt_pendle_usd - state.borrow_usd

    eq_b_tw, eq_a_tw = cv_equity(before, "twyne"), cv_equity(after, "twyne")
    eq_b_pe, eq_a_pe = cv_equity(before, "pendle"), cv_equity(after, "pendle")
    wal_tw, wal_pe = wallet_value("twyne"), wallet_value("pendle")

    twyne_pnl = (eq_a_tw - eq_b_tw) + wal_tw if (eq_a_tw is not None and wal_tw is not None) else None
    pendle_pnl = (
        (eq_a_pe - eq_b_pe) + wal_pe if (eq_a_pe is not None and eq_b_pe is not None and wal_pe is not None) else None
    )

    return PnL(
        usde_price=usde_usd,
        pt_price_twyne=pt_twyne_usd,
        pt_price_pendle=pt_pendle_usd,
        srusde_price=srusde_usd,
        twyne_net_pnl=twyne_pnl,
        pendle_net_pnl=pendle_pnl,
        wallet_pnl_twyne=wal_tw,
        wallet_pnl_pendle=wal_pe,
        cv_equity_before_twyne=eq_b_tw,
        cv_equity_after_twyne=eq_a_tw,
        cv_equity_before_pendle=eq_b_pe,
        cv_equity_after_pendle=eq_a_pe,
        unpriced_tokens=unpriced,
    )


# ---------------------------------------------------------------------------
# Orchestration
# ---------------------------------------------------------------------------
def analyze(
    *,
    tx: dict,
    cv_override: str | None = None,
    from_override: str | None = None,
    hsv_address: str | None = None,
    fork_url: str | None = None,
    attach_rpc: str | None = None,
    block: int | None = None,
) -> dict:
    chain_id = int(tx.get("chainId", 1))
    batch = decode_evc_batch(tx["data"])
    borrower = from_override or batch.borrower or tx.get("from")
    cv = cv_override or batch.cv
    if not cv:
        raise RuntimeError("could not determine collateral vault from batch; pass --cv")
    if not borrower:
        raise RuntimeError("could not determine borrower; pass --from")
    if hsv_address is None:
        hsv_address = DEFAULT_HSV.get(chain_id)
        if hsv_address is None:
            raise RuntimeError(f"No HealthStatViewer known for chain {chain_id}; pass --hsv")
    if attach_rpc is None and fork_url is None:
        fork_url = resolve_fork_url(chain_id)

    result: dict = {
        "cv": cv,
        "borrower": borrower,
        "chain_id": chain_id,
        "hsv": hsv_address,
        "tx": {"to": tx.get("to"), "from": borrower, "value": tx.get("value", 0)},
        "batch": asdict(batch),
    }

    with AnvilFork(fork_url, block=block, attach_rpc=attach_rpc) as fork:
        fork_block = fork.block_number
        w3 = _w3(fork.rpc_url)
        result["fork_block"] = fork_block

        exec_result: ExecResult = execute_calldata(fork, tx)
        result["exec"] = asdict(exec_result)

        # CV state (pre-tx at fork_block, post-tx at latest).
        before = read_cv_state(fork.rpc_url, hsv_address, cv, fork_block)
        after = read_cv_state(fork.rpc_url, hsv_address, cv, "latest")
        result["_before_obj"], result["_after_obj"], result["_exec_obj"] = before, after, exec_result
        result["before"], result["after"] = asdict(before), asdict(after)

        if exec_result.reverted:
            result["reverted"] = True
            return result
        result["reverted"] = False

        # Token set: CV asset (wrapper) + target (USDe) + underlying PT + srUSDe
        # + anything the borrower transferred in the receipt.
        cvc = _erc20(w3, cv)
        wrapper = cvc.functions.asset().call()
        usde = cvc.functions.targetAsset().call()
        try:
            pt = _erc20(w3, wrapper).functions.asset().call()
        except Exception:  # noqa: BLE001
            pt = None
        token_set = {wrapper.lower(), usde.lower(), SRUSDE.lower()}
        if pt:
            token_set.add(pt.lower())

        receipt = fork.rpc("eth_getTransactionReceipt", [exec_result.tx_hash]) or {}
        logs = receipt.get("logs", [])
        token_set |= _borrower_tokens_from_logs(logs, borrower)

        balances = read_balances(w3, borrower, sorted(token_set), fork_block, "latest")
        result["balances"] = [asdict(b) for b in balances]
        result["_balances_obj"] = balances

        # Pendle swaps + fair price.
        swaps = parse_swaps(logs)
        result["swaps"] = [asdict(s) for s in swaps]
        result["_swaps_obj"] = swaps

        market = batch.pendle_market or (swaps[0].market if swaps else None)
        rates = pendle_rates(w3, market, fork_block) if market else None
        pt_to_asset, pt_to_sy = rates if rates else (None, None)
        result["pendle_market"] = market
        result["pt_to_asset"] = pt_to_asset
        result["pt_to_sy"] = pt_to_sy

        # Prices (USD per token).
        usde_usd = _usde_price(before, after)
        pt_pendle_usd = pt_to_asset * usde_usd if pt_to_asset is not None else None
        pt_twyne_usd = wrapper_latest_answer_usd(w3, wrapper, fork_block)
        if pt_twyne_usd is None:  # fallback: implied from positionStats collateral delta
            dn = after.collateral_native - before.collateral_native
            if abs(dn) > 1e-9:
                pt_twyne_usd = (after.collateral_usd - before.collateral_usd) / dn
        srusde_usd = (pt_to_asset / pt_to_sy) * usde_usd if (pt_to_asset and pt_to_sy) else None

        pnl = compute_pnl(
            before,
            after,
            balances,
            usde_addr=usde,
            wrapper_addr=wrapper,
            pt_addr=pt,
            pt_pendle_usd=pt_pendle_usd,
            pt_twyne_usd=pt_twyne_usd,
            usde_usd=usde_usd,
            srusde_usd=srusde_usd,
        )
        result["pnl"] = asdict(pnl)
        result["_pnl_obj"] = pnl
        result["_ctx"] = {
            "usde": usde,
            "wrapper": wrapper,
            "pt": pt,
            "market": market,
            "pt_to_asset": pt_to_asset,
            "pt_to_sy": pt_to_sy,
            "coll_sym": before.collateral_symbol,
            "debt_sym": before.debt_symbol,
        }
    return result


def _usde_price(before: CVState, after: CVState) -> float:
    for st in (before, after):
        if st.borrow_native > 0:
            return st.borrow_usd / st.borrow_native
    return 1.0


# ---------------------------------------------------------------------------
# Reporting
# ---------------------------------------------------------------------------
def _f(x: float | None, money: bool = False) -> str:
    if x is None:
        return "n/a"
    return f"${x:,.2f}" if money else f"{x:,.4f}"


def render(result: dict) -> str:
    b: BatchInfo = BatchInfo(**result["batch"])
    lines: list[str] = []
    lines.append(f"Twyne Leveraged-Pendle Analysis — CV {result['cv']}")
    op = b.op_type + (f" · {b.operator_name}" if b.operator_name else "")
    if b.order_book is not None:
        op += " · order-book" if b.order_book else " · AMM-only"
    lines.append(f"  op: {op}")
    lines.append(
        f"  chain {result['chain_id']} · fork block {result.get('fork_block', 0):,} · borrower {result['borrower']}"
    )
    if b.op_type == "executeLeverage_FL":
        lines.append(
            f"  seedUSDe: {(b.seed or 0) / 1e18:,.2f} · flashloanUSDe: {(b.flashloan or 0) / 1e18:,.2f}"
            f" · minPtOut: {(b.min_out or 0) / 1e18:,.2f}"
        )
    elif b.flashloan is not None:
        lines.append(f"  flashloan: {b.flashloan / 1e18:,.2f} · minPtOut: {b.min_out / 1e18:,.2f}" if b.min_out else "")
    if b.seed is not None and b.op_type == "executeLoop":
        lines.append(f"  seedUSDe: {b.seed / 1e18:,.2f} · loops: {b.loop_steps} · ΣminPtOut: {b.min_out / 1e18:,.2f}")
    if b.deposit_underlying:
        lines.append(f"  depositUnderlying (PT equity): {b.deposit_underlying / 1e18:,.2f}")
    lines.append("")

    # --- CV state block: reuse the simulate.py renderer verbatim ---
    cv_result = {
        "cv": result["cv"],
        "chain_id": result["chain_id"],
        "fork_block": result.get("fork_block", 0),
        "tx": {"from": result["borrower"], "to": result["tx"]["to"]},
        "_before_obj": result["_before_obj"],
        "_after_obj": result["_after_obj"],
        "_exec_obj": result["_exec_obj"],
    }
    # Strip the duplicate header line from render_report (keep from its blank line on).
    cv_block = render_report(cv_result).split("\n")
    lines.extend(cv_block[3:])  # drop its own 3-line header; keep banner + table + verdict

    if result.get("reverted"):
        return "\n".join(lines)

    ctx = result["_ctx"]

    # --- Borrower balances ---
    lines.append("")
    lines.append("  Borrower wallet balances")
    bals: list[TokenBal] = result["_balances_obj"]
    pnl: PnL = result["_pnl_obj"]

    def tok_price(tb: TokenBal, basis: str) -> float | None:
        t = tb.token
        if t == ctx["usde"].lower():
            return pnl.usde_price
        if t in ({ctx["wrapper"].lower()} | ({ctx["pt"].lower()} if ctx["pt"] else set())):
            return pnl.pt_price_pendle if basis == "pendle" else pnl.pt_price_twyne
        if t == SRUSDE.lower():
            return pnl.srusde_price
        return None

    brows = []
    for tb in bals:
        if tb.before_raw == 0 and tb.after_raw == 0:
            continue
        p = tok_price(tb, "twyne")
        usd_d = f"{tb.delta * p:+,.2f}" if p is not None else "n/a"
        brows.append((tb.symbol, f"{tb.before:,.4f}", f"{tb.after:,.4f}", f"{tb.delta:+,.4f}", usd_d))
    if not brows:
        lines.append("    (no borrower balance changes)")
    else:
        w = [
            max(len(r[i]) for r in brows + [("token", "before", "after", "Δ native", "Δ $ (Twyne)")]) for i in range(5)
        ]
        hdr = ("token", "before", "after", "Δ native", "Δ $ (Twyne)")
        lines.append("    " + "  ".join(hdr[i].ljust(w[i]) if i == 0 else hdr[i].rjust(w[i]) for i in range(5)))
        for r in brows:
            lines.append("    " + "  ".join(r[i].ljust(w[i]) if i == 0 else r[i].rjust(w[i]) for i in range(5)))

    # --- Pendle swaps ---
    swaps: list[Swap] = result["_swaps_obj"]
    lines.append("")
    lines.append(f"  Pendle swaps ({len(swaps)})")
    if not swaps:
        lines.append("    (none)")
    else:
        pts = ctx["pt_to_sy"]
        tot_pt = sum(s.pt_out for s in swaps)
        tot_sy = sum(s.sy_in for s in swaps)
        tot_fee = sum(s.fee_sy for s in swaps)
        blended = tot_sy / tot_pt if tot_pt else 0.0
        lines.append(
            f"    total: {tot_sy:,.2f} SY → {tot_pt:,.2f} PT  ·  blended {blended:.6f} SY/PT  ·  fee {tot_fee:,.2f} SY"
        )
        if pts:
            impact = (blended / pts - 1) * 100
            lines.append(f"    Pendle-fair {pts:.6f} SY/PT  ·  price impact {impact:+.3f}%")
        if b.min_out and tot_pt:
            hr = (tot_pt / (b.min_out / 1e18) - 1) * 100
            lines.append(f"    minPtOut headroom: {hr:+.4f}%")

    # --- Net P&L (dual basis) ---
    lines.append("")
    lines.append("  Net USD loss/gain")
    pp = f"${pnl.pt_price_pendle:,.4f}" if pnl.pt_price_pendle is not None else "n/a"
    tp = f"${pnl.pt_price_twyne:,.4f}" if pnl.pt_price_twyne is not None else "n/a"
    lines.append(f"    PT mark — Pendle-fair {pp}/PT · Twyne/Aave {tp}/PT")
    lines.append(f"    Pendle-fair (genuine) : {_signed(pnl.pendle_net_pnl)}")
    lines.append(f"    Twyne/Aave (MTM)      : {_signed(pnl.twyne_net_pnl)}")
    if pnl.pendle_net_pnl is not None and pnl.twyne_net_pnl is not None:
        gap = pnl.twyne_net_pnl - pnl.pendle_net_pnl
        lines.append(
            f"    oracle-basis gap      : {gap:+,.2f}  (conservative markdown; reverses toward par by maturity)"
        )
    lines.append("")
    lines.append(f"  → {_readout(pnl)}")
    if pnl.unpriced_tokens:
        lines.append(f"  ⚠ unpriced tokens (excluded from P&L): {', '.join(pnl.unpriced_tokens)}")
    return "\n".join(lines)


def _signed(x: float | None) -> str:
    if x is None:
        return "n/a"
    verb = "loss" if x < 0 else "gain"
    return f"${x:+,.2f}  ({verb} ${abs(x):,.2f})"


def _readout(pnl: PnL) -> str:
    if pnl.pendle_net_pnl is None:
        return "Pendle-fair P&L unavailable (oracle could not price PT)."
    gen = pnl.pendle_net_pnl
    verb = "costs you" if gen < 0 else "nets you"
    s = f"Genuine economic effect: {verb} ${abs(gen):,.2f} (swap impact + fees)."
    if pnl.twyne_net_pnl is not None:
        s += f" On the Twyne dashboard it shows ${abs(pnl.twyne_net_pnl):,.2f} due to the conservative PT oracle."
    return s


# ---------------------------------------------------------------------------
def _json_safe(result: dict) -> dict:
    return {k: v for k, v in result.items() if not k.startswith("_")}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Analyze a Twyne leveraged-Pendle transaction on a mainnet fork.")
    ap.add_argument("--tx-file", required=True, help="JSON with {chainId, to, data, from, value}")
    ap.add_argument("--cv", help="collateral vault (default: auto-detect from batch)")
    ap.add_argument("--from", dest="from_addr", help="borrower (default: auto-detect from batch)")
    ap.add_argument("--hsv", help="HealthStatViewer override")
    ap.add_argument("--block", type=int, default=None, help="fork block (default: latest)")
    ap.add_argument("--fork-url", help="upstream RPC to fork (default: RPC_URL_<chain>)")
    ap.add_argument("--rpc", help="attach to an already-running fork instead of launching anvil")
    ap.add_argument("--json", action="store_true", help="emit JSON instead of a table")
    args = ap.parse_args(argv)

    tx = load_tx_file(args.tx_file)
    if "from" not in tx and args.from_addr:
        tx["from"] = args.from_addr
    result = analyze(
        tx=tx,
        cv_override=args.cv,
        from_override=args.from_addr,
        hsv_address=args.hsv,
        fork_url=args.fork_url,
        attach_rpc=args.rpc,
        block=args.block,
    )
    if args.json:
        print(json.dumps(_json_safe(result), indent=2, default=str))
    else:
        print(render(result))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
