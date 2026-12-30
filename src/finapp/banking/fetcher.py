import jwt
import time
import json
import secrets
import requests
from urllib.parse import urlparse, parse_qs
from finapp.config import APP_ID, BASE_URL, PRIVATE_KEY_PATH, REDIRECT_URL
from datetime import date, timedelta
from finapp.db import (init_db, upsert_transactions, get_state, set_state,
                       get_bank_connections, add_bank_connection,
                       get_bank_accounts, upsert_bank_account,
                       set_bank_connection_status,
                       get_transactions_for_account, get_internal_transfer_credits,
                       save_wealth_snapshots_batch)


class ConsentExpiredError(Exception):
    """Raised when one or more banks' PSD2 consents have expired.

    Enable Banking consents are valid for 90 days; afterwards the bank returns
    HTTP 401 on data endpoints and the session status becomes CLOSED/EXPIRED.
    The user must reconnect the bank to grant a fresh consent.

    Attributes:
        banks: display names of the affected connections.
        synced: number of transactions successfully synced before the error.
    """

    def __init__(self, banks, synced: int = 0):
        self.banks = list(banks)
        self.synced = synced
        names = ", ".join(self.banks) if self.banks else "a bank"
        super().__init__(
            f"Consent expired for {names}. "
            "Reconnect in the Banks tab to keep syncing."
        )


def _make_token():
    with open(PRIVATE_KEY_PATH) as f:
        private_key = f.read()
    return jwt.encode(
        {"iss": "enablebanking.com", "aud": "api.enablebanking.com",
         "iat": int(time.time()), "exp": int(time.time()) + 3600},
        private_key, algorithm="RS256", headers={"kid": APP_ID}
    )


def _headers():
    return {"Authorization": f"Bearer {_make_token()}"}


# --- Account metadata helpers ---

def fetch_account_details(account_id: str) -> dict:
    """Fetch IBAN, currency, holder name, and joint flag from GET /accounts/{id}/details."""
    try:
        resp = requests.get(
            f"{BASE_URL}/accounts/{account_id}/details",
            headers=_headers(),
            timeout=15,
        )
        if resp.status_code != 200:
            return {"iban": "", "currency": "", "name": "", "is_joint": 0}
        data = resp.json() or {}
    except Exception:
        return {"iban": "", "currency": "", "name": "", "is_joint": 0}

    acc_id_obj = data.get("account_id") or {}
    iban = (acc_id_obj.get("iban") if isinstance(acc_id_obj, dict) else "") or ""
    if not iban:
        for id_entry in data.get("all_account_ids") or []:
            if isinstance(id_entry, dict) and id_entry.get("scheme_name") == "IBAN":
                iban = id_entry.get("identification", "") or ""
                break
    if not iban:
        for id_entry in data.get("all_account_ids") or []:
            if isinstance(id_entry, dict) and id_entry.get("scheme_name") == "BBAN":
                iban = id_entry.get("identification", "") or ""
                break

    currency = str(data.get("currency") or "").upper()
    holder_name = str(data.get("name") or "")
    product_name = str(data.get("product") or "")
    is_joint = 1 if "&" in holder_name else 0
    return {
        "iban": iban,
        "currency": currency,
        "name": holder_name or product_name,
        "is_joint": is_joint,
    }


def build_account_label(base_name: str, index: int, iban: str = "",
                        currency: str = "", is_joint: int | bool = 0) -> str:
    """Build a clear human-readable account label including Personal/Joint and currency."""
    curr = (currency or "").upper().strip()
    if is_joint:
        label = f"{base_name} Joint"
    elif iban:
        label = f"{base_name} ({iban[-4:]})"
    else:
        label = f"{base_name} {index + 1}"
    if curr:
        label += f" ({curr})"
    return label


def _extract_or_fetch_account_meta(acc, index: int) -> tuple[str, str, str, int]:
    """Return (account_id, iban, currency, is_joint) from session entry + /details fallback."""
    if isinstance(acc, dict):
        account_id = acc.get("uid", "")
        if not account_id:
            raise ValueError(
                f"Account {index + 1} has no 'uid' field. "
                f"Available keys: {list(acc.keys())}. "
                "Please report this so support for this bank can be added."
            )
        currency = str(acc.get("currency") or "").upper()
        acc_id_obj = acc.get("account_id") or {}
        iban = (acc_id_obj.get("iban") if isinstance(acc_id_obj, dict) else "") or ""
        if not iban:
            for id_entry in acc.get("all_account_ids") or []:
                if isinstance(id_entry, dict) and id_entry.get("scheme_name") == "IBAN":
                    iban = id_entry.get("identification", "") or ""
                    break
        if not iban:
            for id_entry in acc.get("all_account_ids") or []:
                if isinstance(id_entry, dict) and id_entry.get("scheme_name") == "BBAN":
                    iban = id_entry.get("identification", "") or ""
                    break
        holder_name = str(acc.get("name") or "")
        is_joint = 1 if "&" in holder_name else 0
    else:
        account_id = str(acc)
        iban = ""
        currency = ""
        holder_name = ""
        is_joint = 0

    if not iban or not currency or not holder_name:
        det = fetch_account_details(account_id)
        iban = iban or det["iban"]
        currency = currency or det["currency"]
        if det["is_joint"]:
            is_joint = 1

    return account_id, iban, currency, is_joint


# --- Bank discovery ---

def list_banks(country: str = None) -> list[dict]:
    """Return list of supported banks from Enable Banking. Each item has 'name' and 'country'."""
    params = {}
    if country:
        params["country"] = country
    resp = requests.get(f"{BASE_URL}/aspsps", headers=_headers(), params=params)
    resp.raise_for_status()
    return resp.json().get("aspsps", [])


# --- OAuth flow ---

def initiate_auth(bank_name: str, bank_country: str) -> tuple[str, str]:
    """Start OAuth for a bank. Returns (authorization_url, state_token)."""
    valid_until = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() + 90 * 86400))
    state = secrets.token_urlsafe(32)
    payload = {
        "access": {"valid_until": valid_until},
        "aspsp": {"name": bank_name, "country": bank_country},
        "state": state,
        "redirect_url": REDIRECT_URL,
        "psu_type": "personal",
    }
    resp = requests.post(f"{BASE_URL}/auth", headers=_headers(), json=payload)
    resp.raise_for_status()
    return resp.json()["url"], state


def complete_auth(redirect_url: str, bank_name: str, bank_country: str,
                  display_name: str, expected_state: str = None) -> tuple[str, int]:
    """
    Exchange the auth code from the redirect URL for a session.
    Discovers accounts and saves everything to the DB.
    Returns (session_id, number_of_accounts_found).
    """
    parsed = urlparse(redirect_url)
    if expected_state is not None:
        actual_state = parse_qs(parsed.query).get("state", [None])[0]
        if actual_state != expected_state:
            raise ValueError("OAuth state mismatch — possible CSRF attempt. Please try connecting again.")
    code = parse_qs(parsed.query).get("code", [None])[0]
    if not code:
        raise ValueError("No authorization code found in the redirect URL.")

    resp = requests.post(f"{BASE_URL}/sessions", headers=_headers(), json={"code": code})
    resp.raise_for_status()
    session_data = resp.json()
    session_id = session_data["session_id"]
    raw_accounts = session_data.get("accounts", [])

    add_bank_connection(
        session_id=session_id,
        bank_name=bank_name,
        bank_country=bank_country,
        display_name=display_name,
    )

    for i, acc in enumerate(raw_accounts):
        account_id, iban, currency, is_joint = _extract_or_fetch_account_meta(acc, i)
        acc_label = build_account_label(display_name, i, iban=iban, currency=currency, is_joint=is_joint)
        upsert_bank_account(
            account_id=account_id,
            session_id=session_id,
            display_name=acc_label,
            iban=iban,
            currency=currency,
            is_joint=is_joint,
            preserve_custom_name=True,
        )

    return session_id, len(raw_accounts)


# --- Session restore (migration from secrets.toml) ---

def restore_session(session_id: str) -> int:
    """
    Import an existing Enable Banking session into the DB.
    Calls GET /sessions/{session_id} to discover accounts, then writes to
    bank_connections and bank_accounts. Returns number of accounts imported.
    Used to migrate users who ran fetch_accounts.py and stored session_id in secrets.toml.
    """
    resp = requests.get(f"{BASE_URL}/sessions/{session_id}", headers=_headers())
    resp.raise_for_status()
    session_data = resp.json()

    aspsp = session_data.get("aspsp", {}) or {}
    bank_name = aspsp.get("name", "") or "Imported Bank"
    bank_country = aspsp.get("country", "") or ""
    raw_accounts = session_data.get("accounts", [])

    add_bank_connection(
        session_id=session_id,
        bank_name=bank_name,
        bank_country=bank_country,
        display_name=bank_name,
    )

    for i, acc in enumerate(raw_accounts):
        account_id, iban, currency, is_joint = _extract_or_fetch_account_meta(acc, i)
        acc_label = build_account_label(bank_name, i, iban=iban, currency=currency, is_joint=is_joint)
        upsert_bank_account(
            account_id=account_id,
            session_id=session_id,
            display_name=acc_label,
            iban=iban,
            currency=currency,
            is_joint=is_joint,
            preserve_custom_name=True,
        )

    return len(raw_accounts)


# --- Account / balance helpers ---

def get_accounts_for_session(session_id: str) -> list[str]:
    resp = requests.get(f"{BASE_URL}/sessions/{session_id}", headers=_headers())
    resp.raise_for_status()
    raw = resp.json().get("accounts", [])
    result = []
    for a in raw:
        if isinstance(a, dict):
            uid = a.get("uid", "")
            if not uid:
                raise ValueError(
                    f"Account object has no 'uid' field. Available keys: {list(a.keys())}."
                )
            result.append(uid)
        else:
            result.append(a)
    return result


def get_session_status(session_id: str) -> str:
    """Return the Enable Banking session status (e.g. 'AUTHORIZED', 'CLOSED',
    'EXPIRED'). Returns '' if it cannot be determined. A 401 here also means the
    consent is no longer usable, so we report it as 'CLOSED'."""
    try:
        resp = requests.get(f"{BASE_URL}/sessions/{session_id}", headers=_headers())
        if resp.status_code == 401:
            return "CLOSED"
        resp.raise_for_status()
        return resp.json().get("status", "") or ""
    except Exception:
        return ""


def get_account_balance(account_id: str) -> float | None:
    """Fetch current balance for a specific account. Returns None if unavailable."""
    try:
        resp = requests.get(
            f"{BASE_URL}/accounts/{account_id}/balances",
            headers=_headers()
        )
        resp.raise_for_status()
        balances = resp.json().get("balances", [])
        for b in balances:
            if b.get("balance_type") in ("CLBD", "CLAV", "ITBD"):
                return float(b["balance_amount"]["amount"])
        if balances:
            return float(balances[0]["balance_amount"]["amount"])
        return None
    except Exception:
        return None


# --- Transaction fetching ---

def _parse_transaction(tx: dict, account_id: str) -> dict:
    amount = tx.get("transaction_amount", {})
    value = float(amount.get("amount", 0))
    indicator = tx.get("credit_debit_indicator", "DBIT").upper()
    if indicator == "DBIT":
        value = -abs(value)
        tx_type = "debit"
    else:
        value = abs(value)
        tx_type = "credit"

    remittance = tx.get("remittance_information", [])
    description = remittance[0] if remittance else ""

    creditor = tx.get("creditor", {}) or {}
    merchant = creditor.get("name", "") or description

    date = tx.get("booking_date") or tx.get("value_date") or ""

    return {
        "id": tx.get("entry_reference") or f"{account_id}-{date}-{value}",
        "account_id": account_id,
        "date": date,
        "amount": value,
        "currency": amount.get("currency", "EUR"),
        "description": description,
        "merchant": merchant,
        "category": "",
        "type": tx_type,
    }


def backfill_wealth_snapshots(account_id: str, months_back: int = 6,
                              current_liquid_savings: float = 0.0,
                              current_investments: float = 0.0,
                              days_back: int | None = None) -> int:
    """
    Reconstruct daily net worth from transaction history and save as wealth snapshots.

    Main account balance is reconstructed by walking backwards from current API balance.
    Liquid savings balance is reconstructed by adding back any Internal Transfer credits
    that happened after each target date (i.e. money that was in savings but has since
    been moved to the main account).
    Investments are carried as a constant (no historical data available).

    Returns the number of snapshots written.
    """
    current_balance = get_account_balance(account_id)
    if current_balance is None:
        raise ValueError("Could not fetch current balance from the API.")

    txs = get_transactions_for_account(account_id)
    if txs.empty:
        raise ValueError("No transactions found for this account.")
    txs["date"] = txs["date"].astype(str)

    transfers = get_internal_transfer_credits(account_id)
    transfers["date"] = transfers["date"].astype(str)

    today = date.today()
    if days_back is not None:
        requested_start = today - timedelta(days=days_back)
    else:
        requested_start = today - timedelta(days=months_back * 30)
    first_tx_date = date.fromisoformat(txs["date"].min())
    start = max(requested_start, first_tx_date)
    total_days = (today - start).days + 1

    rows = []
    for days_ago in range(total_days):
        target = today - timedelta(days=days_ago)
        target_str = target.strftime("%Y-%m-%d")

        # Main account: subtract all non-transfer transactions that happened after target date
        future_tx = txs[txs["date"] > target_str]["amount"].sum()
        bank_balance = current_balance - future_tx

        # Savings: add back any transfers FROM savings that happened after target date
        # (before those transfers, savings had that money)
        future_transfers = transfers[transfers["date"] > target_str]["amount"].sum()
        savings_balance = current_liquid_savings + future_transfers

        liquid = bank_balance + savings_balance
        net_worth = liquid + current_investments
        rows.append((target_str, liquid, current_investments, net_worth))

    save_wealth_snapshots_batch(rows)
    return len(rows)


def fetch_and_store(date_from="2024-01-01", date_to=None):
    if date_to is None:
        date_to = time.strftime("%Y-%m-%d")

    init_db()
    connections = get_bank_connections()
    active = connections[connections["status"] == "active"] if not connections.empty else connections

    if active.empty:
        return 0

    total = 0
    expired = []
    for _, conn_row in active.iterrows():
        try:
            account_ids = get_accounts_for_session(conn_row["session_id"])
        except Exception:
            continue

        consent_dead = False
        for account_id in account_ids:
            if consent_dead:
                break
            continuation_key = None
            while True:
                params = {"date_from": date_from, "date_to": date_to}
                if continuation_key:
                    params["continuation_key"] = continuation_key

                resp = requests.get(
                    f"{BASE_URL}/accounts/{account_id}/transactions",
                    headers=_headers(),
                    params=params,
                )
                if resp.status_code == 401:
                    # PSD2 consent expired — flag the bank and stop hitting it.
                    set_bank_connection_status(conn_row["session_id"], "expired")
                    expired.append(conn_row["display_name"])
                    consent_dead = True
                    break
                resp.raise_for_status()
                data = resp.json()

                txs = data.get("transactions", [])
                rows = [_parse_transaction(tx, account_id) for tx in txs]
                upsert_transactions(rows)
                total += len(rows)

                continuation_key = data.get("continuation_key")
                if not continuation_key:
                    break

    if total > 0:
        try:
            from finapp.agent import apply_rules
            apply_rules()
        except Exception:
            pass

    if expired:
        raise ConsentExpiredError(expired, synced=total)
    return total
