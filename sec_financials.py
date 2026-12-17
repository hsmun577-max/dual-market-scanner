"""Read US issuer fundamentals from SEC XBRL company facts.

Yahoo Finance quoteSummary is rate limited and sometimes answers 404 ("No fundamentals
data found for symbol") for a perfectly valid ticker. When that happens the quarterly
statement the forecast needs still exists at the SEC, which is the primary source for US
issuers. This module reads only reported values: a concept the filing does not carry stays
missing, and nothing is interpolated or filled from a different period.
"""

import math
from datetime import date, datetime, timedelta

import requests

FACTS_URL = "https://data.sec.gov/api/xbrl/companyfacts/CIK{cik:010d}.json"
COMPANY_TICKERS_URL = "https://www.sec.gov/files/company_tickers.json"
# SEC's fair-access policy rejects a User-Agent without a contact address (HTTP 403),
# which is what made every EDGAR lookup in the Actions log fail. The address is a project
# alias, not a person; SEC_CONTACT_EMAIL overrides it when the owner wants their own.
DEFAULT_CONTACT = "scanner@invalid.example"


def user_agent():
    import os
    contact = os.getenv("SEC_CONTACT_EMAIL", "").strip() or DEFAULT_CONTACT
    return f"Dual Market Scanner research {contact}"

REVENUE_TAGS = ("RevenueFromContractWithCustomerExcludingAssessedTax", "Revenues",
                "RevenueFromContractWithCustomerIncludingAssessedTax", "SalesRevenueNet")
OPERATING_INCOME_TAGS = ("OperatingIncomeLoss",)
NET_INCOME_TAGS = ("NetIncomeLoss",)
OCF_TAGS = ("NetCashProvidedByUsedInOperatingActivities",
            "NetCashProvidedByUsedInOperatingActivitiesContinuingOperations")
CAPEX_TAGS = ("PaymentsToAcquirePropertyPlantAndEquipment", "PaymentsToAcquireProductiveAssets")
EQUITY_TAGS = ("StockholdersEquity", "StockholdersEquityIncludingPortionAttributableToNoncontrollingInterest")
DEBT_TAGS = ("LongTermDebtNoncurrent", "LongTermDebt")
DEBT_CURRENT_TAGS = ("LongTermDebtCurrent", "DebtCurrent")
CASH_TAGS = ("CashAndCashEquivalentsAtCarryingValue", "CashCashEquivalentsRestrictedCashAndRestrictedCashEquivalents")
EPS_TAGS = ("EarningsPerShareDiluted", "EarningsPerShareBasic")

QUARTER_MIN_DAYS, QUARTER_MAX_DAYS = 75, 105


def _number(value):
    return (float(value) if isinstance(value, (int, float)) and not isinstance(value, bool)
            and math.isfinite(value) else None)


def _unit_facts(document, tags, unit="USD"):
    """All facts of the first tag that reports values in ``unit``."""
    facts = document.get("facts", {}) if isinstance(document, dict) else {}
    for tag in tags:
        node = facts.get("us-gaap", {}).get(tag) or facts.get("ifrs-full", {}).get(tag)
        if not node:
            continue
        rows = node.get("units", {}).get(unit)
        if rows:
            return tag, rows
    return None, []


def _duration_days(row):
    try:
        start = date.fromisoformat(row["start"])
        end = date.fromisoformat(row["end"])
    except (KeyError, TypeError, ValueError):
        return None
    return (end - start).days


def _available_facts(rows, today):
    """Latest revision per period available by the as-of date (end-of-day basis).

    A missing/invalid filed date cannot establish historical availability. Distinct
    filings of one quarter never count as multiple quarters in trailing EPS.
    """
    picked = {}
    for row in rows:
        value = _number(row.get('val'))
        try:
            end = date.fromisoformat(row['end'])
            filed = date.fromisoformat(row['filed'])
        except (KeyError, TypeError, ValueError):
            continue
        if value is None or end > today or filed > today or filed < end:
            continue
        rank = (filed, str(row.get('accn') or ''), str(row.get('start') or ''))
        if end not in picked or rank > picked[end][0]:
            picked[end] = (rank, value, row)
    return [(end, item[1], item[2]) for end, item in sorted(picked.items())]


def quarterly_rows(rows, today):
    """Distinct, already-filed quarter facts, in ascending period order."""
    return _available_facts([row for row in rows
                             if _duration_days(row) is not None
                             and QUARTER_MIN_DAYS <= _duration_days(row) <= QUARTER_MAX_DAYS], today)


def reported_or_derived_quarters(rows, today):
    """Add Q4 only from a filed annual total and a matching filed nine-month total."""
    direct = {r[0]: r for r in quarterly_rows(rows, today)}
    annual = _available_facts([r for r in rows if r.get("form") == "10-K"
                               and r.get("accn") and 358 <= (_duration_days(r) or 0) <= 373], today)
    nine = [r for r in rows if r.get("form") == "10-Q" and r.get("accn")
            and 260 <= (_duration_days(r) or 0) <= 286]
    for end, full, report in annual:
        if end in direct:
            continue
        matching = [row for row in nine if row.get("start") == report["start"] and
                    QUARTER_MIN_DAYS <= (end - date.fromisoformat(row["end"])).days - 1 <= QUARTER_MAX_DAYS]
        first = _available_facts(matching, date.fromisoformat(report["filed"]))
        if len(first) != 1:
            continue
        _, prior, prior_row = first[0]
        direct[end] = (end, full - prior, dict(report, derived_basis=(report["accn"], prior_row["accn"])))
    return sorted(direct.values())


def instant_rows(rows, today):
    return _available_facts([row for row in rows if not row.get('start')], today)


def _prior_year(rows, end):
    target = end - timedelta(days=365)
    near = [item for item in rows if abs((item[0] - target).days) <= 25]
    return near[-1] if near else None


def _latest_at_or_before(rows, end):
    chosen = None
    for item in rows:
        if item[0] <= end:
            chosen = item
    return chosen


def quarter_label(end):
    """Calendar quarter of a reported period end, as ``YYYY-MM``."""
    return end.strftime("%Y-%m")


def financials(document, today=None, price=None):
    """Quarterly statement values from one company's XBRL facts.

    Returns ``{}`` when the document carries no usable revenue and operating income, so a
    caller can keep recording "financial statements unavailable" rather than a half row.
    """
    today = today or date.today()
    if not isinstance(document, dict):
        return {}
    # A taxonomy tag may disappear after a company changes its reporting
    # convention. Pick the newest period supported by both concepts, then use
    # the same revenue concept for any prior-year comparison.
    income_tag, income_raw = _unit_facts(document, OPERATING_INCOME_TAGS)
    income_rows = reported_or_derived_quarters(income_raw, today)
    incomes = {row[0]: row for row in income_rows}
    candidates = []
    for rank, tag in enumerate(REVENUE_TAGS):
        _, raw = _unit_facts(document, (tag,))
        rows = reported_or_derived_quarters(raw, today)
        matched = [row for row in rows if row[0] in incomes and row[1] > 0
                   and row[2].get("derived_basis") == incomes[row[0]][2].get("derived_basis")]
        if matched:
            candidates.append((matched[-1][0], -rank, tag, rows, matched[-1]))
    if not candidates:
        return {}
    period_end, _, revenue_tag, revenue_rows, (_, revenue, revenue_fact) = max(candidates)
    revenue_end = income_end = period_end
    _, income, _ = incomes[period_end]
    result = {
        "quarter": quarter_label(period_end),
        "revenue_amount": revenue,
        "operating_income_amount": income,
        "operating_margin_pct": 100 * income / revenue,
        "financial_source": "SEC XBRL companyfacts",
        "financial_period_end": period_end.isoformat(),
        "financial_as_of_date": today.isoformat(),
        "financial_availability_basis": "filed_date_end_of_day",
        "financial_tags": {"revenue": revenue_tag, "operating_income": income_tag},
    }
    if basis := revenue_fact.get("derived_basis"):
        result["financial_period_basis"] = "filed_annual_less_same_year_nine_months"
        result["financial_period_accessions"] = list(basis)
    prior_revenue = _prior_year(revenue_rows, revenue_end)
    prior_income = _prior_year(income_rows, income_end)
    if prior_revenue and prior_revenue[1] > 0:
        result["revenue_yoy_pct"] = 100 * (revenue / prior_revenue[1] - 1)
    if prior_revenue and prior_revenue[1] > 0 and prior_income:
        prior_margin = 100 * prior_income[1] / prior_revenue[1]
        result["operating_margin_yoy_pp"] = result["operating_margin_pct"] - prior_margin

    ocf_tag, ocf_raw = _unit_facts(document, OCF_TAGS)
    ocf_rows = quarterly_rows(ocf_raw, today)
    ocf = next((item for item in reversed(ocf_rows) if item[0] == period_end), None)
    capex_tag, capex_raw = _unit_facts(document, CAPEX_TAGS)
    capex_rows = quarterly_rows(capex_raw, today)
    capex = next((item for item in reversed(capex_rows) if item[0] == period_end), None)
    if ocf:
        result["operating_cash_flow_margin_pct"] = 100 * ocf[1] / revenue
        if income > 0:
            result["operating_cash_conversion"] = ocf[1] / income
        if capex:
            result["free_cash_flow_margin_pct"] = 100 * (ocf[1] - abs(capex[1])) / revenue
        result["cash_flow_source"] = "SEC XBRL companyfacts"

    equity_tag, equity_raw = _unit_facts(document, EQUITY_TAGS)
    debt_tag, debt_raw = _unit_facts(document, DEBT_TAGS)
    debt_current_tag, debt_current_raw = _unit_facts(document, DEBT_CURRENT_TAGS)
    cash_tag, cash_raw = _unit_facts(document, CASH_TAGS)
    equity = _latest_at_or_before(instant_rows(equity_raw, today), period_end)
    debt = _latest_at_or_before(instant_rows(debt_raw, today), period_end)
    debt_current = _latest_at_or_before(instant_rows(debt_current_raw, today), period_end)
    cash = _latest_at_or_before(instant_rows(cash_raw, today), period_end)
    if equity and equity[1] > 0 and debt:
        total_debt = debt[1] + (debt_current[1] if debt_current else 0)
        result["net_debt_to_equity"] = (total_debt - (cash[1] if cash else 0)) / equity[1]
        result["balance_sheet_source"] = "SEC XBRL companyfacts"

    eps_tag, eps_raw = _unit_facts(document, EPS_TAGS, unit="USD/shares")
    eps_rows = quarterly_rows(eps_raw, today)
    trailing = [item for item in eps_rows if item[0] <= period_end][-4:]
    consecutive = (len(trailing) == 4 and trailing[-1][0] == period_end
                   and all(QUARTER_MIN_DAYS <= (right[0] - left[0]).days <= QUARTER_MAX_DAYS
                           for left, right in zip(trailing, trailing[1:])))
    if consecutive:
        trailing_eps = sum(item[1] for item in trailing)
        if trailing_eps > 0:
            result["trailing_eps"] = trailing_eps
            if isinstance(price, (int, float)) and price > 0:
                result["trailing_pe"] = price / trailing_eps
                result["trailing_pe_source"] = "SEC XBRL trailing four-quarter EPS with observed price"
                result["valuation_source"] = "SEC XBRL trailing four-quarter EPS with observed price"
                result["valuation_observed_at"] = datetime.now(tz=None).astimezone().isoformat()
    return result


def fetch_companyfacts(cik, session=requests, timeout=10):
    response = session.get(FACTS_URL.format(cik=int(cik)), headers={"User-Agent": user_agent()},
                           timeout=timeout)
    response.raise_for_status()
    return response.json()


def cik_for_ticker(ticker, session=requests, timeout=10):
    """CIK from the SEC's own ticker map (one small file, no per-symbol lookup)."""
    response = session.get(COMPANY_TICKERS_URL, headers={"User-Agent": user_agent()}, timeout=timeout)
    response.raise_for_status()
    for row in response.json().values():
        if str(row.get("ticker", "")).upper() == str(ticker).upper():
            return int(row["cik_str"])
    return None
