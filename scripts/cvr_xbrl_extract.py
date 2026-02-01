#!/usr/bin/env python3
# -*- coding: utf-8 -*-

import argparse
import hashlib
import logging
import re
import sys
import time
import zipfile
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import pandas as pd
import httpx
from lxml import etree


# -----------------------------
# Utilities
# -----------------------------

NUM_RE = re.compile(r"^-?\d+(?:[.,]\d+)?$")


def safe_mkdir(p: Path) -> None:
    p.mkdir(parents=True, exist_ok=True)


def is_blank(x: Optional[str]) -> bool:
    return x is None or str(x).strip() == "" or str(x).strip().lower() == "nan"


def normalize_num(s: str) -> Optional[float]:
    if s is None:
        return None
    t = str(s).strip()
    if t == "":
        return None
    t = t.replace(" ", "")
    if NUM_RE.match(t.replace(",", ".")):
        return float(t.replace(",", "."))
    return None


def sha1_text(s: str) -> str:
    return hashlib.sha1(s.encode("utf-8", errors="ignore")).hexdigest()


def parse_content_disposition_filename(cd: Optional[str]) -> Optional[str]:
    if not cd:
        return None
    m = re.search(r'filename\*?=(?:UTF-8\'\')?"?([^";]+)"?', cd, re.IGNORECASE)
    if m:
        return m.group(1).strip()
    return None


def guess_ext_from_content_type(ct: str) -> str:
    ct = (ct or "").lower()
    if "zip" in ct:
        return ".zip"
    if "xml" in ct or "xbrl" in ct:
        return ".xml"
    if "pdf" in ct:
        return ".pdf"
    return ""


# -----------------------------
# Logging
# -----------------------------

def setup_logger(outdir: Path) -> logging.Logger:
    safe_mkdir(outdir)
    logger = logging.getLogger("early_warning")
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
# XBRL parsing
# -----------------------------

@dataclass
class XbrlFact:
    localname: str
    qname: str
    context_ref: Optional[str]
    unit_ref: Optional[str]
    decimals: Optional[str]
    value: Optional[float]


@dataclass
class XbrlContext:
    context_id: str
    end_date: Optional[str]
    instant: Optional[str]
    is_duration: bool


def _localname(tag: str) -> str:
    if tag.startswith("{"):
        return tag.split("}", 1)[1]
    return tag


def parse_xbrl_instance(xbrl_path: Path) -> Tuple[List[XbrlFact], Dict[str, XbrlContext], Dict[str, str]]:
    parser = etree.XMLParser(recover=True, huge_tree=True)
    tree = etree.parse(str(xbrl_path), parser)
    root = tree.getroot()

    contexts: Dict[str, XbrlContext] = {}
    for ctx in root.findall(".//{*}context"):
        cid = ctx.get("id")
        if not cid:
            continue
        period = ctx.find(".//{*}period")
        end_date = None
        instant = None
        is_duration = False
        if period is not None:
            ed = period.find(".//{*}endDate")
            inst = period.find(".//{*}instant")
            if ed is not None and ed.text:
                end_date = ed.text.strip()
                is_duration = True
            if inst is not None and inst.text:
                instant = inst.text.strip()
        contexts[cid] = XbrlContext(context_id=cid, end_date=end_date, instant=instant, is_duration=is_duration)

    units: Dict[str, str] = {}
    for u in root.findall(".//{*}unit"):
        uid = u.get("id")
        if not uid:
            continue
        meas = u.find(".//{*}measure")
        if meas is not None and meas.text:
            units[uid] = meas.text.strip()

    facts: List[XbrlFact] = []
    for el in root.iter():
        ln = _localname(el.tag)
        if ln in {"xbrl", "schemaRef", "context", "unit", "footnoteLink", "presentationLink", "labelLink", "referenceLink"}:
            continue
        ctxref = el.get("contextRef")
        if not ctxref:
            continue
        if el.text is None:
            continue
        val = normalize_num(el.text)
        if val is None:
            continue

        facts.append(
            XbrlFact(
                localname=ln,
                qname=el.tag,
                context_ref=ctxref,
                unit_ref=el.get("unitRef"),
                decimals=el.get("decimals"),
                value=val,
            )
        )

    return facts, contexts, units


def pick_primary_period(contexts: Dict[str, XbrlContext]) -> Tuple[Optional[str], Optional[str]]:
    def to_dt(s: str) -> Optional[datetime]:
        try:
            return datetime.strptime(s, "%Y-%m-%d")
        except Exception:
            return None

    durations = [c.end_date for c in contexts.values() if c.end_date]
    instants = [c.instant for c in contexts.values() if c.instant]

    best = None
    kind = None

    for d in durations:
        dt = to_dt(d)
        if dt and (best is None or dt > best):
            best = dt
            kind = "endDate"

    if best is None:
        for d in instants:
            dt = to_dt(d)
            if dt and (best is None or dt > best):
                best = dt
                kind = "instant"

    if best is None:
        return None, None
    return best.strftime("%Y-%m-%d"), kind


def fact_index_by_localname(facts: List[XbrlFact]) -> Dict[str, List[XbrlFact]]:
    idx: Dict[str, List[XbrlFact]] = {}
    for f in facts:
        idx.setdefault(f.localname.lower(), []).append(f)
    return idx


def choose_fact(
    idx: Dict[str, List[XbrlFact]],
    contexts: Dict[str, XbrlContext],
    candidates: List[str],
    target_date: Optional[str]
) -> Optional[XbrlFact]:
    if not candidates:
        return None

    possible: List[XbrlFact] = []
    for c in candidates:
        possible.extend(idx.get(c.lower(), []))

    if not possible:
        return None
    if not target_date:
        return possible[0]

    for f in possible:
        ctx = contexts.get(f.context_ref or "", None)
        if not ctx:
            continue
        if ctx.end_date == target_date or ctx.instant == target_date:
            return f

    return possible[0]


# -----------------------------
# Key figures mapping (best effort)
# -----------------------------

MAPPING: Dict[str, List[str]] = {
    "assets": ["Assets", "Aktiver", "Balancesum", "BalanceSheetAssets", "TotalAssets"],
    "equity": ["Equity", "Egenkapital", "TotalEquity", "EquityTotal", "EquityIncludingMinorityInterests"],
    "liabilities": ["Liabilities", "Forpligtelser", "TotalLiabilities", "LiabilitiesTotal"],
    "current_assets": ["CurrentAssets", "Omsaetningsaktiver", "Omsætningsaktiver"],
    "current_liabilities": ["CurrentLiabilities", "KortfristedeForpligtelser", "KortfristedeGældsforpligtelser", "KortfristedeGaeldsforpligtelser"],
    "cash": ["CashAndCashEquivalents", "LikvideBeholdninger", "LikvideMidler", "Cash"],
    "inventory": ["Inventories", "Varebeholdninger", "Inventory"],
    "receivables": ["Receivables", "Tilgodehavender", "TradeAndOtherReceivables"],
    "revenue": ["Revenue", "Nettoomsaetning", "Nettoomsætning", "NetTurnover"],
    "gross_profit": ["GrossProfit", "Bruttoresultat"],
    "ebit": ["ProfitLossFromOperatingActivities", "EBIT", "ResultatAfPrimaerDrift", "ResultatAfPrimærDrift"],
    "ebt": ["ProfitLossBeforeTax", "ResultatFoerSkat", "ResultatFørSkat"],
    "net_income": ["ProfitLoss", "AaretsResultat", "ÅretsResultat", "ResultatEfterSkat"],
    "interest_expense": ["FinanceCosts", "FinansielleOmkostninger", "Renteomkostninger", "InterestExpense"],
    "employees": ["AverageNumberOfEmployees", "GennemsnitligtAntalAnsatte", "AntalAnsatte"],
}


def compute_ratios(vals: Dict[str, Optional[float]]) -> Dict[str, Optional[float]]:
    A = vals.get("assets")
    E = vals.get("equity")
    L = vals.get("liabilities")
    CA = vals.get("current_assets")
    CL = vals.get("current_liabilities")
    Rev = vals.get("revenue")
    EBIT = vals.get("ebit")
    NI = vals.get("net_income")
    Inv = vals.get("inventory")
    Cash = vals.get("cash")
    IntExp = vals.get("interest_expense")

    out: Dict[str, Optional[float]] = {}
    out["equity_ratio"] = (E / A) if (E is not None and A not in (None, 0)) else None
    out["debt_ratio"] = (L / A) if (L is not None and A not in (None, 0)) else None
    out["current_ratio"] = (CA / CL) if (CA is not None and CL not in (None, 0)) else None
    out["quick_ratio"] = ((CA - (Inv or 0)) / CL) if (CA is not None and CL not in (None, 0)) else None
    out["cash_ratio"] = (Cash / CL) if (Cash is not None and CL not in (None, 0)) else None
    out["roa"] = (NI / A) if (NI is not None and A not in (None, 0)) else None
    out["roe"] = (NI / E) if (NI is not None and E not in (None, 0)) else None
    out["net_margin"] = (NI / Rev) if (NI is not None and Rev not in (None, 0)) else None
    out["ebit_margin"] = (EBIT / Rev) if (EBIT is not None and Rev not in (None, 0)) else None
    out["asset_turnover"] = (Rev / A) if (Rev is not None and A not in (None, 0)) else None
    out["interest_coverage"] = (EBIT / IntExp) if (EBIT is not None and IntExp not in (None, 0)) else None
    out["working_capital"] = (CA - CL) if (CA is not None and CL is not None) else None
    out["altman_x1_wc_ta"] = (out["working_capital"] / A) if (out["working_capital"] is not None and A not in (None, 0)) else None
    out["altman_x3_ebit_ta"] = (EBIT / A) if (EBIT is not None and A not in (None, 0)) else None
    out["altman_x5_sales_ta"] = out["asset_turnover"]
    out["altman_x2_re_ta"] = None
    out["altman_x4_mve_tl"] = None
    out["altman_z_approx"] = None
    return out


# -----------------------------
# Download (HTTP/2 via httpx) + retries/backoff
# -----------------------------

def download_file_http2(
    url: str,
    outdir: Path,
    client: httpx.Client,
    logger: logging.Logger,
    timeout: float = 90.0,
    max_retries: int = 6,
    backoff_base: float = 2.0,
    backoff_start: float = 2.0,
) -> Path:
    safe_mkdir(outdir)
    fallback_base = sha1_text(url)

    attempt = 0
    wait = backoff_start

    while True:
        attempt += 1
        logger.info(f"DOWNLOAD start | attempt={attempt}/{max_retries+1} | url={url}")

        try:
            with client.stream("GET", url, timeout=timeout) as resp:
                status = resp.status_code

                if status in (401, 403):
                    raise RuntimeError(
                        f"{status} {resp.reason_phrase}. "
                        "Gateway likely blocks non-browser TLS fingerprint OR requires additional session context. "
                        "HTTP/2 is enabled; next fallback is Playwright (real browser download)."
                    )

                if status == 429:
                    retry_after = resp.headers.get("Retry-After")
                    if retry_after:
                        try:
                            wait = max(wait, float(retry_after))
                        except Exception:
                            pass
                    if attempt > max_retries + 1:
                        resp.raise_for_status()
                    logger.warning(f"HTTP 429 | sleeping {wait:.1f}s then retry")
                    time.sleep(wait)
                    wait *= backoff_base
                    continue

                if 500 <= status <= 599:
                    if attempt > max_retries + 1:
                        resp.raise_for_status()
                    logger.warning(f"HTTP {status} | sleeping {wait:.1f}s then retry")
                    time.sleep(wait)
                    wait *= backoff_base
                    continue

                resp.raise_for_status()

                cd = resp.headers.get("Content-Disposition")
                ct = resp.headers.get("Content-Type", "")
                fn = parse_content_disposition_filename(cd)
                if not fn:
                    fn = fallback_base + guess_ext_from_content_type(ct)
                fn = fn.replace("/", "_").replace("\\", "_")

                target = outdir / fn
                with open(target, "wb") as f:
                    for chunk in resp.iter_bytes(chunk_size=1024 * 256):
                        if chunk:
                            f.write(chunk)

                logger.info(f"DOWNLOAD done  | saved={target} | content_type={ct}")
                return target

        except httpx.ReadTimeout:
            if attempt > max_retries + 1:
                raise
            logger.warning(f"TIMEOUT | sleeping {wait:.1f}s then retry")
            time.sleep(wait)
            wait *= backoff_base
            continue


def extract_if_zip(path: Path, outdir: Path, logger: logging.Logger) -> List[Path]:
    if path.suffix.lower() != ".zip":
        return [path]
    safe_mkdir(outdir)
    logger.info(f"UNZIP start   | zip={path} | outdir={outdir}")
    extracted: List[Path] = []
    with zipfile.ZipFile(path, "r") as z:
        for member in z.namelist():
            member_safe = member.replace("..", "_").lstrip("/\\")
            dest = outdir / member_safe
            if member.endswith("/"):
                safe_mkdir(dest)
                continue
            safe_mkdir(dest.parent)
            with z.open(member) as src, open(dest, "wb") as dst:
                dst.write(src.read())
            extracted.append(dest)
    logger.info(f"UNZIP done    | files={len(extracted)}")
    return extracted


def pick_xbrl_instance(files: List[Path]) -> Optional[Path]:
    candidates: List[Path] = []
    for p in files:
        suf = p.suffix.lower()
        if suf in {".xbrl", ".xml", ".xhtml", ".htm", ".html"}:
            name = p.name.lower()
            if "schema" in name or name.endswith(".xsd"):
                continue
            candidates.append(p)
    if not candidates:
        return None
    candidates.sort(key=lambda x: x.stat().st_size if x.exists() else 0, reverse=True)
    return candidates[0]


def process_one_report(
    cvr: str,
    navn: str,
    year_idx: int,
    url: str,
    outdir: Path,
    client: httpx.Client,
    logger: logging.Logger,
    timeout: float,
    polite_sleep: float,
    max_retries: int,
    backoff_base: float,
    backoff_start: float,
) -> Tuple[Optional[Dict], List[Dict], Optional[Dict]]:
    try:
        if is_blank(url):
            return None, [], None

        logger.info(f"REPORT start  | cvr={cvr} | year_{year_idx}")

        company_dir = outdir / "downloads" / cvr / f"year_{year_idx}"
        safe_mkdir(company_dir)

        time.sleep(polite_sleep)

        downloaded = download_file_http2(
            url=url,
            outdir=company_dir,
            client=client,
            logger=logger,
            timeout=timeout,
            max_retries=max_retries,
            backoff_base=backoff_base,
            backoff_start=backoff_start,
        )

        extracted = extract_if_zip(downloaded, company_dir / "unzipped", logger=logger)
        instance = pick_xbrl_instance(extracted)
        if instance is None:
            if downloaded.suffix.lower() in {".xml", ".xbrl", ".xhtml", ".html", ".htm"}:
                instance = downloaded
            else:
                raise RuntimeError(f"Could not locate XBRL/XML instance in downloaded content ({downloaded.name}).")

        logger.info(f"XBRL picked   | instance={instance}")

        facts, contexts, units = parse_xbrl_instance(instance)
        target_date, kind = pick_primary_period(contexts)

        idx = fact_index_by_localname(facts)

        currency = None
        for u in units.values():
            if "iso4217" in (u or "").lower():
                currency = u
                break

        vals: Dict[str, Optional[float]] = {}
        for key, cands in MAPPING.items():
            f = choose_fact(idx, contexts, cands, target_date)
            vals[key] = f.value if f else None

        ratios = compute_ratios(vals)

        wide_row = {
            "cvr": cvr,
            "navn": navn,
            "year_index": year_idx,
            "report_date": target_date,
            "report_date_kind": kind,
            "currency_unit": currency,
            "source_url": url,
            "xbrl_file": str(instance),
            **{f"raw_{k}": v for k, v in vals.items()},
            **ratios,
        }

        long_rows: List[Dict] = []
        for f in facts:
            ctx = contexts.get(f.context_ref or "", None)
            long_rows.append({
                "cvr": cvr,
                "navn": navn,
                "year_index": year_idx,
                "report_date": target_date,
                "fact_localname": f.localname,
                "fact_qname": f.qname,
                "value": f.value,
                "context_ref": f.context_ref,
                "context_end_date": (ctx.end_date if ctx else None),
                "context_instant": (ctx.instant if ctx else None),
                "unit_ref": f.unit_ref,
                "unit_measure": (units.get(f.unit_ref) if f.unit_ref else None),
                "decimals": f.decimals,
            })

        logger.info(f"REPORT done   | cvr={cvr} | year_{year_idx} | report_date={target_date}")
        return wide_row, long_rows, None

    except Exception as e:
        logger.error(f"REPORT error  | cvr={cvr} | year_{year_idx} | err={e}")
        return None, [], {
            "cvr": cvr,
            "navn": navn,
            "year_index": year_idx,
            "source_url": url,
            "error": str(e),
        }


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--input", required=True, help="Path to Konkurser.csv (semicolon-separated).")
    ap.add_argument("--outdir", required=True, help="Output directory.")
    ap.add_argument("--timeout", type=float, default=90.0, help="HTTP timeout seconds.")
    ap.add_argument("--cookie", default=None, help="Raw Cookie header value (copy from browser devtools).")
    ap.add_argument("--polite_sleep", type=float, default=1.5, help="Sleep seconds between downloads.")
    ap.add_argument("--max_retries", type=int, default=6, help="Max retries for HTTP errors (e.g., 429/5xx).")
    ap.add_argument("--backoff_base", type=float, default=2.0, help="Exponential backoff base for retries.")
    ap.add_argument("--backoff_start", type=float, default=2.0, help="Initial wait seconds for retry.")
    args = ap.parse_args()

    in_path = Path(args.input)
    outdir = Path(args.outdir)
    safe_mkdir(outdir)

    logger = setup_logger(outdir)
    logger.info("RUN start")

    df = pd.read_csv(in_path, sep=";", dtype=str, usecols=[0, 1, 2, 3, 4, 5, 6])

    cookie_clean = None
    if args.cookie:
        cookie_clean = args.cookie.replace("\r", "").replace("\n", "").strip()
        logger.info(f"Cookie provided. len={len(cookie_clean)}")
    else:
        logger.warning("No cookie provided. Downloads likely fail with 403.")

    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/144.0.0.0 Safari/537.36",
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "da,en-US;q=0.9,en;q=0.8",
        "Cache-Control": "max-age=0",
        "Pragma": "no-cache",
        "Referer": "https://datacvr.virk.dk/",
    }
    if cookie_clean:
        headers["Cookie"] = cookie_clean

    # HTTP/2 client
    client = httpx.Client(http2=True, headers=headers, follow_redirects=True)

    total_companies = len(df)
    logger.info(f"Companies in input: {total_companies}")

    wide_rows: List[Dict] = []
    long_rows_all: List[Dict] = []
    error_rows: List[Dict] = []

    for idx_row, row in df.iterrows():
        cvr = str(row.get("cvr", "")).strip()
        navn = str(row.get("navn", "")).strip()
        logger.info(f"COMPANY start | {idx_row+1}/{total_companies} | cvr={cvr} | navn={navn}")

        reports_ok = 0
        reports_err = 0
        reports_total = 0

        for i in range(1, 6):
            url = row.get(f"year_{i}")
            if is_blank(url):
                continue
            reports_total += 1

            wide, long_rows, err = process_one_report(
                cvr=cvr,
                navn=navn,
                year_idx=i,
                url=str(url).strip(),
                outdir=outdir,
                client=client,
                logger=logger,
                timeout=args.timeout,
                polite_sleep=args.polite_sleep,
                max_retries=args.max_retries,
                backoff_base=args.backoff_base,
                backoff_start=args.backoff_start,
            )

            if wide:
                wide_rows.append(wide)
                reports_ok += 1
            if long_rows:
                long_rows_all.extend(long_rows)
            if err:
                error_rows.append(err)
                reports_err += 1

        logger.info(f"COMPANY done  | cvr={cvr} | reports_total={reports_total} | ok={reports_ok} | err={reports_err}")

    client.close()

    wide_df = pd.DataFrame(wide_rows)
    long_df = pd.DataFrame(long_rows_all)
    err_df = pd.DataFrame(error_rows)

    wide_out = outdir / "early_warning_keyfigures_wide.csv"
    long_out = outdir / "early_warning_facts_long.csv"
    err_out = outdir / "early_warning_errors.csv"

    wide_df.to_csv(wide_out, index=False, encoding="utf-8")
    long_df.to_csv(long_out, index=False, encoding="utf-8")
    err_df.to_csv(err_out, index=False, encoding="utf-8")

    logger.info(f"RUN done | Wide: {wide_out} | Long: {long_out} | Errors: {err_out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
