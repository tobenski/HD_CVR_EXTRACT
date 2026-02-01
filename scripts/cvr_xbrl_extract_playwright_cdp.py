#!/usr/bin/env python3
# -*- coding: utf-8 -*-

import argparse
import asyncio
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
from lxml import etree
from playwright.async_api import async_playwright, TimeoutError as PWTimeoutError


# -----------------------------
# Utilities
# -----------------------------

NUM_RE = re.compile(r"^-?\d+(?:[.,]\d+)?$")


def safe_mkdir(p: Path) -> None:
    p.mkdir(parents=True, exist_ok=True)


def is_blank(x: Optional[str]) -> bool:
    return x is None or str(x).strip() == "" or str(x).strip().lower() == "nan"


def dedupe_double_extension(filename: str) -> str:
    """
    Fix cases like 'file.xml.xml' coming from a suggested filename + our own extension guessing.
    """
    lower = filename.lower()
    for ext in (".xml", ".xbrl", ".zip"):
        if lower.endswith(ext + ext):
            return filename[: -len(ext)]
    return filename


def normalize_num(s: str) -> Optional[float]:
    if s is None:
        return None
    t = str(s).strip().replace(" ", "")
    if t == "":
        return None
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


def count_non_null(d: Dict[str, Optional[float]]) -> int:
    return sum(1 for v in d.values() if v is not None)


# -----------------------------
# Logging
# -----------------------------

def setup_logger(outdir: Path) -> logging.Logger:
    safe_mkdir(outdir)
    logger = logging.getLogger("early_warning_cdp")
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
        if not isinstance(el.tag, str):
            continue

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
    "assets": ["Assets", "Aktiver", "Balancesum", "TotalAssets"],
    "equity": ["Equity", "Egenkapital", "TotalEquity"],
    "liabilities": ["Liabilities", "Forpligtelser", "TotalLiabilities"],
    "current_assets": ["CurrentAssets", "Omsaetningsaktiver", "Omsætningsaktiver"],
    "current_liabilities": ["CurrentLiabilities", "KortfristedeForpligtelser", "KortfristedeGaeldsforpligtelser"],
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
    return out


# -----------------------------
# Files
# -----------------------------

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
            if name.endswith(".xsd") or "schema" in name:
                continue
            candidates.append(p)
    if not candidates:
        return None
    candidates.sort(key=lambda x: x.stat().st_size if x.exists() else 0, reverse=True)
    return candidates[0]


# -----------------------------
# Download via real browser page
# -----------------------------

async def download_via_page(page, url: str, outdir: Path, logger: logging.Logger, timeout_ms: int) -> Path:
    safe_mkdir(outdir)

    # 1) Fast path: navigate -> response.body (works great for inline XML)
    t0 = time.perf_counter()
    resp = await page.goto(url, wait_until="domcontentloaded", timeout=timeout_ms)
    dt_ms = int((time.perf_counter() - t0) * 1000)

    if resp is None:
        raise RuntimeError("No response from page navigation.")
    status = resp.status

    if status in (401, 403):
        raise RuntimeError(f"{status} Forbidden in browser page. Session not established.")
    if status == 429:
        raise RuntimeError("429 Too Many Requests (rate-limited). Increase --polite_sleep.")
    if status < 200 or status >= 300:
        raise RuntimeError(f"HTTP {status} {resp.status_text}")

    headers = resp.headers
    ct = headers.get("content-type", "")
    cd = headers.get("content-disposition")

    body = await resp.body()
    if not body:
        # fallback if body empty (rare)
        logger.warning(f"Empty body from response; falling back to download event. | status={status} | ms={dt_ms} | ct={ct}")
    else:
        fn = parse_content_disposition_filename(cd) or (sha1_text(url) + (guess_ext_from_content_type(ct) or ".bin"))
        fn = fn.replace("/", "_").replace("\\", "_")
        fn = dedupe_double_extension(fn)  # FIX 1: remove ".xml.xml" etc.
        target = outdir / fn
        target.write_bytes(body)
        logger.info(
            f"DOWNLOAD done  | method=body | status={status} | ms={dt_ms} | bytes={len(body)} | saved={target} | content_type={ct}"
        )
        return target

    # 2) Fallback: download event (for attachments)
    t1 = time.perf_counter()
    async with page.expect_download(timeout=timeout_ms) as dl_info:
        await page.goto(url, wait_until="domcontentloaded", timeout=timeout_ms)
    dt2_ms = int((time.perf_counter() - t1) * 1000)

    download = await dl_info.value
    suggested = download.suggested_filename or (sha1_text(url) + ".bin")
    suggested = suggested.replace("/", "_").replace("\\", "_")
    suggested = dedupe_double_extension(suggested)  # FIX 1: also dedupe suggested filenames if needed
    target = outdir / suggested
    await download.save_as(str(target))
    size = target.stat().st_size if target.exists() else None
    logger.info(f"DOWNLOAD done  | method=download | ms={dt2_ms} | bytes={size} | saved={target}")
    return target


# -----------------------------
# Main pipeline
# -----------------------------

async def run(args) -> int:
    outdir = Path(args.outdir)
    safe_mkdir(outdir)
    logger = setup_logger(outdir)
    logger.info("RUN start")

    df = pd.read_csv(Path(args.input), sep=";", dtype=str)
    logger.info(f"Companies in input: {len(df)}")

    async with async_playwright() as p:
        # Connect to existing Chrome started with --remote-debugging-port
        browser = await p.chromium.connect_over_cdp(args.cdp_url)
        if not browser.contexts:
            raise RuntimeError(
                "No browser contexts found. Make sure Chrome is started with --remote-debugging-port and is running."
            )
        context = browser.contexts[0]

        # Create one page and reuse it (reduces re-challenge risk)
        page = await context.new_page()
        await page.goto("https://datacvr.virk.dk/", wait_until="domcontentloaded", timeout=args.timeout_ms)
        await asyncio.sleep(1.0)

        wide_rows: List[Dict] = []
        long_rows_all: List[Dict] = []
        error_rows: List[Dict] = []

        for idx_row, row in df.iterrows():
            cvr = str(row.get("cvr", "")).strip()
            navn = str(row.get("navn", "")).strip()

            logger.info(f"COMPANY start | {idx_row+1}/{len(df)} | cvr={cvr} | navn={navn}")

            reports_ok = 0
            reports_err = 0
            reports_total = 0

            for i in range(1, 6):
                url = row.get(f"year_{i}")
                if is_blank(url):
                    continue
                url = str(url).strip()
                reports_total += 1

                logger.info(f"REPORT start  | cvr={cvr} | year_{i}")
                company_dir = outdir / "downloads" / cvr / f"year_{i}"
                safe_mkdir(company_dir)

                t_report0 = time.perf_counter()
                try:
                    await asyncio.sleep(args.polite_sleep)

                    downloaded = await download_via_page(
                        page=page,
                        url=url,
                        outdir=company_dir,
                        logger=logger,
                        timeout_ms=args.timeout_ms,
                    )

                    extracted = extract_if_zip(downloaded, company_dir / "unzipped", logger=logger)
                    instance = pick_xbrl_instance(extracted)
                    if instance is None:
                        if downloaded.suffix.lower() in {".xml", ".xbrl", ".xhtml", ".html", ".htm"}:
                            instance = downloaded
                        else:
                            raise RuntimeError(
                                f"Could not locate XBRL/XML instance in downloaded content ({downloaded.name})."
                            )

                    inst_size = instance.stat().st_size if instance.exists() else None
                    logger.info(f"XBRL picked   | instance={instance} | bytes={inst_size}")

                    # Parse XBRL
                    t_parse0 = time.perf_counter()
                    facts, contexts, units = parse_xbrl_instance(instance)
                    parse_ms = int((time.perf_counter() - t_parse0) * 1000)

                    target_date, kind = pick_primary_period(contexts)
                    idxfacts = fact_index_by_localname(facts)

                    currency = None
                    for u in units.values():
                        if "iso4217" in (u or "").lower():
                            currency = u
                            break

                    vals: Dict[str, Optional[float]] = {}
                    for key, cands in MAPPING.items():
                        f = choose_fact(idxfacts, contexts, cands, target_date)
                        vals[key] = f.value if f else None

                    ratios = compute_ratios(vals)

                    # FIX 2: Better logging (counts + parse time + mapping coverage)
                    mapped_raw_present = count_non_null(vals)
                    ratios_present = count_non_null(ratios)
                    logger.info(
                        "REPORT parsed | "
                        f"cvr={cvr} | year_{i} | report_date={target_date} | "
                        f"facts={len(facts)} | contexts={len(contexts)} | units={len(units)} | "
                        f"raw_present={mapped_raw_present}/{len(vals)} | ratios_present={ratios_present}/{len(ratios)} | "
                        f"parse_ms={parse_ms}"
                    )

                    wide_rows.append({
                        "cvr": cvr,
                        "navn": navn,
                        "year_index": i,
                        "report_date": target_date,
                        "report_date_kind": kind,
                        "currency_unit": currency,
                        "source_url": url,
                        "xbrl_file": str(instance),
                        **{f"raw_{k}": v for k, v in vals.items()},
                        **ratios,
                    })

                    for f in facts:
                        ctx = contexts.get(f.context_ref or "", None)
                        long_rows_all.append({
                            "cvr": cvr,
                            "navn": navn,
                            "year_index": i,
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

                    reports_ok += 1
                    report_ms = int((time.perf_counter() - t_report0) * 1000)
                    logger.info(f"REPORT done   | cvr={cvr} | year_{i} | report_date={target_date} | ms={report_ms}")

                except Exception as e:
                    reports_err += 1
                    report_ms = int((time.perf_counter() - t_report0) * 1000)
                    logger.error(f"REPORT error  | cvr={cvr} | year_{i} | ms={report_ms} | err={e}")
                    error_rows.append({
                        "cvr": cvr,
                        "navn": navn,
                        "year_index": i,
                        "source_url": url,
                        "error": str(e),
                    })

            logger.info(f"COMPANY done  | cvr={cvr} | reports_total={reports_total} | ok={reports_ok} | err={reports_err}")

        await page.close()
        await browser.close()

    # Write outputs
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


def parse_args():
    ap = argparse.ArgumentParser()
    ap.add_argument("--input", required=True, help="Path to Konkurser.csv (semicolon-separated).")
    ap.add_argument("--outdir", required=True, help="Output directory.")
    ap.add_argument("--cdp_url", default="http://127.0.0.1:9222", help="Chrome remote debugging URL.")
    ap.add_argument("--polite_sleep", type=float, default=2.5, help="Sleep seconds between downloads (increase if 429).")
    ap.add_argument("--timeout_ms", type=int, default=120_000, help="Timeout in milliseconds per request.")
    return ap.parse_args()


if __name__ == "__main__":
    args = parse_args()
    raise SystemExit(asyncio.run(run(args)))
