#!/usr/bin/env python3
# -*- coding: utf-8 -*-

import argparse
import asyncio
import logging
import os
import re
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import pandas as pd
from playwright.async_api import async_playwright, TimeoutError as PWTimeoutError
from playwright._impl._errors import TargetClosedError


# -----------------------------
# Regex / heuristics
# -----------------------------

YEAR_RE = re.compile(r"\b(19|20)\d{2}\b")
DOWNLOAD_URL_RE = re.compile(r"/gateway/dokument/downloadDokumentForVirksomhed", re.IGNORECASE)

TAB_KEYWORDS = [
    "Regnskaber", "Regnskab", "Årsrapport", "Årsrapporter",
    "Dokumenter", "Dokument", "Offentliggørelse", "Offentliggørelser",
]


# -----------------------------
# Logging
# -----------------------------

def safe_mkdir(p: Path) -> None:
    p.mkdir(parents=True, exist_ok=True)


def setup_logger(outdir: Path) -> logging.Logger:
    safe_mkdir(outdir)
    logger = logging.getLogger("cvr_find_xbrl_links")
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
# Candidate model
# -----------------------------

@dataclass
class Candidate:
    url: str
    year: Optional[int]
    context_text: str
    source: str  # "dom" or "click"


def parse_year_from_text(text: str) -> Optional[int]:
    if not text:
        return None
    years = [int(m.group(0)) for m in YEAR_RE.finditer(text)]
    return max(years) if years else None


# -----------------------------
# UI helpers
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


# -----------------------------
# Find candidates
# -----------------------------

async def collect_dom_candidates(page, logger: logging.Logger, cvr: str) -> List[Candidate]:
    """
    Finder XBRL-lenker via DOM:
    - Fanger både <a><span>XBRL</span>...</a> og tilfælde hvor span ligger "ved siden af".
    - Kun "EXACT" tekst XBRL (ikke iXBRL/PDF).
    """
    js = r"""
    () => {
      function norm(t){ return (t || "").replace(/\s+/g, " ").trim(); }

      // Find alle spans der EXACT er "XBRL"
      const spans = Array.from(document.querySelectorAll("span"));
      const xbrlSpans = spans.filter(s => norm(s.innerText) === "XBRL");

      const out = [];

      function absUrl(href){
        try { return new URL(href, window.location.href).toString(); }
        catch(e){ return null; }
      }

      for (const s of xbrlSpans){
        // 1) Hvis span er inde i et link
        let a = s.closest("a[href]");

        // 2) Ellers: kig efter nærmeste link i samme "row"/container
        if (!a){
          const row = s.closest("tr, li, [role='row'], section, article, div");
          if (row){
            // Find den nærmeste a[href] i row som virker relevant
            const links = Array.from(row.querySelectorAll("a[href]"));
            // Prioritér download-endpoint hvis der findes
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

      // Dedup by url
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
    - Åbner ikke nye tabs (og lukker popups hvis de kommer).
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

            # Hvis span -> klik nærmeste anchor hvis muligt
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

            # Context tekst fra row/container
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

    # dedup
    seen = set()
    dedup: List[Candidate] = []
    for c in out:
        if c.url in seen:
            continue
        seen.add(c.url)
        dedup.append(c)
    return dedup


# -----------------------------
# Validation via real browser page (NO context.request)
# -----------------------------

def _looks_like_xbrl_or_zip(head: bytes) -> bool:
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


async def validate_via_browser_page(
    validator_page,
    url: str,
    timeout_ms: int,
    logger: logging.Logger,
    cvr: str,
    tmpdir: Path,
) -> bool:
    """
    Validerer via *browser navigation*, så Cloudflare/session ikke giver 403.
    - Prøver først page.goto() og resp.body()
    - Hvis det trigger download (attachment), bruger expect_download, gemmer temp og sniffer bytes.
    """
    try:
        # 1) Try goto -> body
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

        # Read body
        body = await resp.body()
        if body:
            ok = _looks_like_xbrl_or_zip(body[:8192])
            logger.info(f"VALIDATE      | cvr={cvr} | method=body | {'ok' if ok else 'reject'}")
            return ok

        # 2) If empty body: try download event
        safe_mkdir(tmpdir)
        try:
            async with validator_page.expect_download(timeout=timeout_ms) as dl_info:
                await validator_page.goto(url, wait_until="domcontentloaded", timeout=timeout_ms)
            dl = await dl_info.value
        except Exception:
            logger.info(f"VALIDATE      | cvr={cvr} | method=download | no_download | reject")
            return False

        # Save temp
        suggested = dl.suggested_filename or "tmp.bin"
        tmp_path = tmpdir / f"{cvr}_{os.getpid()}_{suggested}"
        await dl.save_as(str(tmp_path))

        # Sniff bytes
        head = tmp_path.read_bytes()[:8192]
        ok = _looks_like_xbrl_or_zip(head)

        # cleanup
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
        # Keep validator page "clean"
        try:
            await validator_page.goto("about:blank", timeout=timeout_ms)
        except Exception:
            pass


async def pick_last_5_valid(
    candidates: List[Candidate],
    validator_page,
    timeout_ms: int,
    logger: logging.Logger,
    cvr: str,
    tmpdir: Path,
) -> Tuple[List[str], int, int]:
    # Dedup
    seen = set()
    uniq: List[Candidate] = []
    for c in candidates:
        if c.url in seen:
            continue
        seen.add(c.url)
        uniq.append(c)

    # Prefer by year desc, then others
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
# Main
# -----------------------------

async def run(args) -> int:
    outdir = Path(args.outdir)
    safe_mkdir(outdir)
    logger = setup_logger(outdir)
    logger.info("RUN start")

    df = read_input_csv(Path(args.input), logger)
    logger.info(f"Companies in input: {len(df)}")

    out_rows: List[Dict[str, str]] = []
    err_rows: List[Dict[str, str]] = []

    tmp_validate_dir = outdir / "_tmp_validate"

    async with async_playwright() as p:
        browser = None
        context = None
        page = None
        validator_page = None

        try:
            browser = await p.chromium.connect_over_cdp(args.cdp_url)
            if not browser.contexts:
                raise RuntimeError("No browser contexts via CDP. Start Chrome with --remote-debugging-port and open datacvr first.")
            context = browser.contexts[0]

            page = await context.new_page()
            page.on("popup", lambda pop: asyncio.create_task(close_popup_safely(pop, logger)))

            # Dedicated page for validation (keeps main page on company UI)
            validator_page = await context.new_page()

            # Warm-up both pages
            await page.goto("https://datacvr.virk.dk/", wait_until="domcontentloaded", timeout=args.timeout_ms)
            await page.wait_for_timeout(900)
            await validator_page.goto("https://datacvr.virk.dk/", wait_until="domcontentloaded", timeout=args.timeout_ms)
            await validator_page.wait_for_timeout(700)

            for i, row in df.iterrows():
                cvr = str(row.get("cvr", "")).strip()
                navn = str(row.get("navn", "")).strip()
                company_url = f"https://datacvr.virk.dk/enhed/virksomhed/{cvr}"

                logger.info(f"COMPANY start | {i+1}/{len(df)} | cvr={cvr} | navn={navn}")

                try:
                    await asyncio.sleep(args.polite_sleep)

                    await page.goto(company_url, wait_until="domcontentloaded", timeout=args.timeout_ms)
                    await page.wait_for_timeout(1100)

                    # Some pages need a tab click to show the table
                    await maybe_click_tabs(page, logger, cvr)
                    await auto_scroll(page, steps=7, pause_ms=450)

                    cands = await collect_dom_candidates(page, logger, cvr)

                    # If still empty, try click-capture
                    if len(cands) == 0:
                        cands = await click_capture_candidates(page, logger, cvr, args.timeout_ms)

                    logger.info(f"CANDIDATES    | cvr={cvr} | count={len(cands)}")

                    picked, ok_count, rej_count = await pick_last_5_valid(
                        candidates=cands,
                        validator_page=validator_page,
                        timeout_ms=args.timeout_ms,
                        logger=logger,
                        cvr=cvr,
                        tmpdir=tmp_validate_dir,
                    )

                    out_rows.append({
                        "cvr": cvr,
                        "navn": navn,
                        "year_1": picked[0] if len(picked) > 0 else "",
                        "year_2": picked[1] if len(picked) > 1 else "",
                        "year_3": picked[2] if len(picked) > 2 else "",
                        "year_4": picked[3] if len(picked) > 3 else "",
                        "year_5": picked[4] if len(picked) > 4 else "",
                    })

                    logger.info(
                        f"COMPANY done  | cvr={cvr} | found={len(cands)} | valid_ok={ok_count} | rejected={rej_count} | picked={len([x for x in picked if x])}"
                    )

                    if len(picked) == 0:
                        err_rows.append({
                            "cvr": cvr,
                            "navn": navn,
                            "company_url": company_url,
                            "stage": "validate",
                            "error": "No valid XBRL/ZIP links after validation (PDF/iXBRL filtered or blocked).",
                        })

                except PWTimeoutError as e:
                    msg = f"Timeout: {e}"
                    logger.warning(f"COMPANY error | cvr={cvr} | {msg}")
                    out_rows.append({"cvr": cvr, "navn": navn, "year_1": "", "year_2": "", "year_3": "", "year_4": "", "year_5": ""})
                    err_rows.append({"cvr": cvr, "navn": navn, "company_url": company_url, "stage": "timeout", "error": msg})

                except TargetClosedError as e:
                    msg = f"TargetClosedError (browser/page closed): {e}"
                    logger.warning(f"COMPANY error | cvr={cvr} | {msg}")
                    out_rows.append({"cvr": cvr, "navn": navn, "year_1": "", "year_2": "", "year_3": "", "year_4": "", "year_5": ""})
                    err_rows.append({"cvr": cvr, "navn": navn, "company_url": company_url, "stage": "target_closed", "error": msg})
                    break

                except Exception as e:
                    msg = str(e)
                    logger.warning(f"COMPANY error | cvr={cvr} | err={msg}")
                    out_rows.append({"cvr": cvr, "navn": navn, "year_1": "", "year_2": "", "year_3": "", "year_4": "", "year_5": ""})
                    err_rows.append({"cvr": cvr, "navn": navn, "company_url": company_url, "stage": "general", "error": msg})

        except KeyboardInterrupt:
            logger.warning("KeyboardInterrupt - stopping gracefully.")
        finally:
            try:
                if validator_page:
                    await validator_page.close()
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

    # Write outputs: one CSV + error CSV
    out_df = pd.DataFrame(out_rows)
    cols = ["cvr", "navn", "year_1", "year_2", "year_3", "year_4", "year_5"]
    for c in cols:
        if c not in out_df.columns:
            out_df[c] = ""
    out_df = out_df[cols]

    out_file = outdir / "cvr_xbrl_links.csv"
    out_df.to_csv(out_file, index=False, sep=";", encoding="utf-8-sig")

    err_df = pd.DataFrame(err_rows)
    err_file = outdir / "cvr_xbrl_errors.csv"
    err_df.to_csv(err_file, index=False, sep=";", encoding="utf-8-sig")

    # Cleanup tmp folder best-effort
    try:
        if tmp_validate_dir.exists():
            for p in tmp_validate_dir.glob("*"):
                try:
                    p.unlink(missing_ok=True)
                except Exception:
                    pass
            try:
                tmp_validate_dir.rmdir()
            except Exception:
                pass
    except Exception:
        pass

    logger.info(f"RUN done | Output: {out_file} | Errors: {err_file}")
    return 0


def parse_args():
    ap = argparse.ArgumentParser()
    ap.add_argument("--input", required=True, help="CSV with columns: cvr;navn")
    ap.add_argument("--outdir", required=True, help="Output folder")
    ap.add_argument("--cdp_url", default="http://127.0.0.1:9222", help="Chrome remote debugging URL")
    ap.add_argument("--polite_sleep", type=float, default=0.7, help="Sleep seconds between companies")
    ap.add_argument("--timeout_ms", type=int, default=120_000, help="Timeout per company")
    return ap.parse_args()


if __name__ == "__main__":
    args = parse_args()
    raise SystemExit(asyncio.run(run(args)))
