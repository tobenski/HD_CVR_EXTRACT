#!/usr/bin/env python3
# -*- coding: utf-8 -*-

import argparse
import asyncio
import hashlib
import logging
import os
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
from playwright._impl._errors import TargetClosedError


# -----------------------------
# Regex / heuristics
# -----------------------------

NUM_RE = re.compile(r"^-?\d+(?:[.,]\d+)?$")
YEAR_RE = re.compile(r"\b(19|20)\d{2}\b")
DOWNLOAD_URL_RE = re.compile(r"/gateway/dokument/downloadDokumentForVirksomhed", re.IGNORECASE)

TAB_KEYWORDS = [
    "Regnskaber", "Regnskab", "Årsrapport", "Årsrapporter",
    "Dokumenter", "Dokument", "Offentliggørelse", "Offentliggørelser",
]


# -----------------------------
# Utilities
# -----------------------------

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


def parse_year_from_text(text: str) -> Optional[int]:
    if not text:
        return None
    years = [int(m.group(0)) for m in YEAR_RE.finditer(text)]
    return max(years) if years else None


def _looks_like_xbrl_or_zip(head: bytes) -> bool:
    """
    True if:
      - ZIP (PK..)
      - or XML that contains <xbrl ...> / xbrli:xbrl etc.
    Reject if:
      - PDF (%PDF)
      - HTML
      - or unknown
    """
    h = head[:8192].lstrip()
    if h.startswith(b"PK\x03\x04") or h.startswith(b"PK\x05\x06") or h.startswith(b"PK\x07\x08"):
        return True
    if h.startswith(b"%PDF"):
        return False
    lower = h.lower()
    if lower.startswith(b"<!doctype html") or lower.startswith(b"<html") or b"<html" in lower[:200]:
        return False
    if b"<xbrl" in lower or b":xbrl" in lower or b"xbrli:xbrl" in lower:
        return True
    return False


# -----------------------------
# Logging
# -----------------------------

def setup_logger(outdir: Path) -> logging.Logger:
    safe_mkdir(outdir)
    logger = logging.getLogger("cvr_find_and_extract_xbrl")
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
# Input
# -----------------------------

def read_input_csv(path: Path, logger: logging.Logger) -> pd.DataFrame:
    encodings = ["utf-8-sig", "utf-8", "cp1252", "latin1"]
    delims = [";", ",", "\t"]
    last_err = None

    for enc in encodings:
        for sep in delims:
            try:
                df = pd.read_csv(path, sep=sep, dtype=str, encoding=enc)
                df.columns = [c.strip().lower() for c in df.columns]
                if "cvr" in df.columns and "navn" in df.columns:
                    df["cvr"] = df["cvr"].astype(str).str.strip()
                    df["navn"] = df["navn"].astype(str).str.strip()
                    logger.info(f"INPUT read    | file={path} | sep='{sep}' | encoding={enc} | rows={len(df)}")
                    return df
            except Exception as e:
                last_err = e

    raise RuntimeError(
        f"Could not read input file with expected columns (cvr, navn). Last error: {last_err}"
    )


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
# Candidate model for links
# -----------------------------

@dataclass
class Candidate:
    url: str
    year: Optional[int]
    context_text: str
    source: str  # "dom" or "click"


# -----------------------------
# UI helpers (find links)
# -----------------------------

async def close_popup_safely(popup, logger: logging.Logger) -> None:
    try:
        await popup.wait_for_timeout(150)
        await popup.close()
        logger.info("UI popup     | closed")
    except Exception:
        pass


async def maybe_click_tabs(page, logger: logging.Logger, cvr: str) -> None:
    await page.wait_for_timeout(350)
    for kw in TAB_KEYWORDS:
        try:
            loc = page.locator("a, button").filter(has_text=re.compile(rf"\b{re.escape(kw)}\b", re.IGNORECASE)).first
            if await loc.count() > 0:
                await loc.click(timeout=2500)
                logger.info(f"UI action    | cvr={cvr} | clicked_tab='{kw}'")
                await page.wait_for_timeout(900)
                return
        except Exception:
            continue


async def auto_scroll(page, steps: int = 7, pause_ms: int = 450) -> None:
    for _ in range(steps):
        await page.evaluate("window.scrollBy(0, document.body.scrollHeight);")
        await page.wait_for_timeout(pause_ms)


async def collect_dom_candidates(page, logger: logging.Logger, cvr: str) -> List[Candidate]:
    """
    Finder XBRL-lenker via DOM:
    - Fanger både <a><span>XBRL</span></a> og tilfælde hvor span ligger "ved siden af".
    - Kun EXACT "XBRL" tekst (ikke iXBRL/PDF).
    """
    js = r"""
    () => {
      function norm(t){ return (t || "").replace(/\s+/g, " ").trim(); }

      const spans = Array.from(document.querySelectorAll("span"));
      const xbrlSpans = spans.filter(s => norm(s.innerText) === "XBRL");

      const out = [];

      function absUrl(href){
        try { return new URL(href, window.location.href).toString(); }
        catch(e){ return null; }
      }

      for (const s of xbrlSpans){
        let a = s.closest("a[href]");

        if (!a){
          const row = s.closest("tr, li, [role='row'], section, article, div");
          if (row){
            const links = Array.from(row.querySelectorAll("a[href]"));
            let best = null;
            for (const L of links){
              const href = absUrl(L.getAttribute("href") || "");
              if (!href) continue;
              if (/\/gateway\/dokument\/downloadDokumentForVirksomhed/i.test(href)){
                best = L;
                break;
              }
              if (!best) best = L;
            }
            a = best;
          }
        }

        if (!a) continue;

        const href = absUrl(a.getAttribute("href") || "");
        if (!href) continue;

        const row = a.closest("tr, li, [role='row'], section, article, div");
        const ctx = norm(row ? row.innerText : (a.innerText || ""));

        out.push({ url: href, context: ctx });
      }

      const seen = new Set();
      const dedup = [];
      for (const x of out){
        if (seen.has(x.url)) continue;
        seen.add(x.url);
        dedup.push(x);
      }
      return dedup;
    }
    """
    raw = await page.evaluate(js)
    cands: List[Candidate] = []
    for item in raw or []:
        url = str(item.get("url", "")).strip()
        ctx = str(item.get("context", "")).strip()
        year = parse_year_from_text(ctx)
        if url:
            cands.append(Candidate(url=url, year=year, context_text=ctx, source="dom"))
    return cands


async def click_capture_candidates(page, logger: logging.Logger, cvr: str, timeout_ms: int, max_clicks: int = 12) -> List[Candidate]:
    """
    Fallback:
    - Klikker på elementer der visuelt er EXACT "XBRL"
    - Fanger download-URL ved at lytte efter response til /downloadDokumentForVirksomhed
    """
    loc = page.locator("a, button, [role='button'], [role='link'], span").filter(
        has_text=re.compile(r"^\s*XBRL\s*$", re.IGNORECASE)
    )

    n = await loc.count()
    if n == 0:
        return []

    logger.info(f"FALLBACK      | cvr={cvr} | exact_XBRL_elements={n}")

    out: List[Candidate] = []
    clicks = min(n, max_clicks)

    for i in range(clicks):
        try:
            el = loc.nth(i)

            click_target = el
            try:
                tag = await el.evaluate("(e) => e.tagName.toLowerCase()")
            except Exception:
                tag = ""
            if tag == "span":
                a = el.locator("xpath=ancestor::a[1]")
                if await a.count() > 0:
                    click_target = a.first

            async with page.expect_response(lambda r: bool(DOWNLOAD_URL_RE.search(r.url)), timeout=timeout_ms) as resp_info:
                await click_target.click(timeout=2500)

            resp = await resp_info.value
            url = resp.url

            try:
                ctx = (await click_target.evaluate(
                    """(e) => (e.closest('tr,li,[role="row"],section,article,div')?.innerText || e.innerText || '').trim()"""
                )).strip()
            except Exception:
                ctx = ""

            year = parse_year_from_text(ctx)
            out.append(Candidate(url=url, year=year, context_text=ctx, source="click"))
            logger.info(f"FALLBACK got   | cvr={cvr} | url={url[:120]}...")

            await page.wait_for_timeout(250)

        except Exception as e:
            logger.info(f"FALLBACK note  | cvr={cvr} | click_idx={i} | err={e}")
            continue

    seen = set()
    dedup: List[Candidate] = []
    for c in out:
        if c.url in seen:
            continue
        seen.add(c.url)
        dedup.append(c)
    return dedup


# -----------------------------
# Validation + download (browser context)
# -----------------------------

async def validate_via_browser_page(
    validator_page,
    url: str,
    timeout_ms: int,
    logger: logging.Logger,
    cvr: str,
    tmpdir: Path,
) -> bool:
    """
    Validerer via *browser navigation* (ikke context.request):
    - resp.body sniff (XML/ZIP ok, PDF/HTML nej)
    - fallback: download-event -> gem temp -> sniff -> slet
    """
    try:
        resp = await validator_page.goto(url, wait_until="domcontentloaded", timeout=timeout_ms)
        if resp is None:
            logger.info(f"VALIDATE      | cvr={cvr} | no_response | reject")
            return False

        status = resp.status
        if status in (401, 403):
            logger.info(f"VALIDATE      | cvr={cvr} | status={status} | reject")
            return False
        if status == 429:
            logger.info(f"VALIDATE      | cvr={cvr} | status=429 | reject_rate_limit")
            return False
        if status < 200 or status >= 300:
            logger.info(f"VALIDATE      | cvr={cvr} | status={status} | reject")
            return False

        body = await resp.body()
        if body:
            ok = _looks_like_xbrl_or_zip(body[:8192])
            logger.info(f"VALIDATE      | cvr={cvr} | method=body | {'ok' if ok else 'reject'}")
            return ok

        safe_mkdir(tmpdir)
        try:
            async with validator_page.expect_download(timeout=timeout_ms) as dl_info:
                await validator_page.goto(url, wait_until="domcontentloaded", timeout=timeout_ms)
            dl = await dl_info.value
        except Exception:
            logger.info(f"VALIDATE      | cvr={cvr} | method=download | no_download | reject")
            return False

        suggested = dl.suggested_filename or "tmp.bin"
        tmp_path = tmpdir / f"{cvr}_{os.getpid()}_{suggested}"
        await dl.save_as(str(tmp_path))

        head = tmp_path.read_bytes()[:8192]
        ok = _looks_like_xbrl_or_zip(head)

        try:
            tmp_path.unlink(missing_ok=True)
        except Exception:
            pass

        logger.info(f"VALIDATE      | cvr={cvr} | method=download | {'ok' if ok else 'reject'}")
        return ok

    except Exception as e:
        logger.info(f"VALIDATE      | cvr={cvr} | error={e} | reject")
        return False
    finally:
        try:
            await validator_page.goto("about:blank", timeout=timeout_ms)
        except Exception:
            pass


async def download_via_page(page, url: str, outdir: Path, logger: logging.Logger, timeout_ms: int) -> Path:
    """
    Download med *rigtig browser*:
      1) page.goto() + resp.body (hurtigst)
      2) fallback: expect_download
    """
    safe_mkdir(outdir)

    resp = await page.goto(url, wait_until="domcontentloaded", timeout=timeout_ms)
    if resp is None:
        raise RuntimeError("No response from page navigation.")
    status = resp.status

    if status in (401, 403):
        raise RuntimeError(f"{status} Forbidden in browser page. Session not established.")
    if status == 429:
        raise RuntimeError("429 Too Many Requests (rate-limited). Increase --polite_sleep_report.")
    if status < 200 or status >= 300:
        raise RuntimeError(f"HTTP {status} {resp.status_text}")

    headers = resp.headers
    ct = headers.get("content-type", "")
    cd = headers.get("content-disposition")

    body = await resp.body()
    if body:
        fn = parse_content_disposition_filename(cd) or (sha1_text(url) + (guess_ext_from_content_type(ct) or ".bin"))
        fn = fn.replace("/", "_").replace("\\", "_")
        fn = dedupe_double_extension(fn)
        target = outdir / fn
        target.write_bytes(body)
        logger.info(f"DOWNLOAD done  | method=body | saved={target} | content_type={ct}")
        return target

    logger.warning("Empty body from response; falling back to download event.")
    async with page.expect_download(timeout=timeout_ms) as dl_info:
        await page.goto(url, wait_until="domcontentloaded", timeout=timeout_ms)
    download = await dl_info.value
    suggested = download.suggested_filename or (sha1_text(url) + ".bin")
    suggested = dedupe_double_extension(suggested)
    target = outdir / suggested
    await download.save_as(str(target))
    logger.info(f"DOWNLOAD done  | method=download | saved={target}")
    return target


async def pick_last_5_valid(
    candidates: List[Candidate],
    validator_page,
    timeout_ms: int,
    logger: logging.Logger,
    cvr: str,
    tmpdir: Path,
) -> Tuple[List[str], int, int]:
    seen = set()
    uniq: List[Candidate] = []
    for c in candidates:
        if c.url in seen:
            continue
        seen.add(c.url)
        uniq.append(c)

    with_year = [c for c in uniq if c.year is not None]
    no_year = [c for c in uniq if c.year is None]

    ordered: List[Candidate] = []
    if with_year:
        by_year: Dict[int, Candidate] = {}
        for c in sorted(with_year, key=lambda x: x.year or 0, reverse=True):
            if c.year not in by_year:
                by_year[c.year] = c
        ordered.extend([by_year[y] for y in sorted(by_year.keys(), reverse=True)])
    ordered.extend(no_year)

    picked: List[str] = []
    ok_count = 0
    rej_count = 0

    for c in ordered:
        if len(picked) >= 5:
            break
        ok = await validate_via_browser_page(
            validator_page=validator_page,
            url=c.url,
            timeout_ms=timeout_ms,
            logger=logger,
            cvr=cvr,
            tmpdir=tmpdir,
        )
        if ok:
            picked.append(c.url)
            ok_count += 1
        else:
            rej_count += 1

    return picked, ok_count, rej_count


# -----------------------------
# Main pipeline: find links + extract
# -----------------------------

async def run(args) -> int:
    outdir = Path(args.outdir)
    safe_mkdir(outdir)
    logger = setup_logger(outdir)
    logger.info("RUN start")

    df = read_input_csv(Path(args.input), logger)
    logger.info(f"Companies in input: {len(df)}")

    tmp_validate_dir = outdir / "_tmp_validate"

    # Outputs
    link_rows: List[Dict[str, str]] = []
    wide_rows: List[Dict] = []
    long_rows: List[Dict] = []
    err_rows: List[Dict] = []

    async with async_playwright() as p:
        browser = None
        context = None
        page = None
        validator_page = None
        download_page = None

        try:
            browser = await p.chromium.connect_over_cdp(args.cdp_url)
            if not browser.contexts:
                raise RuntimeError("No browser contexts via CDP. Start Chrome with --remote-debugging-port and open datacvr first.")
            context = browser.contexts[0]

            page = await context.new_page()
            page.on("popup", lambda pop: asyncio.create_task(close_popup_safely(pop, logger)))

            validator_page = await context.new_page()
            download_page = await context.new_page()

            # Warm-up
            await page.goto("https://datacvr.virk.dk/", wait_until="domcontentloaded", timeout=args.timeout_ms)
            await page.wait_for_timeout(900)
            await validator_page.goto("https://datacvr.virk.dk/", wait_until="domcontentloaded", timeout=args.timeout_ms)
            await validator_page.wait_for_timeout(700)
            await download_page.goto("https://datacvr.virk.dk/", wait_until="domcontentloaded", timeout=args.timeout_ms)
            await download_page.wait_for_timeout(700)

            for idx, row in df.iterrows():
                cvr = str(row.get("cvr", "")).strip()
                navn = str(row.get("navn", "")).strip()
                company_url = f"https://datacvr.virk.dk/enhed/virksomhed/{cvr}"

                logger.info(f"COMPANY start | {idx+1}/{len(df)} | cvr={cvr} | navn={navn}")

                picked_links: List[str] = []
                try:
                    await asyncio.sleep(args.polite_sleep_company)

                    await page.goto(company_url, wait_until="domcontentloaded", timeout=args.timeout_ms)
                    await page.wait_for_timeout(1000)

                    await maybe_click_tabs(page, logger, cvr)
                    await auto_scroll(page, steps=7, pause_ms=450)

                    cands = await collect_dom_candidates(page, logger, cvr)
                    if len(cands) == 0:
                        cands = await click_capture_candidates(page, logger, cvr, args.timeout_ms)

                    logger.info(f"CANDIDATES    | cvr={cvr} | count={len(cands)}")

                    picked_links, ok_count, rej_count = await pick_last_5_valid(
                        candidates=cands,
                        validator_page=validator_page,
                        timeout_ms=args.timeout_ms,
                        logger=logger,
                        cvr=cvr,
                        tmpdir=tmp_validate_dir,
                    )

                    logger.info(
                        f"LINKS done    | cvr={cvr} | valid_ok={ok_count} | rejected={rej_count} | picked={len(picked_links)}"
                    )

                except Exception as e:
                    err_rows.append({
                        "cvr": cvr,
                        "navn": navn,
                        "stage": "find_links",
                        "year_index": "",
                        "source_url": company_url,
                        "error": str(e),
                    })
                    logger.warning(f"LINKS error   | cvr={cvr} | err={e}")

                # Write link row in requested format
                link_rows.append({
                    "cvr": cvr,
                    "navn": navn,
                    "year_1": picked_links[0] if len(picked_links) > 0 else "",
                    "year_2": picked_links[1] if len(picked_links) > 1 else "",
                    "year_3": picked_links[2] if len(picked_links) > 2 else "",
                    "year_4": picked_links[3] if len(picked_links) > 3 else "",
                    "year_5": picked_links[4] if len(picked_links) > 4 else "",
                })

                # If no links, continue
                if not picked_links:
                    logger.info(f"COMPANY done  | cvr={cvr} | extracted=0 (no valid XBRL links)")
                    continue

                # Extract pipeline for each year link (1..5)
                extracted_ok = 0
                for year_idx in range(1, 6):
                    url = picked_links[year_idx - 1] if len(picked_links) >= year_idx else ""
                    if not url:
                        continue

                    logger.info(f"REPORT start  | cvr={cvr} | year_{year_idx}")
                    try:
                        await asyncio.sleep(args.polite_sleep_report)

                        company_dir = outdir / "downloads" / cvr / f"year_{year_idx}"
                        safe_mkdir(company_dir)

                        downloaded = await download_via_page(
                            page=download_page,
                            url=url,
                            outdir=company_dir,
                            logger=logger,
                            timeout_ms=args.timeout_ms,
                        )

                        # Safety: ensure what we downloaded is actually XBRL/ZIP
                        head = downloaded.read_bytes()[:8192]
                        if not _looks_like_xbrl_or_zip(head):
                            raise RuntimeError(f"Downloaded file is not XBRL/ZIP (likely PDF/iXBRL): {downloaded.name}")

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
                        idxfacts = fact_index_by_localname(facts)

                        currency = None
                        for u in units.values():
                            if "iso4217" in (u or "").lower():
                                currency = u
                                break

                        vals: Dict[str, Optional[float]] = {}
                        for key, cands_names in MAPPING.items():
                            f = choose_fact(idxfacts, contexts, cands_names, target_date)
                            vals[key] = f.value if f else None

                        ratios = compute_ratios(vals)

                        wide_rows.append({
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
                        })

                        if not args.no_long:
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

                        extracted_ok += 1
                        logger.info(f"REPORT done   | cvr={cvr} | year_{year_idx} | report_date={target_date}")

                    except Exception as e:
                        err_rows.append({
                            "cvr": cvr,
                            "navn": navn,
                            "stage": "extract",
                            "year_index": year_idx,
                            "source_url": url,
                            "error": str(e),
                        })
                        logger.error(f"REPORT error  | cvr={cvr} | year_{year_idx} | err={e}")

                logger.info(f"COMPANY done  | cvr={cvr} | extracted_ok={extracted_ok}")

        except KeyboardInterrupt:
            logger.warning("KeyboardInterrupt - stopping gracefully.")
        finally:
            try:
                if validator_page:
                    await validator_page.close()
            except Exception:
                pass
            try:
                if download_page:
                    await download_page.close()
            except Exception:
                pass
            try:
                if page:
                    await page.close()
            except Exception:
                pass
            try:
                if browser:
                    await browser.close()
            except Exception:
                pass

    # Write outputs
    links_df = pd.DataFrame(link_rows)
    links_cols = ["cvr", "navn", "year_1", "year_2", "year_3", "year_4", "year_5"]
    for c in links_cols:
        if c not in links_df.columns:
            links_df[c] = ""
    links_df = links_df[links_cols]
    links_out = outdir / "cvr_xbrl_links.csv"
    links_df.to_csv(links_out, index=False, sep=";", encoding="utf-8-sig")

    wide_df = pd.DataFrame(wide_rows)
    wide_out = outdir / "early_warning_keyfigures_wide.csv"
    wide_df.to_csv(wide_out, index=False, encoding="utf-8")

    if args.no_long:
        long_out = None
    else:
        long_df = pd.DataFrame(long_rows)
        long_out = outdir / "early_warning_facts_long.csv"
        long_df.to_csv(long_out, index=False, encoding="utf-8")

    err_df = pd.DataFrame(err_rows)
    err_out = outdir / "pipeline_errors.csv"
    err_df.to_csv(err_out, index=False, sep=";", encoding="utf-8-sig")

    logger.info(
        f"RUN done | Links: {links_out} | Wide: {wide_out} | Long: {long_out if long_out else '(disabled)'} | Errors: {err_out}"
    )
    return 0


def parse_args():
    ap = argparse.ArgumentParser()
    ap.add_argument("--input", required=True, help="CSV with columns: cvr;navn (encoding auto-detected).")
    ap.add_argument("--outdir", required=True, help="Output directory.")
    ap.add_argument("--cdp_url", default="http://127.0.0.1:9222", help="Chrome remote debugging URL.")
    ap.add_argument("--timeout_ms", type=int, default=120_000, help="Timeout in milliseconds.")
    ap.add_argument("--polite_sleep_company", type=float, default=0.6, help="Sleep seconds between companies.")
    ap.add_argument("--polite_sleep_report", type=float, default=0.8, help="Sleep seconds between report downloads.")
    ap.add_argument("--no_long", action="store_true", help="Disable writing the long facts CSV (faster & smaller outputs).")
    return ap.parse_args()


if __name__ == "__main__":
    args = parse_args()
    raise SystemExit(asyncio.run(run(args)))
