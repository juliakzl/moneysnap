"""JSON CLI for agent-first access from Langdock Code chats.

Usage:
  uv run python -m finapp.cli health [--no-live]
  uv run python -m finapp.cli spending [--from YYYY-MM-DD] [--to YYYY-MM-DD]
  uv run python -m finapp.cli portfolio
  uv run python -m finapp.cli profile
  uv run python -m finapp.cli docs
  uv run python -m finapp.cli simulate-flat --price 450000 --bundesland Berlin [--equity 100000] [--rent 1600]
  uv run python -m finapp.cli simulate-pkv --age 32 --gross 95000 [--pkv 650] [--kids 1]
"""

from __future__ import annotations

import argparse
import json
import sys

from finapp.analytics import (
    get_financial_health_scorecard,
    get_portfolio_summary,
    get_spending_analytics,
    simulate_flat_purchase,
    simulate_pkv_vs_gkv,
)
from finapp.context_docs import list_context_docs, load_profile, read_context_doc


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="finapp.cli")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_health = sub.add_parser("health")
    p_health.add_argument("--no-live", action="store_true")

    p_spend = sub.add_parser("spending")
    p_spend.add_argument("--from", dest="date_from", default=None)
    p_spend.add_argument("--to", dest="date_to", default=None)

    sub.add_parser("portfolio")
    sub.add_parser("profile")

    p_docs = sub.add_parser("docs")
    p_docs.add_argument("--read", dest="read_name", default=None)

    p_flat = sub.add_parser("simulate-flat")
    p_flat.add_argument("--price", type=float, required=True)
    p_flat.add_argument("--bundesland", default="Berlin")
    p_flat.add_argument("--equity", type=float, default=None)
    p_flat.add_argument("--rate", type=float, default=3.6)
    p_flat.add_argument("--tilgung", type=float, default=2.0)
    p_flat.add_argument("--rent", type=float, default=None)
    p_flat.add_argument("--hausgeld", type=float, default=350.0)
    p_flat.add_argument("--broker", type=float, default=3.57)
    p_flat.add_argument("--kapitalanlage", action="store_true", help="Model as buy-to-let (Kapitalanlage) instead of Eigennutzung")
    p_flat.add_argument("--yield-pct", type=float, default=3.8, help="Gross annual rental yield %% for Kapitalanlage")
    p_flat.add_argument("--afa", type=float, default=2.0, help="Annual AfA depreciation %% (2.0 Bestand, 3.0 Neubau)")
    p_flat.add_argument("--appreciation", type=float, default=2.5, help="Annual property appreciation %%")
    p_flat.add_argument("--etf-return", type=float, default=7.0, help="Annual ETF gross return %%")
    p_flat.add_argument("--horizon", type=int, default=10, help="Projection horizon in years (default 10 for §23 EStG)")

    p_pkv = sub.add_parser("simulate-pkv")
    p_pkv.add_argument("--age", type=int, required=True)
    p_pkv.add_argument("--gross", type=float, required=True)
    p_pkv.add_argument("--pkv", type=float, default=650.0)
    p_pkv.add_argument("--kids", type=int, default=0)
    p_pkv.add_argument("--zusatzbeitrag", type=float, default=2.5)
    p_pkv.add_argument("--tax-rate", type=float, default=42.0)

    args = parser.parse_args(argv)

    if args.cmd == "health":
        out = get_financial_health_scorecard(include_live_balances=not args.no_live)
    elif args.cmd == "spending":
        out = get_spending_analytics(args.date_from, args.date_to)
    elif args.cmd == "portfolio":
        out = get_portfolio_summary()
    elif args.cmd == "profile":
        print(load_profile())
        return 0
    elif args.cmd == "docs":
        out = read_context_doc(args.read_name) if args.read_name else list_context_docs()
    elif args.cmd == "simulate-flat":
        out = simulate_flat_purchase(
            price_eur=args.price,
            bundesland=args.bundesland,
            equity_eur=args.equity,
            interest_rate_pct=args.rate,
            tilgung_pct=args.tilgung,
            current_warm_rent_eur=args.rent,
            hausgeld_monthly_eur=args.hausgeld,
            broker_fee_pct=args.broker,
            own_use=not args.kapitalanlage,
            gross_rental_yield_pct=args.yield_pct,
            afa_rate_pct=args.afa,
            property_appreciation_pct=args.appreciation,
            etf_return_pct=args.etf_return,
            horizon_years=args.horizon,
        )
    elif args.cmd == "simulate-pkv":
        out = simulate_pkv_vs_gkv(
            age=args.age,
            gross_annual_eur=args.gross,
            pkv_monthly_total_eur=args.pkv,
            kids_planned=args.kids,
            gkv_zusatzbeitrag_pct=args.zusatzbeitrag,
            marginal_tax_rate_pct=args.tax_rate,
        )
    else:
        return 1

    print(json.dumps(out, indent=2, default=str))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
