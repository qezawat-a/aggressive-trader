"""Append-only trade telemetry -> trades.jsonl, plus a Win/Loss roll-up.

Events written (one JSON object per line):
  ENTRY  — an entry order was accepted (or would have been, in DRY_RUN)
  EXIT   — a position went away (TP, SL, manual close, liquidation) with realised pnl
  WS     — notable websocket pushes, kept for audit (level=debug off by default)

`classify_exit` labels the cause using only fields the Position/Order/TpSl channels and
get_history_positions actually return, so labels never invent an exchange signal.
"""
from __future__ import annotations

import json
import logging
import os
import threading
import time
from collections import Counter
from typing import Any, Optional

log = logging.getLogger("bitunix.telemetry")


class Telemetry:
    def __init__(self, path: str):
        self.path = path
        self._lock = threading.Lock()
        self.counts: Counter = Counter()

    # ------------------------------------------------------------------ write
    def _write(self, row: dict) -> None:
        row.setdefault("ts", int(time.time() * 1000))
        row.setdefault("iso", time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()))
        with self._lock:
            try:
                with open(self.path, "a", encoding="utf-8") as fh:
                    fh.write(json.dumps(row, ensure_ascii=False) + "\n")
            except OSError as exc:
                log.error("telemetry write failed: %s", exc)

    def record(self, kind: str, symbol: str = "", side: str = "", qty: Any = "",
               decision=None, result=None, **extra) -> None:
        row: dict[str, Any] = {"event": kind}
        if symbol:
            row["symbol"] = symbol
        if side:
            row["side"] = side
        if qty != "":
            row["qty"] = qty
        if decision is not None:
            row.update({
                "action": decision.action,
                "entry_ref": decision.entry_ref,
                "tp_price": decision.tp_price_str,
                "sl_price": decision.sl_price_str,
                "sl_distance_pct": round(decision.sl_distance_pct, 6),
                "liq_distance_pct": round(decision.liq_distance_pct, 6),
                "spread_bps": round(decision.spread_bps, 3),
                "gates_passed": [g.name for g in decision.gates],
            })
        if result is not None:
            row.update({"order_id": result.order_id, "client_id": result.client_id,
                        "dry_run": result.dry_run, "reason": result.reason})
        row.update(extra)
        self.counts[kind] += 1
        self._write(row)

    # ------------------------------------------------------------------- read
    def rollup(self) -> dict:
        empty = {"trades": 0, "wins": 0, "losses": 0, "win_rate": 0.0,
                 "gross_pnl": 0.0, "liquidations": 0, "by_symbol": {}}
        if not os.path.exists(self.path):
            return empty
        wins = losses = liq = exits = 0
        gross = 0.0
        by_symbol: Counter = Counter()
        with open(self.path, "r", encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    row = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if row.get("event") != "EXIT":
                    continue
                exits += 1
                pnl = _num(row.get("realized_pnl"))
                gross += pnl
                if row.get("cause") == "LIQUIDATION":
                    liq += 1
                if pnl > 0:
                    wins += 1
                    by_symbol[row.get("symbol", "?")] += 1
                elif pnl < 0:
                    losses += 1
        return {
            "trades": exits, "wins": wins, "losses": losses,
            "win_rate": (wins / exits) if exits else 0.0,
            "gross_pnl": round(gross, 8), "liquidations": liq,
            "by_symbol": dict(by_symbol),
        }

    def print_rollup(self) -> None:
        r = self.rollup()
        WR = 72
        print("-" * WR)
        print(f"TELEMETRY  {self.path}")
        print(f"  closed trades : {r['trades']}   wins {r['wins']}   losses {r['losses']}"
              f"   win-rate {(r['win_rate'] * 100):.1f}%")
        print(f"  gross pnl     : {r['gross_pnl']}")
        print(f"  liquidations  : {r['liquidations']}")
        if r["by_symbol"]:
            print("  winners       : " + ", ".join(f"{k}x{v}" for k, v in r["by_symbol"].items()))
        print("-" * WR)


def _num(v: Any) -> float:
    try:
        return float(v)
    except (TypeError, ValueError):
        return 0.0


def classify_exit(position_row: dict, tp_price: Optional[float] = None,
                  sl_price: Optional[float] = None) -> str:
    """Label why a position disappeared using only documented fields
    (Position channel `realizedPNL`, pending_positions `liqPrice`, TP/SL levels we set)."""
    pnl = _num(position_row.get("realizedPNL"))
    if pnl > 0:
        return "TAKE_PROFIT" if tp_price else "PROFIT_CLOSE"
    if pnl < 0:
        return "STOP_LOSS" if sl_price else "LOSS_CLOSE"
    return "FLAT"
