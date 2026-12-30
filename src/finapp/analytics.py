"""Unified financial health analytics and Germany life-decision calculators.

Shared by the Streamlit UI agent, Langdock Code chats (`python -m finapp.cli`),
and any future automation so numbers stay 100% consistent.
"""

from __future__ import annotations

from datetime import date, datetime
import math
import pandas as pd

from finapp.banking.fetcher import BASE_URL, _headers
from finapp.db import (
    get_assets,
    get_bank_accounts,
    get_goals,
    get_savings_accounts,
    get_state,
    get_tr_prices,
    get_transactions,
    get_wealth_snapshots,
)
import requests

INVESTMENT_CATEGORIES = {"Investments", "Joint Account"}
TRANSFER_CATEGORY = "Internal Transfer"
SKIP_SPEND_CATEGORIES = INVESTMENT_CATEGORIES | {TRANSFER_CATEGORY}

FX_RATES_TO_EUR: dict[str, float] = {
    "EUR": 1.0,
    "GBP": 1.18,
    "USD": 0.92,
    "CHF": 1.06,
    "THB": 0.027,
}


def fx_to_eur(currency: str | None) -> float:
    """Approximate FX multiplier to EUR for non-EUR spending rows."""
    return FX_RATES_TO_EUR.get(str(currency or "EUR").upper().strip(), 1.0)

# Real estate transfer tax (Grunderwerbsteuer) by German Bundesland (%)
GRUNDERWERBSTEUER_PCT: dict[str, float] = {
    "baden-württemberg": 5.0,
    "baden-wuerttemberg": 5.0,
    "bayern": 3.5,
    "bavaria": 3.5,
    "berlin": 6.0,
    "brandenburg": 6.5,
    "bremen": 5.5,
    "hamburg": 5.5,
    "hessen": 6.0,
    "hesse": 6.0,
    "mecklenburg-vorpommern": 6.0,
    "niedersachsen": 5.0,
    "nordrhein-westfalen": 6.5,
    "nrw": 6.5,
    "rheinland-pfalz": 5.0,
    "saarland": 6.5,
    "sachsen": 5.5,
    "saxony": 5.5,
    "sachsen-anhalt": 5.0,
    "schleswig-holstein": 6.5,
    "thüringen": 5.0,
    "thueringen": 5.0,
}


def effective_balance(acc) -> float:
    """Compute savings balance + monthly contributions + compound interest since balance_date."""
    balance = float(acc["balance"])
    balance_date = acc.get("balance_date")
    monthly_contribution = float(acc.get("monthly_contribution") or 0)
    interest_rate = float(acc.get("interest_rate") or 0)

    if not balance_date:
        return balance

    days = (date.today() - date.fromisoformat(str(balance_date)[:10])).days
    if days <= 0:
        return balance

    months = days / 30.44
    balance += monthly_contribution * months
    if interest_rate > 0:
        balance *= (1 + interest_rate / 100) ** (days / 365)
    return balance


def _fetch_balance_with_currency(account_id: str) -> tuple[float | None, str]:
    """Fetch (amount, currency) for an Enable Banking account."""
    try:
        resp = requests.get(
            f"{BASE_URL}/accounts/{account_id}/balances",
            headers=_headers(),
            timeout=15,
        )
        resp.raise_for_status()
        balances = resp.json().get("balances", [])
        chosen = None
        for b in balances:
            if b.get("balance_type") in ("CLBD", "CLAV", "ITBD"):
                chosen = b
                break
        if chosen is None and balances:
            chosen = balances[0]
        if chosen:
            amt = chosen.get("balance_amount", {})
            return float(amt.get("amount", 0)), str(amt.get("currency", "EUR") or "EUR")
    except Exception:
        pass
    return None, ""


def _joint_factor() -> float:
    raw = get_state("joint_account_share")
    try:
        pct = float(raw) if raw is not None else 50.0
    except ValueError:
        pct = 50.0
    return max(0.0, min(100.0, pct)) / 100.0


def _adjusted_transactions() -> pd.DataFrame:
    """Return transactions with joint accounts scaled by joint_account_share."""
    df = get_transactions()
    if df.empty:
        return df
    df = df.copy()
    if "currency" in df.columns:
        df["amount"] = df["amount"] * df["currency"].map(fx_to_eur)
    bank_accs = get_bank_accounts()
    joint_ids = set(
        bank_accs[bank_accs["is_joint"] == 1]["account_id"].tolist()
    ) if (not bank_accs.empty and "is_joint" in bank_accs.columns) else set()
    jf = _joint_factor()
    if joint_ids and jf < 1.0:
        mask = df["account_id"].isin(joint_ids)
        df.loc[mask, "amount"] = df.loc[mask, "amount"] * jf
    df["date"] = pd.to_datetime(df["date"], errors="coerce")
    df = df.dropna(subset=["date"])
    df["category"] = df["category"].fillna("").astype(str)
    df["merchant"] = df["merchant"].fillna("").astype(str)
    df["amount_abs"] = df["amount"].abs()
    df["month"] = df["date"].dt.to_period("M").astype(str)
    return df


def get_portfolio_summary() -> dict:
    """Return current investment positions valued using cached TR prices."""
    assets_df = get_assets()
    tr_prices = get_tr_prices()
    positions = []
    total_value = 0.0
    unpriced = []

    if not assets_df.empty:
        for _, row in assets_df.iterrows():
            ticker = str(row.get("ticker") or "")
            shares = float(row.get("shares") or 0)
            price = tr_prices.get(ticker)
            value = round(shares * float(price), 2) if price is not None else None
            if value is not None:
                total_value += value
            else:
                unpriced.append(row["name"])
            positions.append({
                "name": row["name"],
                "ticker": ticker,
                "shares": round(shares, 6),
                "price_eur": round(float(price), 4) if price is not None else None,
                "value_eur": value,
                "source": row.get("source") or "manual",
            })

    for p in positions:
        if p["value_eur"] is not None and total_value > 0:
            p["weight_pct"] = round(p["value_eur"] / total_value * 100, 1)
        else:
            p["weight_pct"] = None

    positions.sort(key=lambda x: x["value_eur"] or 0, reverse=True)
    return {
        "total_value_eur": round(total_value, 2),
        "position_count": len(positions),
        "unpriced_positions": unpriced,
        "positions": positions,
    }


def get_spending_analytics(date_from: str | None = None, date_to: str | None = None) -> dict:
    """Compute spending summary matching dashboard conventions (joint share + exclusions)."""
    df = _adjusted_transactions()
    if df.empty:
        return {"error": "No transactions found."}
    if date_from:
        df = df[df["date"] >= pd.Timestamp(date_from)]
    if date_to:
        df = df[df["date"] <= pd.Timestamp(date_to)]
    if df.empty:
        return {"error": "No transactions found for this period."}

    debits = df[(df["type"] == "debit") & ~df["category"].isin(SKIP_SPEND_CATEGORIES)]
    credits = df[(df["type"] == "credit") & (df["category"] != TRANSFER_CATEGORY)]

    total_in = float(credits["amount"].sum())
    total_out = float(debits["amount_abs"].sum())
    savings_rate = ((total_in - total_out) / total_in * 100) if total_in > 0 else 0.0

    top_merchants = (
        debits.groupby("merchant")["amount_abs"]
        .sum().sort_values(ascending=False).head(10)
        .round(2).reset_index().rename(columns={"amount_abs": "amount_eur"})
        .to_dict(orient="records")
    )
    by_category = (
        debits[debits["category"].str.strip() != ""]
        .groupby("category")["amount_abs"]
        .sum().sort_values(ascending=False)
        .round(2).reset_index().rename(columns={"amount_abs": "amount_eur"})
        .to_dict(orient="records")
    )
    monthly = (
        debits.groupby("month")["amount_abs"].sum().round(2).to_dict()
    )

    return {
        "period": {"from": date_from, "to": date_to},
        "joint_share_pct": round(_joint_factor() * 100, 1),
        "total_income_eur": round(total_in, 2),
        "total_expenses_eur": round(total_out, 2),
        "net_cashflow_eur": round(total_in - total_out, 2),
        "savings_rate_pct": round(savings_rate, 1),
        "transaction_count": int(len(df)),
        "monthly_expenses_eur": monthly,
        "by_category": by_category,
        "top_merchants": top_merchants,
    }


def get_financial_health_scorecard(include_live_balances: bool = True) -> dict:
    """Complete financial health snapshot: liquid, investments, net worth, burn rate, runway, trend."""
    jf = _joint_factor()
    bank_accs_df = get_bank_accounts()
    bank_accounts = []
    non_eur_accounts = []
    api_eur_total = 0.0

    if not bank_accs_df.empty:
        for _, row in bank_accs_df.iterrows():
            aid = str(row["account_id"] or "")
            if not aid or aid.startswith("your-"):
                continue
            is_joint = bool(row.get("is_joint", 0))
            bal, curr = _fetch_balance_with_currency(aid) if include_live_balances else (None, row.get("currency") or "")
            curr = curr or str(row.get("currency") or "EUR")
            entry = {
                "name": row["display_name"],
                "currency": curr,
                "is_joint": is_joint,
                "raw_balance": round(bal, 2) if bal is not None else None,
            }
            if bal is not None:
                if curr.upper() == "EUR":
                    my_share = round(bal * (jf if is_joint else 1.0), 2)
                    entry["your_share_eur"] = my_share
                    api_eur_total += my_share
                else:
                    entry["note"] = f"Non-EUR ({curr}); excluded from EUR sum"
                    non_eur_accounts.append(entry)
            bank_accounts.append(entry)

    # Savings accounts
    savings_df = get_savings_accounts()
    liquid_savings = []
    investment_savings = []
    liquid_savings_total = 0.0
    investment_savings_total = 0.0

    if not savings_df.empty:
        for _, acc in savings_df.iterrows():
            eff = round(effective_balance(acc), 2)
            item = {
                "name": acc["name"],
                "type": acc["type"],
                "stored_balance_eur": round(float(acc["balance"]), 2),
                "effective_balance_eur": eff,
                "balance_date": acc.get("balance_date"),
                "monthly_contribution_eur": float(acc.get("monthly_contribution") or 0),
                "interest_rate_pct": float(acc["interest_rate"]) if pd.notna(acc.get("interest_rate")) and acc.get("interest_rate") else None,
                "maturity_date": acc.get("maturity_date") or None,
            }
            if acc["type"] == "flexible":
                liquid_savings.append(item)
                liquid_savings_total += eff
            else:
                investment_savings.append(item)
                investment_savings_total += eff

    portfolio = get_portfolio_summary()
    liquid_total = round(api_eur_total + liquid_savings_total, 2)
    investments_total = round(portfolio["total_value_eur"] + investment_savings_total, 2)
    net_worth = round(liquid_total + investments_total, 2)

    # Spending & savings baseline over last 3 active months
    tx_df = _adjusted_transactions()
    monthly_salary = float(get_state("monthly_salary") or 0)
    monthly_budget = float(get_state("monthly_expense_budget") or 0)
    avg_monthly_expenses = None
    avg_monthly_income = None
    avg_monthly_savings = None
    savings_rate_pct = None
    recent_months_breakdown = []

    if not tx_df.empty:
        debits = tx_df[(tx_df["type"] == "debit") & ~tx_df["category"].isin(SKIP_SPEND_CATEGORIES)]
        credits = tx_df[(tx_df["type"] == "credit") & (tx_df["category"] != TRANSFER_CATEGORY)]
        months = sorted(tx_df["month"].unique())
        # Prefer up to 3 most recent months that have debit data
        active_months = [m for m in months if m in set(debits["month"].unique())][-3:]
        if active_months:
            exp_vals = []
            inc_vals = []
            for m in active_months:
                m_exp = float(debits[debits["month"] == m]["amount_abs"].sum())
                m_inc = float(credits[credits["month"] == m]["amount"].sum())
                exp_vals.append(m_exp)
                inc_vals.append(m_inc)
                recent_months_breakdown.append({
                    "month": m,
                    "income_eur": round(m_inc, 2),
                    "expenses_eur": round(m_exp, 2),
                    "net_eur": round(m_inc - m_exp, 2),
                })
            avg_monthly_expenses = round(sum(exp_vals) / len(exp_vals), 2)
            avg_monthly_income = round(sum(inc_vals) / len(inc_vals), 2)
            base_income = monthly_salary if monthly_salary > 0 else avg_monthly_income
            if base_income and base_income > 0:
                avg_monthly_savings = round(base_income - avg_monthly_expenses, 2)
                savings_rate_pct = round(avg_monthly_savings / base_income * 100, 1)

    runway_months = (
        round(liquid_total / avg_monthly_expenses, 1)
        if (avg_monthly_expenses and avg_monthly_expenses > 0)
        else None
    )

    # Net worth trend from wealth_snapshots
    snaps = get_wealth_snapshots()
    trend = None
    if not snaps.empty:
        snaps = snaps.sort_values("date")
        first = snaps.iloc[0]
        latest = snaps.iloc[-1]
        trend = {
            "earliest_date": str(first["date"]),
            "earliest_net_worth_eur": round(float(first["net_worth"]), 2),
            "latest_snapshot_date": str(latest["date"]),
            "latest_snapshot_net_worth_eur": round(float(latest["net_worth"]), 2),
            "change_since_earliest_eur": round(net_worth - float(first["net_worth"]), 2),
            "snapshot_count": int(len(snaps)),
        }

    # Goals
    goals_df = get_goals()
    goals = []
    if not goals_df.empty:
        for _, g in goals_df.iterrows():
            target = float(g["target_amount"])
            remaining = max(target - net_worth, 0.0)
            months_to_go = (
                round(remaining / avg_monthly_savings, 1)
                if (avg_monthly_savings and avg_monthly_savings > 0 and remaining > 0)
                else None
            )
            goals.append({
                "name": g["name"],
                "target_eur": round(target, 2),
                "current_net_worth_eur": net_worth,
                "remaining_eur": round(remaining, 2),
                "progress_pct": round(min(net_worth / target * 100, 100.0), 1) if target > 0 else 0.0,
                "months_to_goal_at_current_savings": months_to_go,
                "notes": g.get("notes") or "",
            })

    return {
        "as_of": date.today().isoformat(),
        "last_bank_sync": get_state("last_sync"),
        "net_worth_eur": net_worth,
        "liquid_total_eur": liquid_total,
        "investments_total_eur": investments_total,
        "allocation_pct": {
            "liquid": round(liquid_total / net_worth * 100, 1) if net_worth else 0.0,
            "investments": round(investments_total / net_worth * 100, 1) if net_worth else 0.0,
        },
        "cashflow": {
            "monthly_salary_eur": monthly_salary,
            "monthly_expense_budget_eur": monthly_budget,
            "joint_share_pct": round(jf * 100, 1),
            "avg_monthly_expenses_eur": avg_monthly_expenses,
            "avg_monthly_savings_eur": avg_monthly_savings,
            "savings_rate_pct": savings_rate_pct,
            "emergency_runway_months": runway_months,
            "recent_months": recent_months_breakdown,
        },
        "bank_accounts": bank_accounts,
        "non_eur_accounts": non_eur_accounts,
        "liquid_savings": liquid_savings,
        "investment_savings": investment_savings,
        "portfolio": portfolio,
        "wealth_trend": trend,
        "goals": goals,
    }


def _amortize_loan(loan_eur: float, annual_rate_pct: float, annual_tilgung_pct: float, years: int) -> tuple[float, list[dict]]:
    if loan_eur <= 0:
        return 0.0, [{"year": y, "interest_eur": 0.0, "principal_eur": 0.0, "end_balance_eur": 0.0} for y in range(1, years + 1)]
    r_m = (annual_rate_pct / 100.0) / 12.0
    annuity_m = loan_eur * ((annual_rate_pct + annual_tilgung_pct) / 100.0) / 12.0
    bal = loan_eur
    schedule = []
    for y in range(1, years + 1):
        yr_int = 0.0
        yr_prin = 0.0
        for _ in range(12):
            if bal <= 0:
                break
            interest = bal * r_m
            pay = min(annuity_m, bal + interest)
            principal = max(0.0, pay - interest)
            bal = max(0.0, bal - principal)
            yr_int += interest
            yr_prin += principal
        schedule.append({
            "year": y,
            "interest_eur": round(yr_int, 2),
            "principal_eur": round(yr_prin, 2),
            "end_balance_eur": round(bal, 2),
        })
    return round(annuity_m, 2), schedule


def simulate_flat_purchase(
    price_eur: float,
    bundesland: str = "Berlin",
    equity_eur: float | None = None,
    interest_rate_pct: float = 3.6,
    tilgung_pct: float = 2.0,
    current_warm_rent_eur: float | None = None,
    hausgeld_monthly_eur: float = 350.0,
    broker_fee_pct: float = 3.57,
    notary_and_registry_pct: float = 2.0,
    own_use: bool = True,
    gross_rental_yield_pct: float = 3.8,
    afa_rate_pct: float = 2.0,
    building_share_pct: float = 80.0,
    marginal_tax_rate_pct: float = 44.31,
    property_appreciation_pct: float = 2.5,
    etf_return_pct: float = 7.0,
    rent_growth_pct: float = 2.5,
    horizon_years: int = 10,
    monthly_budget_eur: float = 2800.0,
    emergency_reserve_eur: float = 18000.0,
) -> dict:
    """Deterministic German flat-purchase calculator: Eigennutzung, Kapitalanlage (§23 EStG + AfA), and Rent + ETFs."""
    bl_key = (bundesland or "Berlin").strip().lower()
    grest_pct = GRUNDERWERBSTEUER_PCT.get(bl_key, 6.0)
    kaufnebenkosten_pct = grest_pct + notary_and_registry_pct + broker_fee_pct
    kaufnebenkosten_eur = round(price_eur * kaufnebenkosten_pct / 100.0, 2)
    total_cost_eur = round(price_eur + kaufnebenkosten_eur, 2)

    if equity_eur is None:
        # Eigennutzung default: Kaufnebenkosten + 10%; Kapitalanlage default: Kaufnebenkosten only (100% financing)
        equity_eur = round(kaufnebenkosten_eur + (price_eur * 0.10 if own_use else 0.0), 2)

    loan_eur = max(0.0, round(total_cost_eur - equity_eur, 2))
    ltv_pct = round(loan_eur / price_eur * 100.0, 1) if price_eur > 0 else 0.0

    monthly_annuity, schedule = _amortize_loan(loan_eur, interest_rate_pct, tilgung_pct, horizon_years)
    y1 = schedule[0] if schedule else {"interest_eur": 0.0, "principal_eur": 0.0, "end_balance_eur": loan_eur}
    monthly_interest_y1 = round(y1["interest_eur"] / 12.0, 2)
    monthly_principal_y1 = round(y1["principal_eur"] / 12.0, 2)
    total_monthly_housing = round(monthly_annuity + hausgeld_monthly_eur, 2)

    years_to_payoff = None
    annual_rate = interest_rate_pct / 100.0
    annual_tilgung = tilgung_pct / 100.0
    if loan_eur > 0 and annual_tilgung > 0 and annual_rate > 0:
        r_m = annual_rate / 12.0
        if monthly_annuity > loan_eur * r_m:
            n_months = -math.log(1 - (loan_eur * r_m) / monthly_annuity) / math.log(1 + r_m)
            years_to_payoff = round(n_months / 12.0, 1)

    snap = get_financial_health_scorecard(include_live_balances=False)
    starting_nw = float(snap["net_worth_eur"])
    remaining_liquid = round(snap["liquid_total_eur"] - equity_eur, 2)
    remaining_net_worth_outside_flat = round(starting_nw - equity_eur, 2)

    # Kapitalanlage specifics (Year 1 + multi-year tax shield)
    kapitalanlage_details = None
    annual_kaltmiete_y1 = round(price_eur * (gross_rental_yield_pct / 100.0), 2)
    monthly_kaltmiete_y1 = round(annual_kaltmiete_y1 / 12.0, 2)
    # ~35% of Hausgeld is non-recoverable (Verwaltung + Instandhaltungsrücklage)
    monthly_non_rec_hausgeld_y1 = round(hausgeld_monthly_eur * 0.35, 2)
    annual_afa = round(total_cost_eur * (building_share_pct / 100.0) * (afa_rate_pct / 100.0), 2)
    taxable_rental_y1 = round(
        annual_kaltmiete_y1 - y1["interest_eur"] - (monthly_non_rec_hausgeld_y1 * 12.0) - annual_afa,
        2,
    )
    annual_tax_effect_y1 = round(-taxable_rental_y1 * (marginal_tax_rate_pct / 100.0), 2)
    monthly_tax_shield_y1 = round(annual_tax_effect_y1 / 12.0, 2)
    monthly_net_out_of_pocket_y1 = round(
        monthly_annuity + monthly_non_rec_hausgeld_y1 - monthly_kaltmiete_y1 - monthly_tax_shield_y1,
        2,
    )
    kapitalanlage_details = {
        "gross_rental_yield_pct": gross_rental_yield_pct,
        "monthly_kaltmiete_y1_eur": monthly_kaltmiete_y1,
        "monthly_non_recoverable_hausgeld_y1_eur": monthly_non_rec_hausgeld_y1,
        "building_cost_basis_eur": round(total_cost_eur * (building_share_pct / 100.0), 2),
        "afa_rate_pct": afa_rate_pct,
        "annual_afa_depreciation_eur": annual_afa,
        "taxable_rental_result_y1_eur": taxable_rental_y1,
        "marginal_tax_rate_pct": marginal_tax_rate_pct,
        "monthly_tax_shield_y1_eur": monthly_tax_shield_y1,
        "monthly_net_cash_effort_after_tax_y1_eur": monthly_net_out_of_pocket_y1,
        "spekulationsfrist_note": "Tax-free capital gains (incl. recaptured AfA) if sold after >=10 years under § 23 EStG.",
    }

    rent_comparison = None
    base_rent = current_warm_rent_eur if current_warm_rent_eur is not None else 1300.0
    if current_warm_rent_eur is not None:
        monthly_delta = round(total_monthly_housing - current_warm_rent_eur, 2)
        unrecoverable_monthly_y1 = round(monthly_interest_y1 + hausgeld_monthly_eur, 2)
        rent_comparison = {
            "current_warm_rent_eur": round(current_warm_rent_eur, 2),
            "monthly_cashflow_delta_vs_rent_eur": monthly_delta,
            "unrecoverable_monthly_cost_y1_eur": unrecoverable_monthly_y1,
            "principal_built_monthly_y1_eur": monthly_principal_y1,
            "kaufnebenkosten_breakeven_note": (
                f"€{kaufnebenkosten_eur:,.0f} upfront Kaufnebenkosten are sunk transaction costs; "
                "owning typically needs a 7–10+ year horizon in Germany to break even vs. renting + ETF investing."
            ),
        }

    # Horizon wealth comparison (Apples-to-Apples monthly budget across Eigennutzung, Kapitalanlage, Rent+ETF)
    etf_tax_factor = 1.0 - (0.26375 * 0.70)  # 18.4625% effective German ETF tax after 30% Teilfreistellung
    r_etf_m = (1.0 + etf_return_pct / 100.0) ** (1.0 / 12.0) - 1.0

    def _grow_etf_and_cash(start_nw: float, eq_used: float, monthly_surpluses: list[float]) -> float:
        rem = start_nw - eq_used
        cash = min(max(0.0, rem), emergency_reserve_eur)
        etf_val = max(0.0, rem - cash)
        if rem < 0:
            etf_val = rem  # deficit
        etf_basis = max(0.0, etf_val)
        for yr_idx, m_surplus in enumerate(monthly_surpluses):
            cash *= 1.02  # 2% interest on cash reserve
            for _ in range(12):
                etf_val = etf_val * (1.0 + r_etf_m) + m_surplus
                if m_surplus > 0:
                    etf_basis += m_surplus
        gains = max(0.0, etf_val - etf_basis)
        etf_after_tax = etf_val - gains * (1.0 - etf_tax_factor)
        return round(cash + etf_after_tax, 0)

    eig_surpluses = []
    kap_surpluses = []
    rent_surpluses = []
    for y_idx in range(horizon_years):
        rent_y = base_rent * ((1.0 + rent_growth_pct / 100.0) ** y_idx)
        hg_y = hausgeld_monthly_eur * ((1.02) ** y_idx)
        eig_out_m = monthly_annuity + hg_y
        eig_surpluses.append(monthly_budget_eur - eig_out_m)

        # Kapitalanlage at same price_eur & equity_eur
        km_y = annual_kaltmiete_y1 * ((1.02) ** y_idx)
        nr_hg_y = (monthly_non_rec_hausgeld_y1 * 12.0) * ((1.02) ** y_idx)
        int_y = schedule[y_idx]["interest_eur"]
        tax_res_y = km_y - int_y - nr_hg_y - annual_afa
        tax_shield_y = -tax_res_y * (marginal_tax_rate_pct / 100.0)
        kap_flat_net_m = (monthly_annuity * 12.0 + nr_hg_y - km_y - tax_shield_y) / 12.0
        kap_surpluses.append(monthly_budget_eur - (rent_y + kap_flat_net_m))

        rent_surpluses.append(monthly_budget_eur - rent_y)

    prop_end_val = price_eur * ((1.0 + property_appreciation_pct / 100.0) ** horizon_years) * 0.985  # 1.5% exit friction
    end_loan = schedule[-1]["end_balance_eur"] if schedule else loan_eur
    # §23 EStG: Eigennutzung always tax-free; Kapitalanlage tax-free if horizon_years >= 10
    kap_cap_gains_tax = 0.0 if horizon_years >= 10 else max(0.0, (prop_end_val - total_cost_eur + annual_afa * horizon_years)) * (marginal_tax_rate_pct / 100.0)

    eig_fin = _grow_etf_and_cash(starting_nw, equity_eur, eig_surpluses)
    kap_fin = _grow_etf_and_cash(starting_nw, equity_eur, kap_surpluses)
    rent_fin = _grow_etf_and_cash(starting_nw, 0.0, rent_surpluses)

    horizon_comparison = {
        "horizon_years": horizon_years,
        "monthly_housing_and_investing_budget_eur": monthly_budget_eur,
        "starting_net_worth_eur": round(starting_nw, 0),
        "eigennutzung_after_tax_nw_eur": round((prop_end_val - end_loan) + eig_fin, 0),
        "kapitalanlage_plus_rent_after_tax_nw_eur": round((prop_end_val - end_loan - kap_cap_gains_tax) + kap_fin, 0),
        "rent_plus_etf_after_tax_nw_eur": round(rent_fin, 0),
    }

    return {
        "inputs": {
            "price_eur": price_eur,
            "bundesland": bundesland,
            "mode": "eigennutzung" if own_use else "kapitalanlage",
            "own_use": own_use,
            "interest_rate_pct": interest_rate_pct,
            "tilgung_pct": tilgung_pct,
            "hausgeld_monthly_eur": hausgeld_monthly_eur,
        },
        "acquisition_costs": {
            "grunderwerbsteuer_pct": grest_pct,
            "notary_and_registry_pct": notary_and_registry_pct,
            "broker_fee_pct": broker_fee_pct,
            "kaufnebenkosten_pct": round(kaufnebenkosten_pct, 2),
            "kaufnebenkosten_eur": kaufnebenkosten_eur,
            "total_cost_eur": total_cost_eur,
        },
        "financing": {
            "equity_eur": round(equity_eur, 2),
            "loan_eur": loan_eur,
            "ltv_pct": ltv_pct,
            "monthly_annuity_eur": monthly_annuity,
            "monthly_interest_year1_eur": monthly_interest_y1,
            "monthly_principal_year1_eur": monthly_principal_y1,
            "total_monthly_housing_eur": total_monthly_housing,
            "remaining_loan_at_horizon_eur": end_loan,
            "estimated_years_to_payoff_at_constant_rate": years_to_payoff,
        },
        "kapitalanlage": kapitalanlage_details,
        "liquidity_check": {
            "equity_covers_kaufnebenkosten": equity_eur >= kaufnebenkosten_eur,
            "current_liquid_savings_only_eur": snap["liquid_total_eur"],
            "remaining_liquid_after_equity_eur": remaining_liquid,
            "remaining_net_worth_outside_flat_eur": remaining_net_worth_outside_flat,
            "note": "Live checking balances excluded from quick check; verify full liquid buffer before committing.",
        },
        "rent_comparison": rent_comparison,
        "horizon_comparison": horizon_comparison,
    }


def simulate_pkv_vs_gkv(
    age: int,
    gross_annual_eur: float,
    pkv_monthly_total_eur: float = 650.0,
    gkv_zusatzbeitrag_pct: float = 2.5,
    kids_planned: int = 0,
    pkv_per_child_monthly_eur: float = 180.0,
    years_until_kids: int = 2,
    retirement_age: int = 67,
    life_expectancy: int = 85,
    pkv_annual_increase_pct: float = 3.5,
    gkv_annual_increase_pct: float = 3.0,
    marginal_tax_rate_pct: float = 42.0,
    jaeg_eur: float = 77400.0,
    bbg_eur: float = 69750.0,
) -> dict:
    """Deterministic Germany PKV vs. GKV comparison (cashflow + lifetime projection)."""
    eligible_for_pkv = gross_annual_eur >= jaeg_eur

    # GKV + Pflegeversicherung (approximate employee share, capped at BBG)
    capped_monthly = min(gross_annual_eur, bbg_eur) / 12.0
    gkv_total_rate = (14.6 + gkv_zusatzbeitrag_pct) / 100.0
    gkv_monthly_total = capped_monthly * gkv_total_rate
    gkv_employee_monthly = gkv_monthly_total / 2.0
    employer_max_subsidy = gkv_monthly_total / 2.0

    # Pflegeversicherung (rough employee share ~1.8% with kids, ~2.4% childless)
    pv_employee_rate = 0.018 if kids_planned > 0 else 0.024
    pv_monthly_employee = capped_monthly * pv_employee_rate

    # PKV employee share (employer pays 50% up to GKV employer max subsidy)
    pkv_employer_subsidy = min(pkv_monthly_total_eur / 2.0, employer_max_subsidy)
    pkv_employee_monthly = pkv_monthly_total_eur - pkv_employer_subsidy

    # Tax deductibility (GKV ~96% deductible; PKV Basisanteil ~80% deductible)
    tax_rate = marginal_tax_rate_pct / 100.0
    gkv_net_monthly = (gkv_employee_monthly + pv_monthly_employee) * (1 - 0.96 * tax_rate)
    pkv_net_monthly = (pkv_employee_monthly + pv_monthly_employee) * (1 - 0.80 * tax_rate)
    monthly_net_savings_today = round(gkv_net_monthly - pkv_net_monthly, 2)

    # Lifetime projection (today -> life_expectancy)
    working_years = max(0, retirement_age - age)
    retirement_years = max(0, life_expectancy - retirement_age)
    gkv_cum = 0.0
    pkv_cum = 0.0

    for y in range(working_years + retirement_years):
        gkv_factor = (1 + gkv_annual_increase_pct / 100.0) ** y
        pkv_factor = (1 + pkv_annual_increase_pct / 100.0) ** y

        if y < working_years:
            gkv_yr = gkv_net_monthly * 12 * gkv_factor
            # Add per-child PKV cost for 20 years starting after years_until_kids
            kids_active = kids_planned if (years_until_kids <= y < years_until_kids + 20) else 0
            kids_emp_monthly = kids_active * pkv_per_child_monthly_eur * 0.5  # assume employer subsidy / split
            pkv_yr = (pkv_net_monthly + kids_emp_monthly * (1 - 0.80 * tax_rate)) * 12 * pkv_factor
        else:
            # In retirement: GKV is ~half of pension rate (assume ~45% of working max), PKV loses 10% Zuschlag & gets DRV Zuschuss (~8.5% of pension)
            gkv_yr = gkv_net_monthly * 12 * 0.55 * gkv_factor
            pkv_yr = (pkv_monthly_total_eur * 0.80) * 12 * (1 - 0.25) * pkv_factor

        gkv_cum += gkv_yr
        pkv_cum += pkv_yr

    return {
        "assumptions": {
            "age": age,
            "gross_annual_eur": gross_annual_eur,
            "jaeg_eur": jaeg_eur,
            "bbg_eur": bbg_eur,
            "gkv_zusatzbeitrag_pct": gkv_zusatzbeitrag_pct,
            "pkv_monthly_total_eur": pkv_monthly_total_eur,
            "kids_planned": kids_planned,
            "pkv_annual_increase_pct": pkv_annual_increase_pct,
            "gkv_annual_increase_pct": gkv_annual_increase_pct,
            "retirement_age": retirement_age,
            "life_expectancy": life_expectancy,
        },
        "eligibility": {
            "above_jaeg": eligible_for_pkv,
            "gap_to_jaeg_eur": round(max(0.0, jaeg_eur - gross_annual_eur), 2),
        },
        "today_monthly_eur": {
            "gkv_employee_gross_eur": round(gkv_employee_monthly + pv_monthly_employee, 2),
            "gkv_employee_after_tax_eur": round(gkv_net_monthly, 2),
            "pkv_employee_gross_eur": round(pkv_employee_monthly + pv_monthly_employee, 2),
            "pkv_employee_after_tax_eur": round(pkv_net_monthly, 2),
            "pkv_monthly_net_savings_today_eur": monthly_net_savings_today,
        },
        "lifetime_projection_eur": {
            "gkv_cumulative_after_tax_eur": round(gkv_cum, 0),
            "pkv_cumulative_after_tax_eur": round(pkv_cum, 0),
            "pkv_minus_gkv_eur": round(pkv_cum - gkv_cum, 0),
            "cheaper_over_lifetime": "PKV" if pkv_cum < gkv_cum else "GKV",
        },
        "key_german_caveats": [
            "Switching back from PKV to GKV is very restricted after age 55.",
            "GKV includes free Familienversicherung for children & non-working spouse; PKV charges per child.",
            "During Elternzeit, PKV members pay full premiums without employer subsidy unless planned for.",
            "If you invest the monthly PKV savings into ETFs, compounding can offset higher PKV premiums in retirement.",
        ],
    }
