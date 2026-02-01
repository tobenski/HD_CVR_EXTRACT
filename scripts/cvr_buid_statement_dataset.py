#!/usr/bin/env python3
# -*- coding: utf-8 -*-

import argparse
import logging
import sys
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import pandas as pd


# -----------------------------
# Logging
# -----------------------------
def safe_mkdir(p: Path) -> None:
    p.mkdir(parents=True, exist_ok=True)


def setup_logger(outdir: Path) -> logging.Logger:
    safe_mkdir(outdir)
    logger = logging.getLogger("cvr_build_statement_dataset")
    logger.setLevel(logging.INFO)
    logger.handlers.clear()

    fmt = logging.Formatter("%(asctime)s | %(levelname)s | %(message)s")

    ch = logging.StreamHandler(sys.stdout)
    ch.setLevel(logging.INFO)
    ch.setFormatter(fmt)
    logger.addHandler(ch)

    fh = logging.FileHandler(outdir / "run.log", encoding="utf-8")
    fh.setLevel(logging.INFO)
    fh.setFormatter(fmt)
    logger.addHandler(fh)

    return logger


# -----------------------------
# CSV reading
# -----------------------------
ENCODINGS_TO_TRY = ["utf-8-sig", "utf-8", "cp1252", "latin1"]

REQUIRED_COLS_BASE = {"cvr", "navn", "year_index", "fact_localname", "value"}
REQUIRED_COLS_CONTEXT = {"context_end_date", "context_instant"}
OPTIONAL_REPORT_DATE = "report_date"


def sniff_sep_from_file(path: Path, encoding: str) -> str:
    line = path.open("r", encoding=encoding, errors="replace").readline()
    candidates = [";", ",", "\t", "|"]
    counts = {c: line.count(c) for c in candidates}
    best = max(counts.items(), key=lambda kv: kv[1])
    return best[0] if best[1] > 0 else ","


def read_csv_robust_auto_sep(path: Path, logger: logging.Logger) -> Tuple[pd.DataFrame, str, str]:
    last_err = None
    for enc in ENCODINGS_TO_TRY:
        try:
            sep = sniff_sep_from_file(path, enc)
            df = pd.read_csv(path, sep=sep, dtype=str, encoding=enc)
            logger.info(f"INPUT read    | file={path} | sep='{sep}' | encoding={enc} | rows={len(df)}")
            return df, sep, enc
        except Exception as e:
            last_err = e
    raise RuntimeError(f"Could not read {path}. Last error: {last_err}")


def ensure_columns(df: pd.DataFrame, path: Path) -> None:
    cols = {c.strip() for c in df.columns}
    missing = sorted(list((REQUIRED_COLS_BASE | REQUIRED_COLS_CONTEXT) - cols))
    if missing:
        raise RuntimeError(f"{path} mangler kolonner: {missing}. Har: {sorted(list(cols))}")


# -----------------------------
# Mapping (UPDATED to your localnames)
# -----------------------------
MAPPING: Dict[str, List[str]] = {
    # P&L
    "bruttofortjeneste": [
        "GrossProfit",
        "GrossProfitLoss",
        "GrossResult",
        "Bruttoresultat",
        "Bruttofortjeneste",
    ],
    "personaleomkostninger": [
        "StaffCosts",
        "EmployeeBenefitsExpense",
        "WagesAndSalaries",
        "Personaleomkostninger",
    ],
    "afskrivninger": [
        "Depreciation",
        "Amortisation",
        "DepreciationAmortisation",
        "DepreciationAmortisationAndImpairmentLosses",
        "DepreciationAmortisationExpenseAndImpairmentLossesOfPropertyPlantAndEquipmentAndIntangibleAssetsRecognisedInProfitOrLoss",  # <- YOURS
        "Afskrivninger",
    ],
    "driftsresultat": [
        "OperatingProfitLoss",
        "ProfitLossFromOperatingActivities",
        "ProfitLossFromOrdinaryOperatingActivities",  # <- YOURS
        "EBIT",
        "ResultatAfPrimaerDrift",
        "ResultatAfPrimærDrift",
        "Driftsresultat",
    ],
    "finansielle_indtægter": [
        "FinanceIncome",
        "FinancialIncome",
        "OtherFinanceIncome",  # <- YOURS
        "FinansielleIndtaegter",
        "FinansielleIndtægter",
    ],
    "finansielle_omkostninger": [
        "FinanceCosts",
        "FinancialExpenses",
        "InterestExpense",
        "RestOfOtherFinanceExpenses",  # <- YOURS
        "FinansielleOmkostninger",
        "Renteomkostninger",
    ],
    "resultat_før_skat": [
        "ProfitLossBeforeTax",
        "ProfitLossBeforeIncomeTax",
        "ProfitLossFromOrdinaryActivitiesBeforeTax",  # <- YOURS
        "ResultatFoerSkat",
        "ResultatFørSkat",
    ],
    "årets_skat": [
        "TaxExpense",
        "IncomeTaxExpense",
        "SkatAfAaretsResultat",
        "SkatAfÅretsResultat",
        "TaxOnProfitLossForTheYear",
    ],
    "årets_resultat": [
        "ProfitLoss",
        "ProfitLossForTheYear",
        "AaretsResultat",
        "ÅretsResultat",
        "ResultatEfterSkat",
    ],

    # Balance
    "anlægsaktiver": [
        "NoncurrentAssets",
        "FixedAssets",
        "Anlaegsaktiver",
        "Anlægsaktiver",
    ],
    "varebeholdninger": ["Inventories", "Inventory", "Varebeholdninger"],
    "tilgodehavender": [
        "Receivables",
        "TradeAndOtherReceivables",
        "ShorttermTradeReceivables",  # <- YOURS
        "ShorttermReceivables",       # <- YOURS
        "Tilgodehavender",
    ],
    "likvide_beholdninger": [
        "CashAndCashEquivalents",
        "Cash",
        "LikvideBeholdninger",
        "LikvideMidler",
    ],
    "omsætningsaktiver": [
        "CurrentAssets",
        "Omsaetningsaktiver",
        "Omsætningsaktiver",
    ],
    "aktiver_i_alt": ["Assets", "TotalAssets", "Aktiver", "Balancesum"],

    # Equity
    "anparts_aktiekapital": [
        "ShareCapital",
        "SubscribedCapital",
        "RegisteredCapital",
        "ContributedCapital",  # <- YOURS
        "Selskabskapital",
        "Anpartskapital",
        "Aktiekapital",
    ],
    "overført_resultat": [
        "RetainedEarnings",
        "RetainedEarningsAccumulated",
        "OverfoertResultat",
        "OverførtResultat",
    ],
    "egenkapital": ["Equity", "TotalEquity", "Egenkapital"],

    # Liabilities
    "langfristede_gældsforpligtelser": [
        "NoncurrentLiabilities",
        "LongtermLiabilities",
        "LongtermLiabilitiesOtherThanProvisions",
        "DepositsLongtermLiabilitiesOtherThanProvisions",  # <- din
        "LangfristedeGaeldsforpligtelser",
        "LangfristedeGældsforpligtelser",
    ],
    "kortfristede_gældsforpligtelser": [
        "CurrentLiabilities",
        "ShorttermLiabilities",
        "ShorttermLiabilitiesOtherThanProvisions",  # <- YOURS (best total)
        "ShorttermDebtToBanks",                     # <- YOURS (component, fallback)
        "KortfristedeGaeldsforpligtelser",
        "KortfristedeGældsforpligtelser",
        "KortfristedeForpligtelser",
    ],
    "gæld_i_alt": [
        "Liabilities",
        "TotalLiabilities",
        "LiabilitiesOtherThanProvisions",  # <- YOURS (best total if present)
        "Forpligtelser",
    ],

    "passiver_i_alt": [
        "EquityAndLiabilities",
        "LiabilitiesAndEquity",  # <- YOURS
        "PassiverIAlt",
        "Passiver",
    ],

    # Headcount
    "gns_antal_ansatte": [
        "AverageNumberOfEmployees",  # <- din
        "AverageNumberOfEmployeesDuringAccountingPeriod",
        "AverageNumberOfEmployeesDuringReportingPeriod",
        "GennemsnitligtAntalAnsatte",
        "AntalAnsatte",
        # Observed in some filings (fallback only; validated with sanity checks in code)
        "DisclosureOfEmployeeBenefitsExpense",
    ],
}


# -----------------------------
# Helpers
# -----------------------------
def to_dt(s: pd.Series) -> pd.Series:
    return pd.to_datetime(s, errors="coerce", format="%Y-%m-%d")


def get_target_date(group: pd.DataFrame) -> Tuple[Optional[str], Optional[str]]:
    if OPTIONAL_REPORT_DATE in group.columns:
        rd = group[OPTIONAL_REPORT_DATE].dropna().astype(str).str.strip()
        rd = rd[rd != ""]
        if len(rd) > 0:
            return rd.iloc[0], "report_date"

    end_dt = to_dt(group["context_end_date"].astype(str))
    if end_dt.notna().any():
        mx = end_dt.max()
        return mx.strftime("%Y-%m-%d"), "end"

    inst_dt = to_dt(group["context_instant"].astype(str))
    if inst_dt.notna().any():
        mx = inst_dt.max()
        return mx.strftime("%Y-%m-%d"), "instant"

    return None, None


def best_value_for_metric(
    group: pd.DataFrame,
    target_date: Optional[str],
    candidates: List[str],
    metric_name: Optional[str] = None,
) -> Optional[float]:
    if group.empty:
        return None

    ln = group["fact_localname"].astype(str).str.strip().str.lower()
    cand_set = {c.lower() for c in candidates}
    g = group[ln.isin(cand_set)]
    if g.empty:
        return None

    v = (
        g["value"]
        .astype(str)
        .str.replace(" ", "", regex=False)
        .str.replace(",", ".", regex=False)
    )
    g = g.assign(_v=pd.to_numeric(v, errors="coerce")).dropna(subset=["_v"])
    if g.empty:
        return None

    if target_date:
        end_match = g["context_end_date"].astype(str).str.strip() == target_date
        inst_match = g["context_instant"].astype(str).str.strip() == target_date
        g_match = g[end_match | inst_match]
        if not g_match.empty:
            g = g_match
        else:
            end_dt = to_dt(g["context_end_date"].astype(str))
            inst_dt = to_dt(g["context_instant"].astype(str))
            best_dt = end_dt.combine_first(inst_dt)
            if best_dt.notna().any():
                mx = best_dt.max()
                g = g[best_dt == mx]

    g_nonzero = g[g["_v"] != 0]
    if not g_nonzero.empty:
        g = g_nonzero

    g = g.assign(_abs=g["_v"].abs())
    # Metric-specific selection rules
    if metric_name == "gns_antal_ansatte":
        # Headcount is typically a small, non-negative integer.
        # Guard against accidentally picking expense fields (e.g. DisclosureOfEmployeeBenefitsExpense)
        # by applying sanity filters.
        g2 = g.copy()
        g2 = g2[g2["_v"].notna()]
        # non-negative, reasonable upper bound
        g2 = g2[(g2["_v"] >= 0) & (g2["_v"] <= 20000)]
        if g2.empty:
            return None
        # Prefer integer-like values
        frac = (g2["_v"] - g2["_v"].round()).abs()
        g_int = g2[frac < 1e-6]
        if not g_int.empty:
            g2 = g_int
        # Prefer the largest (more likely total headcount)
        row = g2.sort_values("_v", ascending=False).iloc[0]
        return float(row["_v"])

    # Default: pick the most “material” value
    g = g.assign(_abs=g["_v"].abs())
    row = g.sort_values("_abs", ascending=False).iloc[0]
    return float(row["_v"])


def intify_float_columns(df: pd.DataFrame, ignore: set) -> pd.DataFrame:
    """Backward compatible helper (kept to avoid breaking imports).

    NOTE: The pipeline now does a strict integer normalization in finalize_columns
    (round to nearest integer + pandas Int64) for *all* numeric fields.
    """
    return df


def build_dataset(df_long: pd.DataFrame, konkurs_flag: int, source_name: str, logger: logging.Logger):
    df = df_long.copy()
    df.columns = [c.strip() for c in df.columns]

    df["cvr"] = df["cvr"].astype(str).str.strip()
    df["navn"] = df["navn"].astype(str).str.strip()
    df["year_index"] = df["year_index"].astype(str).str.strip()

    out_rows: List[Dict] = []
    err_rows: List[Dict] = []
    dbg_rows: List[Dict] = []

    grp = df.groupby(["cvr", "year_index"], dropna=False, sort=False)

    for (cvr, year_index), g in grp:
        navn = (g["navn"].dropna().iloc[0] if g["navn"].notna().any() else "")
        target_date, _ = get_target_date(g)

        row = {
            "cvr": cvr,
            "navn": navn,
            "konkurs": int(konkurs_flag),
            "year_index": year_index,
            "context_end_date": target_date,
        }

        missing_metrics = []
        for out_field, candidates in MAPPING.items():
            val = best_value_for_metric(g, target_date, candidates, metric_name=out_field)
            if val is None:
                row[out_field] = 0
                missing_metrics.append(out_field)
            else:
                row[out_field] = val

        out_rows.append(row)

        if missing_metrics:
            localnames = (
                g["fact_localname"]
                .dropna()
                .astype(str)
                .str.strip()
                .value_counts()
                .head(120)
                .index
                .tolist()
            )
            dbg_rows.append({
                "cvr": cvr,
                "navn": navn,
                "year_index": year_index,
                "target_date": target_date,
                "missing_metrics": ",".join(missing_metrics),
                "top_localnames": "|".join(localnames),
                "source_file": source_name,
            })

        if target_date is None:
            err_rows.append({
                "cvr": cvr,
                "navn": navn,
                "year_index": year_index,
                "error": "Could not determine target date (report_date/end_date/instant missing or unparsable).",
                "source_file": source_name,
            })

    return pd.DataFrame(out_rows), pd.DataFrame(err_rows), pd.DataFrame(dbg_rows)


def finalize_columns(df: pd.DataFrame) -> pd.DataFrame:
    cols_order = [
        "cvr", "navn", "konkurs", "year_index", "context_end_date",
        "bruttofortjeneste", "personaleomkostninger", "afskrivninger", "driftsresultat",
        "finansielle_indtægter", "finansielle_omkostninger", "resultat_før_skat",
        "årets_skat", "årets_resultat",
        "anlægsaktiver", "varebeholdninger", "tilgodehavender", "likvide_beholdninger",
        "omsætningsaktiver", "aktiver_i_alt",
        "anparts_aktiekapital", "overført_resultat", "egenkapital",
        "langfristede_gældsforpligtelser", "kortfristede_gældsforpligtelser", "gæld_i_alt",
        "passiver_i_alt", "gns_antal_ansatte",
    ]

    for c in cols_order:
        if c not in df.columns:
            df[c] = 0

    # Integer normalization:
    # - all numeric fields rounded to nearest integer and stored as pandas Int64
    # - no trailing ".0" in CSV, and you avoid decimals everywhere
    ignore = {"cvr", "navn", "context_end_date"}

    # Ensure types
    df["konkurs"] = pd.to_numeric(df["konkurs"], errors="coerce").fillna(0).round(0).astype("Int64")
    df["year_index"] = pd.to_numeric(df["year_index"], errors="coerce").fillna(0).round(0).astype("Int64")

    for c in cols_order:
        if c in ignore or c in {"konkurs", "year_index"}:
            continue
        df[c] = pd.to_numeric(df[c], errors="coerce").fillna(0).round(0).astype("Int64")

    df = df[cols_order]
    return df


def parse_args():
    ap = argparse.ArgumentParser(description="Build statement dataset from facts_long CSV (konkurs + ikke-konkurs).")
    ap.add_argument("--long_konkurs", required=True, help="Path to facts_long CSV for konkurs companies.")
    ap.add_argument("--long_ikke_konkurs", required=True, help="Path to facts_long CSV for non-konkurs companies.")
    ap.add_argument("--outdir", required=True, help="Output directory.")
    ap.add_argument("--outname", default="financial_statement_dataset.csv", help="Output filename (CSV).")
    ap.add_argument("--out_sep", default=";", help="Output CSV separator (default ';').")
    ap.add_argument("--write_debug_missing", action="store_true", help="Write debug file with missing metrics + localnames.")
    return ap.parse_args()


def main() -> int:
    args = parse_args()
    outdir = Path(args.outdir)
    safe_mkdir(outdir)
    logger = setup_logger(outdir)

    logger.info("RUN start")

    p_k = Path(args.long_konkurs)
    p_nk = Path(args.long_ikke_konkurs)

    df_k, _, _ = read_csv_robust_auto_sep(p_k, logger=logger)
    df_nk, _, _ = read_csv_robust_auto_sep(p_nk, logger=logger)

    ensure_columns(df_k, p_k)
    ensure_columns(df_nk, p_nk)

    ds_k, err_k, dbg_k = build_dataset(df_k, konkurs_flag=1, source_name=str(p_k), logger=logger)
    ds_nk, err_nk, dbg_nk = build_dataset(df_nk, konkurs_flag=0, source_name=str(p_nk), logger=logger)

    dataset = pd.concat([ds_k, ds_nk], ignore_index=True)
    errors = pd.concat([err_k, err_nk], ignore_index=True)
    dbg = pd.concat([dbg_k, dbg_nk], ignore_index=True)

    dataset = finalize_columns(dataset)

    out_csv = outdir / args.outname
    err_csv = outdir / "dataset_errors.csv"
    dataset.to_csv(out_csv, index=False, sep=args.out_sep, encoding="utf-8")
    errors.to_csv(err_csv, index=False, sep=args.out_sep, encoding="utf-8")

    if args.write_debug_missing:
        dbg_csv = outdir / "dataset_debug_missing.csv"
        dbg.to_csv(dbg_csv, index=False, sep=args.out_sep, encoding="utf-8")
        logger.info(f"DEBUG written | {dbg_csv} | rows={len(dbg)}")

    logger.info(f"RUN done | Output: {out_csv} | Errors: {err_csv} | rows={len(dataset)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

