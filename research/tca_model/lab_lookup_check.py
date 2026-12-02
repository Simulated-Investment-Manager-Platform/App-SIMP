# Paste into a new cell at the bottom of 01_tca_target_from_l3_fast_v2.ipynb in the BMLL Data Lab and run it.
# It only reads: it prints how the Lab knows the six names the run could not find (COIN CEG WBD CRH GEN SNDK).
import bmll2, pandas as pd
pd.set_option("display.width", 250); pd.set_option("display.max_columns", 30); pd.set_option("display.max_colwidth", 40)
NAMES = {"COIN": "US19260Q1076", "CEG": "US21037T1097", "WBD": "US9344231041", "SNDK": "US80004C2008",
         "GEN": "US6687711084", "CRH": "IE0001827041"}
DAY = "2026-06-12"
refs = {m: bmll2.ticker_references(m) for m in ("XNAS", "XNYS")}
print("ticker_references columns:", list(refs["XNAS"].columns))
print(refs["XNAS"][refs["XNAS"].astype(str).eq("AAPL").any(axis=1)].head(3).to_string())   # a name that works
print("bmll2 lookups:", [a for a in dir(bmll2) if any(k in a.lower() for k in ("ref", "secur", "isin", "search", "avail", "listing"))])
Sec = getattr(bmll2, "NormalisedSecurity", None) or bmll2.Security
print("Security constructors:", [a for a in dir(Sec) if a.startswith("from")])
for t, isin in NAMES.items():
    print(f"\n===== {t} {isin}")
    for m, r in refs.items():
        s = r.astype(str)
        hit = r[s.eq(t).any(axis=1) | s.eq(isin).any(axis=1) | s.apply(lambda c: c.str.startswith(t + " ")).any(axis=1)]
        print(f"-- {m}: {len(hit)} rows")
        if len(hit):
            print(hit.head(6).to_string())
            for b in hit["bigi"].dropna().astype(str).unique()[:6] if "bigi" in hit else []:
                try:
                    print("   available", b, bmll2.available_market_data([b], DAY, DAY).to_string()[:300])
                except Exception as e:
                    print("   available", b, type(e).__name__, str(e)[:150])
