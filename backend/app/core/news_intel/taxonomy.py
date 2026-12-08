from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Optional


CATEGORY_DEFAULT_SCOPE = {
    "FED": "ALL",
    "MACRO_DATA": "ALL",
    "GEO_ENERGY": "ALL",
    "GOLD_FLOW": "ALL",
    "CRYPTO_NATIVE": "SYMBOL_SET",
    "TECH_SWAN": "ALL",
}


@dataclass
class KeywordHit:
    severity: str
    category: str
    confidence: str
    scope: str
    symbols: list[str]
    reason: str


_NEGATE = re.compile(r"(否认|未发生|并未|不是|not\s+hacked|denies|denied)", re.I)
_SEC_APPROVE = re.compile(r"(批准|approve[sd]?|green\s*light)", re.I)
_SEC_BAD = re.compile(r"(驳回|起诉|罚款|charge[sd]?|sue[sd]?|reject)", re.I)
_HACK = re.compile(r"(被盗|hack|exploit|breach|被黑)", re.I)
_DEPEG = re.compile(r"(脱锚|depeg)", re.I)
_QUANTUM = re.compile(r"(量子|quantum)", re.I)
# Only Fed rate decisions and US nonfarm payrolls are treated as macro triggers.
_FED = re.compile(
    r"(加息|降息|利率决议|FOMC|点阵图|rate\s+hike|rate\s+cut|interest\s+rate\s+decision)",
    re.I,
)
_NFP = re.compile(r"(非农|NFP|non[-\s]?farm|nonfarm\s+payrolls?)", re.I)
_SYMBOL = re.compile(r"\b(BTC|ETH|SOL|USDT|USDC)\b", re.I)


def classify_headline(title: str, body: str = "") -> KeywordHit:
    text = f"{title}\n{body}"
    symbols = [f"{m.group(1).upper()}_USDT" if m.group(1).upper() not in {"USDT", "USDC"} else m.group(1).upper()
               for m in _SYMBOL.finditer(text)]
    # normalize stablecoins out of trade symbols
    symbols = [s for s in symbols if s.endswith("_USDT")]
    symbols = list(dict.fromkeys(symbols))

    if _HACK.search(text):
        if _NEGATE.search(text):
            return KeywordHit("C", "CRYPTO_NATIVE", "high", "ALL", symbols, "negated_hack")
        scope = "SYMBOL" if len(symbols) == 1 else ("SYMBOL_SET" if symbols else "ALL")
        return KeywordHit("A", "CRYPTO_NATIVE", "high", scope, symbols, "hack")

    if _DEPEG.search(text):
        return KeywordHit("A", "CRYPTO_NATIVE", "high", "ALL", symbols, "depeg")

    if re.search(r"\bSEC\b", text, re.I):
        if _SEC_APPROVE.search(text) and not _SEC_BAD.search(text):
            return KeywordHit("C", "CRYPTO_NATIVE", "medium", "ALL", symbols, "sec_approve")
        if _SEC_BAD.search(text):
            return KeywordHit("A", "CRYPTO_NATIVE", "high", "ALL", symbols, "sec_adverse")

    if _QUANTUM.search(text):
        return KeywordHit("A", "TECH_SWAN", "medium", "ALL", symbols, "quantum")

    # Fed rate decisions / US NFP flash: medium confidence — calendar remains the primary schedule source.
    if _FED.search(text):
        return KeywordHit("A", "FED", "medium", "ALL", symbols, "fed_rate")
    if _NFP.search(text):
        return KeywordHit("A", "MACRO_DATA", "medium", "ALL", symbols, "nfp")

    return KeywordHit("C", "CRYPTO_NATIVE", "low", "ALL", symbols, "none")


def resolve_scope(
    scope: str,
    symbols: Optional[list[str]],
    whitelist: list[str],
) -> list[str]:
    wl = list(whitelist or [])
    if scope == "ALL":
        return wl
    if scope == "SYMBOL":
        if symbols:
            return [s for s in symbols if s in wl] or ([symbols[0]] if symbols[0] in wl else [])
        return []
    if scope == "SYMBOL_SET":
        return [s for s in (symbols or []) if s in wl]
    return wl
