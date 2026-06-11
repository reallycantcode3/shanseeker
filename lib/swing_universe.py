"""Swing scanner universe — curated for 1-4 week setups.

Larger than SP100 (which is tuned for 0DTE liquidity) because swing trading wants
breadth: sector ETFs to play themes, mid-caps with cleaner trends, popular
momentum names. Every ticker here should have:
  - Liquid weekly/monthly options 14-30 DTE out
  - Daily volume > ~3M shares (or large-cap ETF)
  - Tradeable chart (not penny names or post-IPO chop)

Sector tags let the scanner show diversity in picks and avoid days where every
top-15 is crypto-adjacent during a BTC run.
"""
from __future__ import annotations

# Import SP100 so the swing list builds on top of it without duplicating.
from .universe import SP100, SHARE_CLASS_EQUIVALENTS, EXTRA_EXCHANGE_OVERRIDES


# Broad-market + sector + thematic ETFs — the core swing toolkit.
# Sector ETFs let you play macro themes when a single name's setup is noisy.
ETFS = [
    # Broad market
    "SPY", "QQQ", "IWM", "DIA",
    # Sector SPDRs
    "XLK", "XLF", "XLE", "XLV", "XLP", "XLY", "XLI", "XLU", "XLB", "XLRE", "XLC",
    # Industry / thematic
    "SMH", "SOXX",          # semis
    "XBI", "IBB",           # biotech
    "KRE",                  # regional banks
    "GDX", "SLV",           # metals
    "ARKK",                 # innovation
    "TLT",                  # long bonds
    "UVXY",                 # vol
    "USO",                  # oil
]


# Mid-cap / momentum / popular swing names not in SP100.
# Chosen for clean charts + active options flow on 14-30 DTE expiries.
EXTRA_SWING_NAMES = [
    # Software / SaaS
    "NET", "OKTA", "TWLO", "ZM", "DOCU", "SQ", "BILL", "TEAM", "ZI",
    # E-commerce / consumer internet
    "BABA", "JD", "PDD", "MELI", "PINS", "SNAP", "SPOT", "RBLX", "RDDT", "DASH",
    "CHWY", "ETSY", "DKNG", "GME", "AMC",
    # Health / biotech standouts
    "MRNA", "CRSP", "VRTX", "GILD", "REGN", "ISRG", "DXCM", "ALGN",
    # Industrials / cyclicals
    "X", "CLF", "NUE", "FCX", "BHP", "RIO", "URI",
    # Travel / leisure
    "CCL", "NCLH", "UAL", "DAL", "AAL", "LUV", "MAR", "WYNN",
    # Retail
    "TGT", "TJX", "ULTA", "LULU", "BBY", "RH", "DLTR",
    # Energy beyond SP100
    "FANG", "MPC", "PSX", "VLO", "OXY", "DVN", "OKE",
    # Specialty tech
    "SMCI", "ANET", "FTNT", "WDAY", "ADSK", "TEAM",
    # Fintech
    "AFRM", "UPST", "PYPL",
    # Auto / EV adjacent
    "NIO", "XPEV", "LI",
    # AI / data / power-of-AI plays
    "VST", "TLN", "CEG",        # nuclear / power for data centers
    "OKLO", "SMR",
    # Crypto + miners beyond SP100
    "CIFR", "BITF", "WULF",
    # Misc high-volatility favorites
    "PLTR", "ARM",              # may already be in SP100; deduped below
]


# Build SWING_UNIVERSE: SP100 + ETFs + extras, deduped, with ordering preserved.
def _dedup_preserve_order(seq):
    seen = set()
    out = []
    for t in seq:
        u = t.upper()
        if u not in seen:
            seen.add(u)
            out.append(u)
    return out


SWING_UNIVERSE = _dedup_preserve_order(SP100 + ETFS + EXTRA_SWING_NAMES)


# Majors quick-scan universe — the most liquid, most-traded names for a fast
# (~2 min) weekly-to-2-week swing read without running the full 194-name scan.
# Deep options liquidity at 7-14 DTE; the names you'd actually swing-trade.
SWING_MAJORS = [
    "SPY", "QQQ", "IWM",                         # index ETFs
    "NVDA", "TSLA", "AAPL", "AMZN", "META",      # mega-cap tech
    "GOOGL", "MSFT", "AMD", "AVGO",              # + semis
    "NFLX", "COIN",                              # high-beta single names
]


# Sector tags — let the scanner show diversity and (later) cap per-sector picks.
# Missing tickers default to "other"; this is fine, just less informative.
SECTOR_TAGS = {
    # Mega-cap tech
    **{t: "Tech" for t in ["AAPL", "MSFT", "GOOGL", "META", "ORCL", "CRM", "ADBE",
                            "NOW", "INTU", "WDAY", "ADSK", "ANET", "FTNT",
                            "OKTA", "ZM", "DOCU", "TEAM", "BILL", "ZI", "NET",
                            "PLTR", "DDOG", "ZS", "CRWD", "PANW", "MDB", "SNOW",
                            "AI", "SHOP", "UBER", "ABNB", "TWLO"]},
    # Semis
    **{t: "Semis" for t in ["NVDA", "AVGO", "AMD", "MU", "ARM", "INTC", "TXN",
                             "QCOM", "TSM", "SMCI", "SMH", "SOXX"]},
    # Consumer / internet
    **{t: "Consumer" for t in ["AMZN", "TSLA", "NFLX", "DIS", "ROKU", "SHOP",
                                 "ABNB", "UBER", "BABA", "JD", "PDD", "MELI",
                                 "PINS", "SNAP", "SPOT", "RBLX", "RDDT", "DASH",
                                 "CHWY", "ETSY", "DKNG", "GME", "AMC", "NKE",
                                 "SBUX", "COST", "TGT", "TJX", "ULTA", "LULU",
                                 "BBY", "RH", "DLTR", "HD", "LOW", "WMT", "PG",
                                 "KO", "PEP"]},
    # Financials / fintech
    **{t: "Financials" for t in ["JPM", "BAC", "WFC", "GS", "MS", "C", "BLK",
                                   "SCHW", "V", "MA", "AFRM", "UPST", "PYPL",
                                   "XLF", "KRE"]},
    # Healthcare / biotech
    **{t: "Healthcare" for t in ["UNH", "JNJ", "LLY", "PFE", "MRK", "ABBV",
                                   "TMO", "ABT", "BMY", "MRNA", "CRSP", "VRTX",
                                   "GILD", "REGN", "ISRG", "DXCM", "ALGN",
                                   "XLV", "XBI", "IBB"]},
    # Energy
    **{t: "Energy" for t in ["XOM", "CVX", "COP", "EOG", "SLB", "FANG", "MPC",
                              "PSX", "VLO", "OXY", "DVN", "OKE", "XLE", "USO"]},
    # Industrials / materials
    **{t: "Industrials" for t in ["CAT", "BA", "GE", "HON", "UPS", "RTX", "LMT",
                                    "DE", "X", "CLF", "NUE", "FCX", "BHP", "RIO",
                                    "URI", "F", "GM", "RIVN", "LCID", "XLI",
                                    "XLB"]},
    # Crypto / spec
    **{t: "Crypto/Spec" for t in ["COIN", "MSTR", "MARA", "RIOT", "HOOD", "SOFI",
                                    "CLSK", "CIFR", "BITF", "WULF", "AI",
                                    "RKLB", "ASTS", "IREN"]},
    # Travel / leisure
    **{t: "Travel" for t in ["CCL", "NCLH", "UAL", "DAL", "AAL", "LUV", "MAR",
                              "WYNN"]},
    # Power / nuclear (AI data center theme)
    **{t: "Power" for t in ["VST", "TLN", "CEG", "OKLO", "SMR", "XLU"]},
    # Auto EV beyond SP100
    **{t: "AutoEV" for t in ["NIO", "XPEV", "LI"]},
    # Broad / index
    **{t: "Index" for t in ["SPY", "QQQ", "IWM", "DIA", "ARKK", "TLT", "UVXY",
                              "GDX", "SLV", "XLP", "XLY", "XLRE", "XLC", "XLK"]},
}


def sector_for(ticker: str) -> str:
    return SECTOR_TAGS.get(ticker.upper(), "Other")


# Convenience: count tickers by sector for sanity-checking universe shape.
def sector_distribution() -> dict[str, int]:
    out: dict[str, int] = {}
    for t in SWING_UNIVERSE:
        s = sector_for(t)
        out[s] = out.get(s, 0) + 1
    return out
