#!/usr/bin/env python3
"""Download and parse Shenzhen's official ordinary-class metro fare matrix.

The source is the Shenzhen Development and Reform Commission's 2026 fare-table
workbook. The script discovers the attachment from official notice pages, maps
station names to the stable codes in shenzhen-data.json, validates coverage,
and stages both JSON files before replacing either. The workflow publishes only
a validated, successful update.
"""
from __future__ import annotations

import argparse
import hashlib
import http.client
import io
import json
import math
import os
import re
import ssl
import sys
import tempfile
import time
import zipfile
import unicodedata
from datetime import datetime, timezone, timedelta
from html.parser import HTMLParser
from pathlib import Path
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import urljoin, urlsplit
from urllib.request import HTTPRedirectHandler, HTTPSHandler, Request, build_opener

from openpyxl import load_workbook

DATA_FILE = Path("shenzhen-data.json")
VERSION_FILE = Path("shenzhen-version.json")
REPORT_FILE = Path("shenzhen-fares-report.json")
TZ = timezone(timedelta(hours=8))
HEADERS = {
    "User-Agent": "Mozilla/5.0 (compatible; MetroRoutePlanner/1.0; +https://github.com/danwo1415/metro-data-public)",
    "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.7",
}
NOTICE_PAGES = [
    "https://fgw.sz.gov.cn/gkmlpt/content/12/12853/post_12853584.html",
    "https://www.sz.gov.cn/szzt2010/zdlyzl/sfxx/bz/fw/content/post_12853619.html",
    "https://fgw.sz.gov.cn/szsfzhggwyhgkml/szsfzhggwyhgkml/qt/tzgg/content/post_12853473.html",
]
# Ordinary-class attachment 1, verified on the three official notice pages.
# Do not add an attachment unless its class and notice have been verified.
FALLBACK_XLSX = [
    "https://fgw.sz.gov.cn/attachment/1/1723/1723434/12853584.xlsx",
    "https://www.sz.gov.cn/attachment/1/1723/1723434/12853619.xlsx",
    "https://fgw.sz.gov.cn/attachment/1/1723/1723434/12853473.xlsx",
]


def norm(value: Any) -> str:
    text = unicodedata.normalize("NFKC", str(value or "")).lower().strip()
    text = re.sub(r"[（(].*?[）)]", "", text)
    text = text.replace("地铁", "").replace("地鐵", "").replace("metro", "")
    text = re.sub(r"station$", "", text)
    text = re.sub(r"站$", "", text)
    return re.sub(r"[^a-z0-9\u3400-\u9fff]", "", text)


def number(value: Any) -> float | None:
    """Accept only a complete positive numeric cell, not arbitrary text or formulas."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        v = float(value)
    else:
        m = re.fullmatch(r"\d+(?:\.\d+)?(?:\s*元)?", str(value).strip())
        if not m:
            return None
        v = float(m.group().removesuffix("元").strip())
    return v if math.isfinite(v) and 0 < v < 100 else None


def build_lookup(data: dict[str, Any]) -> tuple[dict[str, str], dict[str, list[str]]]:
    lookup: dict[str, str] = {}
    collisions: dict[str, list[str]] = {}
    all_names: dict[str, set[str]] = {}
    for line in data["L"].values():
        for code, trad in line["stations"]:
            names = {
                trad,
                data.get("simplified", {}).get(code, ""),
                data.get("english", {}).get(code, ""),
            }
            for name in names:
                key = norm(name)
                if key:
                    all_names.setdefault(key, set()).add(code)
    for key, codes in all_names.items():
        if len(codes) == 1:
            lookup[key] = next(iter(codes))
        else:
            collisions[key] = sorted(codes)
    return lookup, collisions


def map_station(value: Any, lookup: dict[str, str]) -> str | None:
    key = norm(value)
    if not key:
        return None
    if key in lookup:
        return lookup[key]
    # Official workbooks occasionally append a line number or "枢纽" marker.
    variants = [
        re.sub(r"(?:\d+号线|\d+號綫|线|綫|枢纽|樞紐)$", "", key),
        key.replace("深圳北", "深圳北站"),
    ]
    for item in variants:
        if item in lookup:
            return lookup[item]
    # Do not guess station names from partial containment: a wrong match is a wrong fare.
    return None


OFFICIAL_HOSTS = {"fgw.sz.gov.cn", "www.sz.gov.cn"}
MAX_NOTICE_BYTES = 2 * 1024 * 1024
MAX_WORKBOOK_BYTES = 40 * 1024 * 1024
MAX_EXPANDED_BYTES = 150 * 1024 * 1024
RETRYABLE_HTTP = {408, 425, 429, 500, 502, 503, 504}
TLS_PROFILES = ("default", "p256", "p256-tls12")


class IntegrityError(RuntimeError):
    pass


def checked_url(url: str) -> str:
    parts = urlsplit(url)
    if (parts.scheme != "https" or parts.hostname not in OFFICIAL_HOSTS
            or parts.username is not None or parts.password is not None
            or parts.port not in (None, 443)):
        raise IntegrityError(f"Untrusted source or redirect: {url}")
    if "/1723435/" in parts.path:
        raise IntegrityError(f"Known business-class attachment: {url}")
    return url


class OfficialRedirect(HTTPRedirectHandler):
    max_redirections = 4

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        checked_url(newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def tls_context(profile: str) -> ssl.SSLContext:
    if profile not in TLS_PROFILES:
        raise ValueError("Unknown TLS profile")
    context = ssl.create_default_context()
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    # Restrict key exchange groups ONLY on BAD_ECPOINT. Keep default strong
    # ciphers, public CA validation, and hostname verification in every profile.
    if profile != "default":
        context.set_ecdh_curve("prime256v1")
    if profile == "p256-tls12":
        context.maximum_version = ssl.TLSVersion.TLSv1_2
    return context


def fetch_once(url: str, profile: str, limit: int) -> tuple[bytes, str]:
    checked_url(url)
    opener = build_opener(OfficialRedirect(), HTTPSHandler(context=tls_context(profile)))
    request = Request(url, headers={**HEADERS, "Accept-Encoding": "identity"})
    start = time.monotonic()
    with opener.open(request, timeout=15) as response:
        final_url = checked_url(response.geturl())
        if response.status != 200:
            raise IntegrityError(f"Unexpected HTTP {response.status}")
        if response.headers.get("Content-Encoding", "identity").lower() != "identity":
            raise IntegrityError("Unexpected encoded response")
        length = response.headers.get("Content-Length")
        declared = int(length) if length is not None else None
        if declared is not None and not 0 < declared <= limit:
            raise IntegrityError(f"Invalid Content-Length: {declared}")
        output = bytearray()
        while True:
            if time.monotonic() - start > 45:
                raise TimeoutError("Download exceeded time budget")
            chunk = response.read(min(65536, limit - len(output) + 1))
            if not chunk:
                break
            output.extend(chunk)
            if len(output) > limit:
                raise IntegrityError("Response exceeds configured size limit")
        if declared is not None and declared != len(output):
            raise http.client.IncompleteRead(bytes(output), declared - len(output))
        if not output:
            raise IntegrityError("Empty response")
        return bytes(output), final_url


def fetch(url: str, limit: int, attempts: list[dict[str, Any]]) -> tuple[bytes, str]:
    """Three bounded attempts per URL; only BAD_ECPOINT switches TLS profile."""
    checked_url(url)
    profile_index = 0
    for attempt in range(1, 4):
        profile = TLS_PROFILES[profile_index]
        item = {"url": url, "attempt": attempt, "tlsProfile": profile}
        attempts.append(item)
        try:
            content, final_url = fetch_once(url, profile, limit)
            item.update(status="ok", bytes=len(content), finalUrl=final_url)
            return content, final_url
        except (HTTPError, URLError, OSError, http.client.HTTPException, IntegrityError, ValueError) as exc:
            item.update(status="error", error=str(exc))
            reason = exc.reason if isinstance(exc, URLError) else exc
            if isinstance(reason, ssl.SSLCertVerificationError):
                raise  # Never retry a bad certificate with a different TLS profile.
            if isinstance(reason, ssl.SSLError):
                if "BAD_ECPOINT" not in str(reason).upper() or profile_index == len(TLS_PROFILES) - 1:
                    raise
                profile_index += 1
            elif isinstance(exc, HTTPError):
                if exc.code not in RETRYABLE_HTTP:
                    raise
            elif not isinstance(reason, (TimeoutError, ConnectionError, OSError, http.client.HTTPException)):
                raise
            if attempt == 3:
                raise
            time.sleep(2 ** (attempt - 1))
    raise AssertionError("unreachable")


class NoticeLinks(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.links = []
        self.href = None
        self.label = []

    def handle_starttag(self, tag, attrs):
        if tag == "a":
            self.href = dict(attrs).get("href")
            self.label = []

    def handle_data(self, data):
        if self.href:
            self.label.append(data)

    def handle_endtag(self, tag):
        if tag == "a" and self.href:
            self.links.append((self.href, "".join(self.label)))
            self.href = None


def discover_xlsx(attempts: list[dict[str, Any]]) -> list[str]:
    urls = []
    for page in NOTICE_PAGES:
        try:
            content, final = fetch(page, MAX_NOTICE_BYTES, attempts)
            parser = NoticeLinks()
            # Both official notices publish UTF-8; non-decodable pages fail closed.
            parser.feed(content.decode("utf-8-sig"))
            for href, label in parser.links:
                url = urljoin(final, href)
                label = unicodedata.normalize("NFKC", label)
                if ("普通" in label and ("票价" in label or "票價" in label)
                        and "商务" not in label and "商務" not in label
                        and urlsplit(url).path.lower().endswith(".xlsx")):
                    try:
                        urls.append(checked_url(url))
                    except IntegrityError as exc:
                        attempts.append({"url": url, "status": "rejected", "error": str(exc)})
        except Exception as exc:
            attempts.append({"url": page, "status": "discovery_failed", "error": str(exc)})
    return list(dict.fromkeys(urls + FALLBACK_XLSX))


def validate_xlsx(content: bytes) -> None:
    if not 0 < len(content) <= MAX_WORKBOOK_BYTES or not content.startswith(b"PK\x03\x04"):
        raise IntegrityError("Not an XLSX ZIP payload")
    with zipfile.ZipFile(io.BytesIO(content)) as z:
        members = z.infolist()
        names = [m.filename for m in members]
        if len(members) > 2000 or len(set(names)) != len(names):
            raise IntegrityError("Unexpected ZIP entry count or duplicate names")
        if sum(m.file_size for m in members) > MAX_EXPANDED_BYTES:
            raise IntegrityError("XLSX exceeds expanded size limit")
        if any(m.flag_bits & 1 for m in members):
            raise IntegrityError("Encrypted XLSX entry")
        if not {"[Content_Types].xml", "_rels/.rels", "xl/workbook.xml"} <= set(names):
            raise IntegrityError("Missing required XLSX entries")
        if not any(n.startswith("xl/worksheets/sheet") and n.endswith(".xml") for n in names):
            raise IntegrityError("No worksheet XML")
        # Check CRC for every entry before openpyxl consumes the workbook.
        bad = z.testzip()
        if bad is not None:
            raise IntegrityError(f"ZIP CRC check failed: {bad}")


def add_fare(fares, a, b, value):
    x, y = sorted((a, b))
    row = fares.setdefault(x, {})
    v = int(value) if value.is_integer() else value
    if y in row and row[y] != v:
        raise IntegrityError(f"Conflicting fare for {x}/{y}")
    row[y] = v


def parse_long_form(ws: Any, lookup: dict[str, str]) -> tuple[dict[str, dict[str, float]], dict[str, Any]]:
    fares: dict[str, dict[str, float]] = {}
    best = {"pairs": 0, "headerRow": None}
    max_r = min(ws.max_row, 200000)
    max_c = min(ws.max_column, 30)
    for r in range(1, min(max_r, 80) + 1):
        headers = [norm(ws.cell(r, c).value) for c in range(1, max_c + 1)]
        origin_col = next((i + 1 for i, h in enumerate(headers) if h in {"起点", "起點", "出发站", "出發站", "origin"}), None)
        dest_col = next((i + 1 for i, h in enumerate(headers) if h in {"终点", "終點", "到达站", "到達站", "destination"}), None)
        fare_col = next((i + 1 for i, h in enumerate(headers) if "票价" in h or "票價" in h or h == "fare"), None)
        if not (origin_col and dest_col and fare_col):
            continue
        temp: dict[str, dict[str, float]] = {}
        pairs = 0
        for rr in range(r + 1, max_r + 1):
            a = map_station(ws.cell(rr, origin_col).value, lookup)
            b = map_station(ws.cell(rr, dest_col).value, lookup)
            v = number(ws.cell(rr, fare_col).value)
            if not (a and b and v is not None) or a == b:
                continue
            add_fare(temp, a, b, v)
            pairs += 1
        unique_pairs = sum(len(row) for row in temp.values())
        if unique_pairs > best["pairs"]:
            fares, best = temp, {"pairs": unique_pairs, "headerRow": r}
    return fares, best


def parse_matrix(ws: Any, lookup: dict[str, str]) -> tuple[dict[str, dict[str, float]], dict[str, Any]]:
    max_r, max_c = min(ws.max_row, 700), min(ws.max_column, 700)
    row_candidates: list[tuple[int, dict[int, str]]] = []
    for r in range(1, min(max_r, 60) + 1):
        mapped = {c: code for c in range(1, max_c + 1) if (code := map_station(ws.cell(r, c).value, lookup))}
        if len(set(mapped.values())) >= 20:
            row_candidates.append((r, mapped))
    col_candidates: list[tuple[int, dict[int, str]]] = []
    for c in range(1, min(max_c, 60) + 1):
        mapped = {r: code for r in range(1, max_r + 1) if (code := map_station(ws.cell(r, c).value, lookup))}
        if len(set(mapped.values())) >= 20:
            col_candidates.append((c, mapped))
    row_candidates.sort(key=lambda x: len(set(x[1].values())), reverse=True)
    col_candidates.sort(key=lambda x: len(set(x[1].values())), reverse=True)

    best_fares: dict[str, dict[str, float]] = {}
    best_info: dict[str, Any] = {"pairs": 0}
    for header_row, columns in row_candidates[:1]:
        for header_col, rows in col_candidates[:1]:
            temp: dict[str, dict[str, float]] = {}
            pairs = 0
            mapped_codes: set[str] = set()
            for rr, a in rows.items():
                if rr <= header_row:
                    continue
                for cc, b in columns.items():
                    if cc <= header_col or a == b:
                        continue
                    v = number(ws.cell(rr, cc).value)
                    if v is None:
                        continue
                    add_fare(temp, a, b, v)
                    pairs += 1
                    mapped_codes.update((a, b))
            unique_pairs = sum(len(v) for v in temp.values())
            if unique_pairs > best_info.get("pairs", 0):
                best_fares = temp
                best_info = {
                    "pairs": unique_pairs,
                    "rawNumericCells": pairs,
                    "stations": len(mapped_codes),
                    "headerRow": header_row,
                    "headerColumn": header_col,
                    "columnHeaders": len(columns),
                    "rowHeaders": len(rows),
                }
    return best_fares, best_info


def parse_workbook(content: bytes, lookup: dict[str, str]) -> tuple[dict[str, dict[str, float]], dict[str, Any]]:
    validate_xlsx(content)
    wb = load_workbook(io.BytesIO(content), data_only=True, read_only=False, keep_links=False)
    best_fares: dict[str, dict[str, float]] = {}
    report: dict[str, Any] = {"sheets": []}
    try:
        for ws in wb.worksheets:
            if ws.max_row > 200000 or ws.max_column > 700:
                raise IntegrityError(f"Unexpected worksheet dimensions: {ws.title}")
            # Reject business-class tabs and headers even at a verified attachment URL.
            heading = " ".join([ws.title] + [
                str(ws.cell(r, c).value or "") for r in range(1, min(ws.max_row, 5) + 1)
                for c in range(1, min(ws.max_column, 5) + 1)
            ])
            if any(marker in heading.lower() for marker in ("商务", "商務", "business class", "business-class")):
                report["sheets"].append({"sheet": ws.title, "skipped": "business-class"})
                continue
            matrix, matrix_info = parse_matrix(ws, lookup)
            long_form, long_info = parse_long_form(ws, lookup)
            chosen, info, mode = (matrix, matrix_info, "matrix") if matrix_info["pairs"] >= long_info["pairs"] else (long_form, long_info, "long-form")
            sheet_report = {"sheet": ws.title, "rows": ws.max_row, "columns": ws.max_column, "mode": mode, **info}
            report["sheets"].append(sheet_report)
            if chosen and len_pairs(chosen) == len_pairs(best_fares) and canonical(chosen) != canonical(best_fares):
                raise IntegrityError("Multiple equally complete worksheets disagree")
            if len_pairs(chosen) > len_pairs(best_fares):
                best_fares = chosen
                report.update(selectedSheet=ws.title, selectedMode=mode, selectedInfo=info)
    finally:
        wb.close()
    return best_fares, report


def len_pairs(fares):
    return sum(len(row) for row in fares.values())


def canonical(fares: dict[str, dict[str, float]]) -> str:
    return json.dumps(fares, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def validate_fares(fares, data) -> dict[str, Any]:
    known = {code for line in data["L"].values() for code, _ in line["stations"]}
    codes = set()
    pairs = set()
    for a, row in fares.items():
        for b, price in row.items():
            if a not in known or b not in known or a >= b or number(price) is None:
                raise IntegrityError(f"Invalid station pair or fare: {a}/{b}")
            codes.update((a, b))
            pairs.add((a, b))
    expected = len(codes) * (len(codes) - 1) // 2
    old_pairs = {(min(a, b), max(a, b)) for a, row in (data.get("fares") or {}).items() for b in row if a != b}
    missing_old = old_pairs - pairs
    stats = {
        "stations": len(codes), "knownStations": len(known),
        "missingStations": sorted(known - codes), "pairs": len(pairs),
        "expectedPairs": expected, "previousPairs": len(old_pairs),
        "missingPreviousPairs": len(missing_old),
    }
    if (len(codes) != len(known) or len(codes) < 150
            or len(pairs) < 10000 or len(pairs) != expected or missing_old):
        raise IntegrityError(f"Fare coverage incomplete: {json.dumps(stats, ensure_ascii=False)}")
    return stats


def json_bytes(obj) -> bytes:
    return (json.dumps(obj, ensure_ascii=False, indent=2) + "\n").encode("utf-8")


def stage(path: Path, content: bytes) -> Path:
    with tempfile.NamedTemporaryFile(dir=path.parent, prefix=path.name + ".", delete=False) as f:
        tmp = Path(f.name)
        try:
            f.write(content)
            f.flush()
            os.fsync(f.fileno())
        except BaseException:
            tmp.unlink(missing_ok=True)
            raise
    return tmp


def atomic_write(path: Path, content: bytes) -> None:
    tmp = stage(path, content)
    try:
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def publish(data, manifest) -> None:
    # Stage BOTH outputs and a rollback copy before replacing either one.
    # A hard kill between replacements is not a two-file transaction; CI never
    # commits an unsuccessful job, and the shared concurrency group serializes writers.
    temps = []
    try:
        for path, content in ((DATA_FILE, json_bytes(data)),
                              (VERSION_FILE, json_bytes(manifest)),
                              (DATA_FILE, DATA_FILE.read_bytes())):
            temps.append(stage(path, content))
        os.replace(temps[0], DATA_FILE)
        try:
            os.replace(temps[1], VERSION_FILE)
        except BaseException:
            os.replace(temps[2], DATA_FILE)
            raise
    finally:
        for tmp in temps:
            tmp.unlink(missing_ok=True)


def run(dry_run: bool = False) -> int:
    report = {"status": "failed", "dryRun": dry_run, "openssl": ssl.OPENSSL_VERSION,
              "attempts": [], "candidates": []}
    exit_code = 3
    try:
        data = json.loads(DATA_FILE.read_text(encoding="utf-8"))
        manifest = json.loads(VERSION_FILE.read_text(encoding="utf-8"))
        if data.get("version") != manifest.get("version"):
            raise IntegrityError("Existing data and manifest versions differ")
        lookup, collisions = build_lookup(data)
        report["lookupCollisions"] = collisions
        report["previousVersion"] = data.get("version")
        report["previousPairs"] = sum(len(row) for row in (data.get("fares") or {}).values())
        print("[1/4] Discovering official ordinary-class fare workbook...", flush=True)
        for url in discover_xlsx(report["attempts"]):
            candidate = {"requestedUrl": url}
            report["candidates"].append(candidate)
            try:
                content, source_url = fetch(url, MAX_WORKBOOK_BYTES, report["attempts"])
                candidate.update(sourceUrl=source_url, downloadBytes=len(content),
                                 workbookSha256=hashlib.sha256(content).hexdigest())
                print("[2/4] Parsing and validating official fare matrix...", flush=True)
                fares, parse_report = parse_workbook(content, lookup)
                candidate.update(parse_report)
                stats = validate_fares(fares, data)
                candidate.update(stats, status="validated")
            except Exception as exc:
                candidate.update(status="rejected", error=str(exc))
                print(f"Rejected {url}: {exc}", file=sys.stderr, flush=True)
                continue
            report.update(sourceUrl=source_url, workbookSha256=candidate["workbookSha256"],
                          downloadBytes=len(content), **stats)
            break
        else:
            raise IntegrityError("All official fare candidates failed; existing data retained")
        print(f"[3/4] Validated: stations={stats['stations']} pairs={stats['pairs']}", flush=True)
        if canonical(data.get("fares") or {}) == canonical(fares):
            report.update(status="unchanged")
            exit_code = 0
        else:
            now = datetime.now(TZ)
            digest = hashlib.sha256(canonical(fares).encode("utf-8")).hexdigest()[:10]
            version_family = str(data["version"]).split("-sz-data-", 1)[0]
            version = f"{version_family}-sz-data-{now:%Y%m%d%H%M}-{digest}"
            # Maintain all non-fare fields, including service hours and topology.
            data.update(fares=fares, version=version, updatedAt=now.date().isoformat(),
                        fareMetadata={
                            "type": "ordinary-class", "currency": "CNY",
                            "source": "Shenzhen Development and Reform Commission official network fare workbook",
                            "sourceUrl": source_url, "workbookSha256": candidate["workbookSha256"],
                            "updatedAt": now.isoformat(), "stations": stats["stations"], "pairs": stats["pairs"],
                        })
            manifest.update(version=version, updatedAt=now.date().isoformat())
            report.update(status="validated-dry-run" if dry_run else "updated", proposedVersion=version)
            # Report must be writable before any production data changes.
            atomic_write(REPORT_FILE, json_bytes(report))
            if not dry_run:
                publish(data, manifest)
            exit_code = 0
    except Exception as exc:
        report.update(status="failed", error=str(exc))
        print(f"ERROR: {exc}", file=sys.stderr, flush=True)
    # Successful updates already have a report; failures and unchanged runs get one here.
    if report["status"] not in {"updated", "validated-dry-run"}:
        atomic_write(REPORT_FILE, json_bytes(report))
    print(f"[4/4] {report['status']}", flush=True)
    return exit_code


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--dry-run", action="store_true", help="Validate without modifying either data file")
    return run(parser.parse_args().dry_run)


if __name__ == "__main__":
    raise SystemExit(main())
