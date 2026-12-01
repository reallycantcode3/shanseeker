"""GEX scan universe — the names worth running the dealer-positioning scan on.

Selection criterion is OPTIONS LIQUIDITY, not market cap: GEX is only
meaningful where there's real dealer gamma to position against. A $200B
utility with thin options tells you nothing; a $15B meme stock with a
massive 0DTE complex tells you a lot. So this list is the most
options-active US equities + ETFs, organized by category.

Tiers:
  GEX_CORE      (~45) — the most options-liquid names; a fast daily PM sweep.
  GEX_UNIVERSE  (~240) — comprehensive; the after-hours deep scan.

Both are deduped, order-preserved. Names that don't resolve in Bullflow just
drop out of a scan (scan() skips failures), so a generous list is safe.
"""
from __future__ import annotations


def _dedup(seq):
    seen, out = set(), []
    for x in seq:
        u = x.upper()
        if u not in seen:
            seen.add(u); out.append(u)
    return out


# ── Broad-market & vol ETFs (the deepest options markets in the world) ──
ETF_INDEX = ["SPY", "QQQ", "IWM", "DIA", "VXX", "UVXY", "TQQQ", "SQQQ"]
ETF_SECTOR = ["XLF", "XLE", "XLK", "XLV", "XLI", "XLY", "XLP", "XLU", "XLB",
              "XLRE", "XLC", "SMH", "SOXL", "SOXS", "XBI", "KRE", "GDX",
              "ARKK", "IBIT", "TLT", "HYG", "GLD", "SLV", "USO", "UNG"]

# ── Mega-cap tech (the Mag 7 + the next ring) ──
MEGA_TECH = ["AAPL", "MSFT", "GOOGL", "GOOG", "AMZN", "META", "NVDA", "TSLA",
             "AVGO", "ORCL", "NFLX", "ADBE", "CRM", "AMD"]

# ── Semis (huge gamma, very active weeklies) ──
SEMIS = ["MU", "ARM", "INTC", "QCOM", "MRVL", "TSM", "SMCI", "ASML", "LRCX",
         "AMAT", "KLAC", "ON", "NXPI", "MCHP", "TXN", "ADI", "WOLF", "MPWR"]

# ── Software / internet ──
SOFTWARE = ["NOW", "SNOW", "PLTR", "UBER", "ABNB", "SHOP", "PYPL", "DASH",
            "RBLX", "U", "NET", "DDOG", "CRWD", "ZS", "PANW", "SNPS", "CDNS",
            "INTU", "MDB", "OKTA", "TEAM", "DOCU", "ROKU", "PINS", "SNAP",
            "SPOT", "TTD", "TWLO", "ZM", "WDAY", "FTNT", "ANET", "DELL"]

# ── Retail / momentum / high-IV ──
MOMENTUM = ["COIN", "HOOD", "MSTR", "SOFI", "AFRM", "UPST", "DKNG", "CVNA",
            "CHWY", "GME", "AMC", "RIVN", "LCID", "NIO", "PLUG", "RIOT",
            "MARA", "CLSK", "SMR", "OKLO", "IONQ", "RGTI", "ASTS", "RKLB",
            "ACHR", "JOBY", "LUNR", "BABA", "PDD", "JD", "NU", "GRAB"]

# ── Financials ──
FINANCIALS = ["JPM", "BAC", "WFC", "GS", "MS", "C", "V", "MA", "AXP", "SCHW",
              "BLK", "KKR", "COF", "BX", "PNC", "USB", "CME", "ICE"]

# ── Healthcare / pharma / biotech ──
HEALTH = ["LLY", "UNH", "JNJ", "PFE", "MRK", "ABBV", "TMO", "ABT", "BMY",
          "MRNA", "GILD", "AMGN", "CVS", "HUM", "ISRG", "VRTX", "REGN",
          "NVO", "HIMS", "DXCM"]

# ── Consumer / retail / staples ──
CONSUMER = ["COST", "WMT", "HD", "LOW", "NKE", "SBUX", "MCD", "DIS", "TGT",
            "LULU", "CMG", "KO", "PEP", "PG", "EL", "DECK", "RL", "YUM"]

# ── Industrials / energy / materials / autos ──
INDUSTRIAL = ["CAT", "BA", "GE", "HON", "UPS", "DE", "LMT", "RTX", "XOM",
              "CVX", "COP", "OXY", "SLB", "FCX", "NEM", "CCJ", "F", "GM",
              "NEE", "ENPH", "FSLR", "VST", "GEV"]

# ── Comm / media / telecom ──
COMMS = ["T", "VZ", "TMUS", "CMCSA", "WBD", "PARA", "DASH"]


GEX_UNIVERSE = _dedup(
    ETF_INDEX + ETF_SECTOR + MEGA_TECH + SEMIS + SOFTWARE + MOMENTUM
    + FINANCIALS + HEALTH + CONSUMER + INDUSTRIAL + COMMS
)

# The fast daily core — the names with the most active options markets, the
# ones a PM eyeballs first.
GEX_CORE = _dedup([
    "SPY", "QQQ", "IWM", "SMH", "TQQQ", "SOXL", "IBIT",
    "AAPL", "MSFT", "GOOGL", "AMZN", "META", "NVDA", "TSLA", "AVGO", "AMD",
    "MU", "ARM", "QCOM", "MRVL", "SMCI", "TSM",
    "NFLX", "ORCL", "CRM", "PLTR", "SNOW", "UBER",
    "COIN", "HOOD", "MSTR", "SOFI", "DKNG", "CVNA",
    "JPM", "BAC", "GS", "V", "MA",
    "LLY", "UNH", "COST", "WMT", "DIS", "BABA",
    "CAT", "BA", "XOM", "F",
])

# 2026-12-01 (Shan): every scope = the Skylit watchlist universe.
from .config import BASE_WATCHLIST as _SHAN_UNIVERSE
GEX_CORE = list(_SHAN_UNIVERSE)
GEX_UNIVERSE = list(_SHAN_UNIVERSE)

SCOPES = {
    "core": GEX_CORE,
    "universe": GEX_UNIVERSE,
}
