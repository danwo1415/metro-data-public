"""Offline regression tests. Synthetic test fares exist only in in-memory workbooks
and temporary directories, and are NEVER used as production inputs.
"""
import hashlib
import http.client
import io
import json
import ssl
import shutil
import subprocess
import struct
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError, URLError

from openpyxl import Workbook
import update_shenzhen_fares as u

URL, MIRROR, THIRD = u.FALLBACK_XLSX
N = 150


def client_groups(context):
    # Inspect real OpenSSL ClientHello, not merely Python's configuration.
    recv, send = ssl.MemoryBIO(), ssl.MemoryBIO()
    conn = context.wrap_bio(recv, send, server_hostname="fgw.sz.gov.cn")
    try:
        conn.do_handshake()
    except ssl.SSLWantReadError:
        pass
    data = send.read()
    # TLS record (5 bytes), handshake header (4), legacy version/random (34).
    msg = data[9:]
    pos = 34
    pos += 1 + msg[pos]
    pos += 2 + int.from_bytes(msg[pos:pos + 2], "big")
    pos += 1 + msg[pos]
    pos += 2
    while pos + 4 <= len(msg):
        tag, size = struct.unpack_from("!HH", msg, pos)
        pos += 4
        if tag == 10:
            return [n[0] for n in struct.iter_unpack("!H", msg[pos + 2:pos + size])]
        pos += size
    raise AssertionError("ClientHello did not advertise supported groups")


def test_data(count=N, old=False):
    d = {"version": "test-v1", "updatedAt": "2000-01-01",
         "L": {"X": {"stations": [[f"T{i:03}", f"测试点{i:03}"] for i in range(count)]}},
         "serviceHours": {"test": "preserve"}}
    if old:
        d["fares"] = {"T000": {"T001": 3}}
    return d


def grid(count=N, missing=False, conflict=False, business=False):
    w = Workbook()
    ws = w.active
    ws.title = "商务车厢票价表" if business else "普通车厢票价表"
    stations = [f"测试点{i:03}" for i in range(count)]
    ws.append(["起点/终点"] + stations)
    for i, name in enumerate(stations):
        row = [name] + [None if i == j else 3.5 for j in range(count)]
        if missing and i in (0, 1):
            row[2 if i == 0 else 1] = None
        if conflict and i == 1:
            row[1] = 4
        ws.append(row)
    f = io.BytesIO()
    w.save(f)
    w.close()
    return f.getvalue()


def full_fares(count=N):
    return {f"T{i:03}": {f"T{j:03}": 3.5 for j in range(i + 1, count)}
            for i in range(count - 1)}


def simulate_response(body, length=None, status=200, url=URL):
    class Response(io.BytesIO):
        def geturl(self):
            return url
    r = Response(body)
    r.status = status
    r.headers = {"Content-Length": str(length if length is not None else len(body))}
    return r


class TransportTests(unittest.TestCase):
    def test_tls_profiles_verify_certificates_and_hostname(self):
        for profile in u.TLS_PROFILES:
            ctx = u.tls_context(profile)
            self.assertEqual(ctx.verify_mode, ssl.CERT_REQUIRED)
            self.assertTrue(ctx.check_hostname)
            self.assertEqual(ctx.minimum_version, ssl.TLSVersion.TLSv1_2)
            self.assertGreaterEqual(ctx.security_level, 2)
        self.assertEqual(client_groups(u.tls_context("p256")), [0x17])
        self.assertEqual(client_groups(u.tls_context("p256-tls12")), [0x17])
        self.assertEqual(u.tls_context("p256-tls12").maximum_version, ssl.TLSVersion.TLSv1_2)

    @unittest.skipUnless(shutil.which("openssl"), "openssl CLI not installed")
    def test_real_handshake_rejects_untrusted_certificate_and_wrong_hostname(self):
        with tempfile.TemporaryDirectory() as directory:
            cert, key = Path(directory) / "cert.pem", Path(directory) / "key.pem"
            subprocess.run(
                ["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
                 "-subj", "/CN=fgw.sz.gov.cn", "-addext", "subjectAltName=DNS:fgw.sz.gov.cn",
                 "-keyout", str(key), "-out", str(cert)],
                check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            server_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            server_ctx.load_cert_chain(cert, key)
            for profile in u.TLS_PROFILES:
                for trusted in (False, True):
                    with self.subTest(profile=profile, trusted=trusted):
                        ctx = u.tls_context(profile)
                        # In the test only, trust the certificate to isolate hostname rejection.
                        if trusted:
                            ctx.load_verify_locations(cafile=str(cert))
                        ci, co, si, so = (ssl.MemoryBIO() for _ in range(4))
                        client = ctx.wrap_bio(ci, co, server_hostname="www.sz.gov.cn" if trusted else "fgw.sz.gov.cn")
                        server = server_ctx.wrap_bio(si, so, server_side=True)
                        with self.assertRaises(ssl.SSLCertVerificationError):
                            for _ in range(20):
                                for conn, outgoing, incoming in ((client, co, si), (server, so, ci)):
                                    try:
                                        conn.do_handshake()
                                    except ssl.SSLWantReadError:
                                        pass
                                    outgoing_bytes = outgoing.read()
                                    if outgoing_bytes:
                                        incoming.write(outgoing_bytes)

    def test_bad_ecpoint_fallback(self):
        error = URLError(ssl.SSLError(1, "[SSL: BAD_ECPOINT] bad ecpoint"))
        with patch.object(u, "fetch_once", side_effect=[error, error, (b"x", URL)]) as get, patch.object(u.time, "sleep"):
            logs = []
            self.assertEqual(u.fetch(URL, 100, logs), (b"x", URL))
        self.assertEqual([c.args[1] for c in get.call_args_list], list(u.TLS_PROFILES))
        self.assertEqual([x["status"] for x in logs], ["error", "error", "ok"])

    def test_certificate_error_never_falls_back(self):
        with patch.object(u, "fetch_once", side_effect=URLError(ssl.SSLCertVerificationError(1, "certificate verify failed"))) as get, patch.object(u.time, "sleep"):
            with self.assertRaises(URLError):
                u.fetch(URL, 100, [])
        get.assert_called_once_with(URL, "default", 100)

    def test_reset_timeout_retry_same_profile(self):
        with patch.object(u, "fetch_once", side_effect=[ConnectionResetError(104, "reset"), TimeoutError(), (b"x", URL)]) as get, patch.object(u.time, "sleep") as sleep:
            self.assertEqual(u.fetch(URL, 100, []), (b"x", URL))
        self.assertEqual([c.args[1] for c in get.call_args_list], ["default"] * 3)
        self.assertEqual([c.args[0] for c in sleep.call_args_list], [1, 2])

    def test_http_retryable_not_404(self):
        for code, calls in ((503, 3), (429, 3), (404, 1)):
            with self.subTest(code=code), patch.object(u, "fetch_once", side_effect=HTTPError(URL, code, "HTTP error", {}, None)) as get, patch.object(u.time, "sleep"):
                with self.assertRaises(HTTPError):
                    u.fetch(URL, 100, [])
                self.assertEqual(get.call_count, calls)

    def test_untrusted_urls(self):
        for url in ("http://fgw.sz.gov.cn/x", "https://fgw.sz.gov.cn.evil.example/x",
                    "https://evil.example/x", "https://user@fgw.sz.gov.cn/x",
                    "https://fgw.sz.gov.cn:444/x",
                    "https://fgw.sz.gov.cn/attachment/1/1723/1723435/12853584.xlsx"):
            with self.subTest(url=url), self.assertRaises(u.IntegrityError):
                u.checked_url(url)
        with self.assertRaises(u.IntegrityError):
            u.OfficialRedirect().redirect_request(None, None, 302, "", {}, "http://fgw.sz.gov.cn/x")

    def test_discovery_only_ordinary_and_official(self):
        page = ('<a href="/a.xlsx">普通车厢票价表.xlsx</a>'
                '<a href="/b.xlsx">商务车厢票价表.xlsx</a>'
                '<a href="/c.xlsx">其他文件</a>'
                '<a href="http://fgw.sz.gov.cn/d.xlsx">普通车厢票价表.xlsx</a>'
                '<a href="https://evil.example/e.xlsx">普通车厢票价表.xlsx</a>').encode()
        with patch.object(u, "fetch", side_effect=[(page, notice) for notice in u.NOTICE_PAGES]):
            urls = u.discover_xlsx([])
        self.assertEqual(urls, ["https://fgw.sz.gov.cn/a.xlsx", "https://www.sz.gov.cn/a.xlsx", URL, MIRROR, THIRD])

    def test_discovery_failure_uses_verified_mirrors(self):
        with patch.object(u, "fetch", side_effect=TimeoutError()):
            self.assertEqual(u.discover_xlsx([]), u.FALLBACK_XLSX)

    def test_response_content_length_and_limit(self):
        for body, length, limit, exc in (
                (b"abc", 4, 100, http.client.IncompleteRead),
                (b"abc", 3, 2, u.IntegrityError)):
            with self.subTest(body=body, length=length), patch.object(u, "build_opener") as make:
                make.return_value.open.return_value = simulate_response(body, length)
                with self.assertRaises(exc):
                    u.fetch_once(URL, "default", limit)


class WorkbookTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.lookup, _ = u.build_lookup(test_data())
        cls.valid = grid()

    def test_complete_workbook(self):
        fares, info = u.parse_workbook(self.valid, self.lookup)
        self.assertEqual(fares, full_fares())
        self.assertEqual(info["selectedMode"], "matrix")
        stats = u.validate_fares(fares, test_data())
        self.assertEqual(stats["pairs"], N * (N - 1) // 2)

    def test_long_form_over_2000_rows(self):
        workbook = Workbook()
        ws = workbook.active
        ws.title = "普通车厢票价表"
        ws.append(["起点", "终点", "票价"])
        for i in range(N):
            for j in range(i + 1, N):
                ws.append([f"测试点{i:03}", f"测试点{j:03}", 3.5])
        buf = io.BytesIO()
        workbook.save(buf)
        workbook.close()
        fares, report = u.parse_workbook(buf.getvalue(), self.lookup)
        self.assertEqual(report["selectedMode"], "long-form")
        self.assertEqual(fares, full_fares())

    def test_html_and_truncated_zip(self):
        for payload in (b"<html>error</html>", self.valid[:-100]):
            with self.assertRaises((u.IntegrityError, zipfile.BadZipFile)):
                u.validate_xlsx(payload)

    def test_non_workbook_zip(self):
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as z:
            z.writestr("not.xlsx", "no")
        with self.assertRaises(u.IntegrityError):
            u.validate_xlsx(buf.getvalue())

    def test_crc_detects_corruption(self):
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_STORED) as z:
            for n in ("[Content_Types].xml", "_rels/.rels", "xl/workbook.xml", "xl/worksheets/sheet1.xml"):
                z.writestr(n, b"UNIQUEPAYLOAD123")
        broken = buf.getvalue().replace(b"UNIQUEPAYLOAD123", b"CORRUPTPAYLOAD12", 1)
        with self.assertRaises((u.IntegrityError, zipfile.BadZipFile)):
            u.validate_xlsx(broken)

    def test_conflicting_fares(self):
        with self.assertRaisesRegex(u.IntegrityError, "Conflicting fare"):
            u.parse_workbook(grid(conflict=True), self.lookup)

    def test_missing_pair(self):
        fares, _ = u.parse_workbook(grid(missing=True), self.lookup)
        with self.assertRaisesRegex(u.IntegrityError, "coverage incomplete"):
            u.validate_fares(fares, test_data())

    def test_missing_station(self):
        with self.assertRaises(u.IntegrityError):
            u.validate_fares(full_fares(N - 1), test_data())

    def test_unknown_pair_and_old_pair_loss(self):
        fares = full_fares()
        fares["T000"]["UNKNOWN"] = 3
        with self.assertRaises(u.IntegrityError):
            u.validate_fares(fares, test_data())
        d = test_data(old=True)
        d["fares"]["T000"]["LEGACY"] = 4
        with self.assertRaisesRegex(u.IntegrityError, '"missingPreviousPairs": 1'):
            u.validate_fares(full_fares(), d)

    def test_business_sheet_rejected(self):
        fares, info = u.parse_workbook(grid(business=True), self.lookup)
        self.assertFalse(fares)
        self.assertEqual(info["sheets"][0]["skipped"], "business-class")

    def test_strict_number_and_station(self):
        for val in ("fare 5", "-3", "=3", "3-4", True, float("inf"), float("nan"), 0):
            self.assertIsNone(u.number(val))
        self.assertEqual(u.number("3.5 元"), 3.5)
        self.assertIsNone(u.map_station("测试点000额外字符", self.lookup))


class UpdateTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        path = Path(self.dir.name)
        self.data = path / "shenzhen-data.json"
        self.version = path / "shenzhen-version.json"
        self.report = path / "shenzhen-fares-report.json"
        self.data.write_bytes(u.json_bytes(test_data(old=True)))
        self.version.write_bytes(u.json_bytes({"version": "test-v1", "dataUrl": "existing"}))
        self.before = (self.data.read_bytes(), self.version.read_bytes())
        self.addCleanup(patch.stopall)
        patch.multiple(u, DATA_FILE=self.data, VERSION_FILE=self.version, REPORT_FILE=self.report).start()
        patch.object(u, "discover_xlsx", return_value=[URL, MIRROR]).start()

    def assert_preserved(self):
        self.assertEqual((self.data.read_bytes(), self.version.read_bytes()), self.before)

    def test_total_failure_keeps_data_and_version(self):
        with patch.object(u, "fetch", side_effect=TimeoutError("offline")):
            self.assertNotEqual(u.run(), 0)
        self.assert_preserved()
        self.assertEqual(json.loads(self.report.read_text())["status"], "failed")

    def test_corrupt_first_mirror_valid_second_dry_run(self):
        content = WorkbookTests.valid if hasattr(WorkbookTests, "valid") else grid()
        with patch.object(u, "fetch", side_effect=[(b"<html>bad</html>", URL), (content, MIRROR)]):
            self.assertEqual(u.run(dry_run=True), 0)
        self.assert_preserved()
        r = json.loads(self.report.read_text())
        self.assertEqual(r["status"], "validated-dry-run")
        self.assertEqual(r["sourceUrl"], MIRROR)
        self.assertEqual(r["workbookSha256"], hashlib.sha256(content).hexdigest())

    def test_validation_failure_keeps_old_data(self):
        bad = grid(missing=True)
        with patch.object(u, "fetch", return_value=(bad, URL)):
            self.assertNotEqual(u.run(), 0)
        self.assert_preserved()

    def test_success_preserves_non_fare_fields_and_syncs_versions(self):
        content = WorkbookTests.valid if hasattr(WorkbookTests, "valid") else grid()
        with patch.object(u, "fetch", return_value=(content, URL)):
            self.assertEqual(u.run(), 0)
            first = (self.data.read_bytes(), self.version.read_bytes())
            self.assertEqual(u.run(), 0)
            self.assertEqual(first, (self.data.read_bytes(), self.version.read_bytes()))
        data, version = json.loads(first[0]), json.loads(first[1])
        self.assertEqual(data["serviceHours"], {"test": "preserve"})
        self.assertEqual(data["fares"], full_fares())
        self.assertEqual(data["version"], version["version"])
        self.assertEqual(version["dataUrl"], "existing")
        self.assertEqual(json.loads(self.report.read_text())["status"], "unchanged")

    def test_second_replace_failure_rolls_back_first(self):
        replace = u.os.replace
        def injected(src, dest):
            if dest == self.version:
                raise OSError("simulated manifest write failure")
            return replace(src, dest)
        with patch.object(u.os, "replace", side_effect=injected):
            with self.assertRaises(OSError):
                u.publish(test_data(), {"version": "test-v2"})
        self.assert_preserved()


if __name__ == "__main__":
    unittest.main()
