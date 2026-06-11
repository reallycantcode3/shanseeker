"""Premarket scan universe — S&P 100 + key liquid names.

This list is what `premarket_scanner.py` scans every morning. The output
of the scan picks the top 15 for that day's runtime watchlist.

Tickers chosen for: liquid options chains, active 0DTE markets, healthy
premarket volume, broad sector coverage.
"""
from __future__ import annotations


# Equivalent share classes — same underlying company, different voting rights.
# When the scanner picks one, the other is automatically skipped to avoid double-counting.
# Map: alternate → canonical (we keep the canonical, drop the alternate).
SHARE_CLASS_EQUIVALENTS = {
    "GOOG": "GOOGL",     # Alphabet class C → keep class A (deeper options chain)
    # Future additions: BRK.B → BRK.A, etc.
}


# S&P 100 — high-liquidity large caps. ~100 names.
# GOOG removed (Alphabet duplicate of GOOGL — they're the same underlying).
SP100 = [
    # Mega-cap tech
    "AAPL", "MSFT", "GOOGL", "AMZN", "META", "NVDA", "TSLA",
    # Semis
    "AVGO", "AMD", "MU", "ARM", "INTC", "TXN", "QCOM",
    # Software / cloud
    "ORCL", "CRM", "ADBE", "NOW", "PLTR", "SNOW", "INTU",
    # Internet / consumer
    "NFLX", "DIS", "ROKU", "SHOP", "ABNB", "UBER", "COST", "NKE", "SBUX",
    # Financials
    "JPM", "BAC", "WFC", "GS", "MS", "C", "BLK", "SCHW", "V", "MA",
    # Healthcare
    "UNH", "JNJ", "LLY", "PFE", "MRK", "ABBV", "TMO", "ABT", "BMY",
    # Energy
    "XOM", "CVX", "COP", "EOG", "SLB",
    # Industrials
    "CAT", "BA", "GE", "HON", "UPS", "RTX", "LMT", "DE",
    # Consumer staples
    "WMT", "PG", "KO", "PEP", "HD", "LOW",
    # Crypto-adjacent / spec
    "COIN", "MSTR", "MARA", "RIOT", "HOOD", "SOFI",
    # Speciality / mid-cap movers
    "RKLB", "ASTS", "IREN", "CLSK", "AI", "DDOG", "ZS", "CRWD", "PANW", "MDB",
    # Auto / EV
    "F", "GM", "RIVN", "LCID",
    # Indices/ETFs (scanned for context)
    "SPY", "QQQ", "IWM", "DIA",
]

# Dedupe just in case
SP100 = list(dict.fromkeys(SP100))


# Default option exchange mappings for SP100 names not already in
# INSIGHTSENTRY_SYMBOLS. Most map to NASDAQ:X — defaults handled by is_symbol().
EXTRA_EXCHANGE_OVERRIDES = {
    # NYSE-listed names that aren't NASDAQ-default
    "JPM": "NYSE:JPM",   "BAC": "NYSE:BAC",   "WFC": "NYSE:WFC",
    "GS":  "NYSE:GS",    "MS":  "NYSE:MS",    "C":   "NYSE:C",
    "BLK": "NYSE:BLK",   "V":   "NYSE:V",     "MA":  "NYSE:MA",
    "UNH": "NYSE:UNH",   "JNJ": "NYSE:JNJ",   "LLY": "NYSE:LLY",
    "PFE": "NYSE:PFE",   "MRK": "NYSE:MRK",   "ABBV":"NYSE:ABBV",
    "TMO": "NYSE:TMO",   "ABT": "NYSE:ABT",   "BMY": "NYSE:BMY",
    "XOM": "NYSE:XOM",   "CVX": "NYSE:CVX",   "COP": "NYSE:COP",
    "EOG": "NYSE:EOG",   "SLB": "NYSE:SLB",   "CAT": "NYSE:CAT",
    "BA":  "NYSE:BA",    "GE":  "NYSE:GE",    "HON": "NYSE:HON",
    "UPS": "NYSE:UPS",   "RTX": "NYSE:RTX",   "LMT": "NYSE:LMT",
    "DE":  "NYSE:DE",    "WMT": "NYSE:WMT",   "PG":  "NYSE:PG",
    "KO":  "NYSE:KO",    "PEP": "NASDAQ:PEP", "HD":  "NYSE:HD",
    "LOW": "NYSE:LOW",   "DIS": "NYSE:DIS",   "NKE": "NYSE:NKE",
    "SHOP":"NYSE:SHOP",  "UBER":"NYSE:UBER",  "ABNB":"NASDAQ:ABNB",
    "MSTR":"NASDAQ:MSTR","COIN":"NASDAQ:COIN","SCHW":"NYSE:SCHW",
    "ORCL":"NYSE:ORCL",  "F":   "NYSE:F",     "GM":  "NYSE:GM",
    "RIVN":"NASDAQ:RIVN","LCID":"NASDAQ:LCID","SOFI":"NASDAQ:SOFI",
    "AI":  "NYSE:AI",    "RIOT":"NASDAQ:RIOT","MARA":"NASDAQ:MARA",
    "CLSK":"NASDAQ:CLSK","ARM": "NASDAQ:ARM", "TXN": "NASDAQ:TXN",
    "QCOM":"NASDAQ:QCOM","CRM": "NYSE:CRM",   "ADBE":"NASDAQ:ADBE",
    "NOW": "NYSE:NOW",   "INTU":"NASDAQ:INTU","SNOW":"NYSE:SNOW",
    "ROKU":"NASDAQ:ROKU","COST":"NASDAQ:COST","SBUX":"NASDAQ:SBUX",
    "DDOG":"NASDAQ:DDOG","ZS":  "NASDAQ:ZS",  "CRWD":"NASDAQ:CRWD",
    "PANW":"NASDAQ:PANW","MDB": "NASDAQ:MDB", "MU":  "NASDAQ:MU",
    "DIA": "AMEX:DIA",
}
