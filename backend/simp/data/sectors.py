"""SIC code -> one of 11 sectors (approximately GICS), for book attribution.

CRSP carries the SIC code (``siccd``) on stksecurityinfohist. The map is by SIC range and is an
approximation of GICS: it is good enough for sector allocation versus the S&P 500, not for
reporting a sector the way S&P does. Names without a code are ``UNKN``.
"""

from __future__ import annotations

SECTORS = ["TECH", "HLTH", "FINL", "COND", "COMM", "INDU", "CONS", "ENRG", "UTIL", "REAL", "MATR"]
UNKNOWN = "UNKN"
SECTOR_NAMES = {
    "TECH": "Information technology",
    "HLTH": "Health care",
    "FINL": "Financials",
    "COND": "Consumer discretionary",
    "COMM": "Communication services",
    "INDU": "Industrials",
    "CONS": "Consumer staples",
    "ENRG": "Energy",
    "UTIL": "Utilities",
    "REAL": "Real estate",
    "MATR": "Materials",
    "UNKN": "Unclassified",
    "CASH": "Cash",
}

# (lo, hi inclusive, sector), checked in order; narrower ranges first
_RANGES: list[tuple[int, int, str]] = [
    (1311, 1389, "ENRG"),
    (2830, 2836, "HLTH"),
    (2840, 2844, "CONS"),
    (2900, 2999, "ENRG"),
    (3570, 3579, "TECH"),
    (3630, 3639, "COND"),
    (3660, 3699, "TECH"),
    (3711, 3716, "COND"),
    (3841, 3851, "HLTH"),
    (5140, 5149, "CONS"),
    (5400, 5499, "CONS"),
    (5912, 5912, "CONS"),
    (6798, 6798, "REAL"),
    (7310, 7319, "COMM"),
    (7370, 7379, "TECH"),
    (100, 999, "CONS"),
    (1000, 1499, "MATR"),
    (1500, 1799, "INDU"),
    (2000, 2199, "CONS"),
    (2200, 2399, "COND"),
    (2400, 2499, "MATR"),
    (2500, 2599, "COND"),
    (2600, 2699, "MATR"),
    (2700, 2799, "COMM"),
    (2800, 3099, "MATR"),
    (3100, 3199, "COND"),
    (3200, 3399, "MATR"),
    (3400, 3699, "INDU"),
    (3700, 3799, "INDU"),
    (3800, 3899, "TECH"),
    (3900, 3999, "COND"),
    (4000, 4799, "INDU"),
    (4800, 4899, "COMM"),
    (4900, 4999, "UTIL"),
    (5000, 5199, "INDU"),
    (5200, 5999, "COND"),
    (6000, 6499, "FINL"),
    (6500, 6599, "REAL"),
    (6700, 6799, "FINL"),
    (7000, 7299, "COND"),
    (7300, 7399, "INDU"),
    (7800, 7899, "COMM"),
    (7900, 7999, "COND"),
    (8000, 8099, "HLTH"),
    (8200, 8299, "COND"),
    (7400, 9998, "INDU"),
]


def sic_to_sector(sic: int | None) -> str:
    if sic is None or sic <= 0:
        return UNKNOWN
    for lo, hi, sec in _RANGES:
        if lo <= sic <= hi:
            return sec
    return UNKNOWN
