"""人工CSVと模擬APIで、期間・解析・履歴・再実行の回帰を確認する。

EDINET_TEST_HOSTを指定した場合のみ、専用スキーマを作成してDB試験も行う。
実EDINET APIへの取得試験やWindows画面の受入試験ではない。
"""
import csv
import io
import json
import os
from pathlib import Path
import queue
import sys
import tempfile
import threading
import unittest
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import Mock, patch
import zipfile

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import edinet_core as app


HEADERS = ["要素ID", "項目名", "コンテキストID", "相対年度", "連結・個別", "期間・時点", "ユニットID", "単位", "値"]
ROWS = [
    ["jppfs_cor:NetSales", "売上高", "CurrentYearDuration", "当期", "連結", "期間", "JPY", "円", "123456789012345678.25"],
    ["jppfs_cor:Assets", "資産合計", "CurrentYearInstant", "当期", "連結", "時点", "JPY", "円", "3000"],
]


def csv_bytes(rows=None):
    text = io.StringIO(newline="")
    writer = csv.writer(text, delimiter="\t")
    writer.writerow(HEADERS)
    writer.writerows(ROWS if rows is None else rows)
    return text.getvalue().encode("utf-16")


def zip_bytes():
    result = io.BytesIO()
    with zipfile.ZipFile(result, "w") as z:
        z.writestr("XBRL_TO_CSV/report.csv", csv_bytes())
    return result.getvalue()


def doc(doc_id="S1000001", code="E00942", fiscal="2025-03-31", **kwargs):
    result = dict(docID=doc_id, edinetCode=code, filerName="テスト会社", docTypeCode="120",
                  periodStart="2024-04-01", periodEnd=fiscal, submitDateTime="2025-06-20 09:00",
                  csvFlag="1", legalStatus="1", withdrawalStatus="0", disclosureStatus="0")
    result.update(kwargs)
    return result


def api_data(documents):
    return {"metadata": {"status": "200", "resultset": {"count": len(documents)}}, "results": documents}


class PeriodTests(unittest.TestCase):
    def test_submission_and_inclusive_fiscal_boundaries(self):
        p = app.resolve_period("submission", "2024-06-01", "2024-06-30", date(2026, 10, 6))
        self.assertEqual((p.search_start, p.search_end), (date(2024, 6, 1), date(2024, 6, 30)))
        p = app.resolve_period("fiscal", "2020-03-31", "2025-03-31", date(2026, 10, 6))
        self.assertEqual(p.search_end, date(2026, 10, 6))
        for value in ["2020-03-31", "2025-03-31"]:
            self.assertTrue(p.accepts(doc(fiscal=value)))
        for value in ["2020-03-30", "2025-04-01", None, "bad-date"]:
            self.assertFalse(p.accepts(doc(fiscal=value)))

    def test_single_fiscal_day_and_delayed_submission(self):
        p = app.resolve_period("fiscal", "2025-03-31", "2025-03-31", date(2026, 10, 6))
        self.assertTrue(p.accepts(doc(submitDateTime="2026-09-01 12:00")))
        self.assertFalse(p.accepts(doc(fiscal="2024-03-31")))

    def test_available_mode_and_leap_year(self):
        p = app.resolve_period("available", "invalid", "invalid", date(2024, 2, 29))
        self.assertEqual(p.search_start, date(2014, 2, 28))

    def test_validation(self):
        for mode, start, end in [("submission", "2025-02-30", "2025-03-01"),
                                  ("fiscal", "2025-04-01", "2025-03-01"),
                                  ("submission", "2020-01-01", "2027-01-01"),
                                  ("submission", "2010-01-01", "2020-01-01"),
                                  ("invalid", "2020-01-01", "2020-01-01")]:
            with self.subTest(mode=mode, start=start), self.assertRaises(ValueError):
                app.resolve_period(mode, start, end, date(2026, 10, 6))

    def test_old_fiscal_date_uses_available_submission_window(self):
        p = app.resolve_period("fiscal", "2010-03-31", "2015-03-31", date(2026, 10, 6))
        self.assertEqual(p.search_start, date(2016, 10, 6))

    def test_mapping_signature_changes_and_is_order_independent(self):
        self.assertEqual(app.import_signature("mapped", {"a", "b"}), app.import_signature("mapped", {"b", "a"}))
        self.assertNotEqual(app.import_signature("mapped", {"a"}), app.import_signature("mapped", {"b"}))
        with self.assertRaises(ValueError):
            app.import_signature("mapped", set())


class FilesAndHistoryTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.path = Path(self.temp.name)

    def tearDown(self):
        self.temp.cleanup()

    def test_utf16_precision_and_text(self):
        p = self.path / "facts.csv"
        rows = ROWS + [["custom:Text", "説明", "ctx", "当期", "その他", "期間", "", "", "説明" * 100000]]
        p.write_bytes(csv_bytes(rows))
        facts = list(app.iter_edinet_facts(p))
        self.assertEqual(str(facts[0]["value_numeric"]), "123456789012345678.25")
        self.assertIsNone(facts[2]["value_numeric"])
        self.assertEqual(len(facts[2]["value_text"]), 200000)

    def test_bad_header_is_error(self):
        p = self.path / "bad.csv"
        p.write_text("bad\tvalue\n1\t2", encoding="utf-8")
        with self.assertRaises(ValueError):
            list(app.iter_edinet_facts(p))

    def test_zip_extraction_and_missing_files(self):
        dest = self.path / "csv"
        self.assertEqual(app.extract_csv_zip(zip_bytes(), dest), 1)
        h = app.HistoryDB(self.path / "history.db")
        try:
            h.mark("S1", "E1", "company", "2025-06-01", "120", "complete", str(dest), 1, True)
            self.assertTrue(h.is_complete("S1", True, False))
            next(dest.rglob("*.csv")).unlink()
            self.assertFalse(h.is_complete("S1", True, False))
        finally:
            h.close()

    def test_duplicate_zip_names_and_non_csv_zip(self):
        result = io.BytesIO()
        with zipfile.ZipFile(result, "w") as z:
            z.writestr("a?.csv", csv_bytes())
            z.writestr("a*.csv", csv_bytes())
        with self.assertRaises(ValueError):
            app.extract_csv_zip(result.getvalue(), self.path)
        result = io.BytesIO()
        with zipfile.ZipFile(result, "w") as z:
            z.writestr("a.txt", "hello")
        with self.assertRaises(ValueError):
            app.extract_csv_zip(result.getvalue(), self.path)

    def test_cache_shared_across_companies_expired_and_today_refetched(self):
        h = app.HistoryDB(self.path / "history.db")
        try:
            target = app.japan_today() - timedelta(days=5)
            h.cache_list(target, api_data([doc(), doc("S1000002", "E00001"), doc("S1000003", docTypeCode="140")]))
            self.assertEqual(len(h.get_cached_list(target)["results"]), 2)
            now = datetime.now(timezone.utc) + timedelta(hours=25)
            self.assertIsNone(h.get_cached_list(target, now))
            h.cache_list(app.japan_today(), api_data([]))
            self.assertIsNone(h.get_cached_list(app.japan_today()))
        finally:
            h.close()

    def test_old_history_database_migration(self):
        import sqlite3
        p = self.path / "history.db"
        with sqlite3.connect(p) as conn:
            conn.execute("""CREATE TABLE downloads (doc_id TEXT PRIMARY KEY, edinet_code TEXT, filer_name TEXT,
                          submit_date TEXT, doc_type_code TEXT, status TEXT, save_dir TEXT, csv_count INTEGER,
                          error TEXT, updated_at TEXT)""")
        h = app.HistoryDB(p)
        try:
            h.mark("S1", "E1", "company", "2025-06-01", "120", "complete")
            self.assertFalse(h.get("S1")["db_complete"])
        finally:
            h.close()

    def test_output_lock_prevents_concurrent_runs(self):
        lock = app.OutputLock(self.path)
        try:
            with self.assertRaises(RuntimeError):
                app.OutputLock(self.path)
        finally:
            lock.close()
        app.OutputLock(self.path).close()


class APITests(unittest.TestCase):
    def test_http_200_metadata_error_not_empty_success(self):
        r = Mock(status_code=200)
        r.json.return_value = {"metadata": {"status": "400"}, "results": []}
        with self.assertRaises(app.APIError):
            app.validate_api_json(r, True)
        r.json.return_value = api_data(["not-a-document"])
        with self.assertRaises(RuntimeError):
            app.validate_api_json(r, True)

    def test_retry_and_auth_failure(self):
        stop = Mock(is_set=Mock(return_value=False), wait=Mock(return_value=False))
        c = app.EdinetClient("secret", 0, stop)
        c.session = Mock()
        c.session.get.side_effect = [Mock(status_code=429, headers={"Retry-After": "2"}), Mock(status_code=503, headers={}), Mock(status_code=200)]
        self.assertEqual(c._get("https://example.invalid", {}, 1).status_code, 200)
        self.assertEqual(c.session.get.call_count, 3)
        c.session.get.reset_mock()
        c.session.get.side_effect = None
        c.session.get.return_value = Mock(status_code=401)
        self.assertEqual(c._get("https://example.invalid", {}, 1).status_code, 401)
        self.assertEqual(c.session.get.call_count, 1)

    def test_network_exception_does_not_expose_key(self):
        stop = Mock(is_set=Mock(return_value=False), wait=Mock(return_value=False))
        c = app.EdinetClient("secret", 0, stop)
        c.session = Mock()
        c.session.get.side_effect = app.requests.ConnectionError("?Subscription-Key=secret")
        with self.assertRaises(RuntimeError) as caught:
            c._get("https://example.invalid", {}, 1)
        self.assertNotIn("secret", str(caught.exception))
        self.assertEqual(c.session.get.call_count, 5)

    def test_cancel_during_backoff(self):
        stop = threading.Event()
        c = app.EdinetClient("secret", 0, stop)
        def wait(_):
            stop.set()
            return True
        with patch.object(c.session, "get", return_value=Mock(status_code=429, headers={})), patch.object(stop, "wait", side_effect=wait):
            with self.assertRaises(InterruptedError):
                c._get("https://example.invalid", {}, 1)

    def test_download_rejects_json_instead_of_zip(self):
        c = app.EdinetClient("secret", 0, threading.Event())
        with patch.object(c, "_get", return_value=Mock(status_code=200, content=b'{"error":"failed"}')):
            with self.assertRaises(RuntimeError):
                c.download_csv_zip("S1000001")
        c.close()


class WorkerTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.output = Path(self.temp.name)
        self.runner = SimpleNamespace(stop_event=threading.Event(), msg_queue=queue.Queue())
        self.client = Mock()
        self.client.get_documents_list.return_value = api_data([])
        self.client.download_csv_zip.return_value = zip_bytes()
        self.companies = {c: app.Company(c, "テスト会社" + c, "業種", "上場", "", "") for c in ["E00942", "E00001"]}

    def tearDown(self):
        self.temp.cleanup()

    def run_worker(self, period=None, db=False, store=None, codes=None, corrections=False, refresh=False):
        period = period or app.PeriodSelection("submission", date(2025, 6, 20), date(2025, 6, 21))
        config = app.DBConfig("localhost", 5432, "postgres", "postgres", "password", "edinet")
        with patch.object(app, "EdinetClient", return_value=self.client), patch.object(app, "PostgresStore", return_value=store):
            app.ImportRunner.run(self.runner, "secret", period, 0.5, self.output, set(self.companies) if codes is None else codes,
                                     corrections, True, db, "all", config if db else None, self.companies, refresh)
        messages = []
        while not self.runner.msg_queue.empty():
            messages.append(self.runner.msg_queue.get_nowait())
        return messages[-1], messages

    def test_two_companies_two_years_dedup_and_resume(self):
        docs = [doc(), doc("S1000002", "E00001"), doc("S1000003", fiscal="2024-03-31"), doc()]
        self.client.get_documents_list.side_effect = [api_data(docs), api_data([docs[0]])]
        (kind, stats), _ = self.run_worker()
        self.assertEqual(kind, "done")
        self.assertEqual((stats["matched"], stats["downloaded"]), (3, 3))
        self.assertEqual(self.client.get_documents_list.call_count, 2)
        self.client.get_documents_list.reset_mock()
        self.client.get_documents_list.side_effect = None
        self.client.download_csv_zip.reset_mock()
        (kind, stats), _ = self.run_worker()
        self.assertEqual((stats["skipped"], stats["cached_days"]), (3, 2))
        self.client.get_documents_list.assert_not_called()
        self.client.download_csv_zip.assert_not_called()

    def test_fiscal_filter_correction_disclosure_and_missing_period(self):
        docs = [doc(), doc("S1000002", fiscal="2024-03-31"), doc("S1000003", docTypeCode="130"),
                doc("S1000004", disclosureStatus="2"), doc("S1000005", csvFlag="0"), doc("S1000006", fiscal=None)]
        self.client.get_documents_list.return_value = api_data(docs)
        p = app.PeriodSelection("fiscal", date(2025, 6, 20), date(2025, 6, 20), date(2025, 3, 31), date(2025, 3, 31))
        (kind, stats), _ = self.run_worker(p, corrections=True)
        self.assertEqual((kind, stats["matched"], stats["unavailable"], stats["missing_period"]), ("done", 2, 1, 1))

    def test_cache_reused_when_target_company_changes(self):
        self.client.get_documents_list.return_value = api_data([doc(), doc("S1000002", "E00001")])
        self.run_worker(codes={"E00942"})
        self.client.get_documents_list.reset_mock()
        (kind, stats), _ = self.run_worker(codes={"E00001"})
        self.assertEqual(stats["downloaded"], 1)
        self.client.get_documents_list.assert_not_called()

    def test_failed_day_retried_and_reported(self):
        self.client.get_documents_list.side_effect = [RuntimeError("network secret"), api_data([doc()])]
        (kind, stats), _ = self.run_worker()
        self.assertEqual((kind, stats["errors"], stats["downloaded"]), ("done", 1, 1))
        report = json.loads(next(self.output.glob("run_report_*.json")).read_text(encoding="utf-8"))
        self.assertEqual(report["failures"][0]["file_date"], "2025-06-20")
        self.assertNotIn("secret", json.dumps(report))
        self.client.get_documents_list.reset_mock()
        self.client.get_documents_list.side_effect = None
        self.client.get_documents_list.return_value = api_data([])
        self.run_worker()
        self.assertEqual(self.client.get_documents_list.call_count, 1)

    def test_auth_failure_stops_entire_scan(self):
        self.client.get_documents_list.side_effect = app.APIError(401, "test")
        (kind, payload), _ = self.run_worker()
        self.assertEqual(kind, "fatal")
        self.assertEqual(self.client.get_documents_list.call_count, 1)

    def test_cancel_is_not_counted_as_list_error(self):
        self.client.get_documents_list.side_effect = InterruptedError("cancelled")
        (kind, payload), _ = self.run_worker()
        self.assertEqual(kind, "cancelled")
        self.assertEqual(payload[1]["errors"], 0)

    def test_database_failure_reuses_saved_csv(self):
        self.client.get_documents_list.return_value = api_data([doc()])
        store = Mock()
        store.conn.closed = False
        store.is_import_complete.return_value = False
        store.import_document_csvs.side_effect = RuntimeError("database unavailable")
        (kind, stats), _ = self.run_worker(db=True, store=store)
        self.assertEqual(stats["errors"], 1)
        self.client.download_csv_zip.reset_mock()
        store.import_document_csvs.side_effect = None
        store.import_document_csvs.return_value = 2
        (kind, stats), _ = self.run_worker(db=True, store=store)
        self.assertEqual(stats["db_docs"], 1)
        self.client.download_csv_zip.assert_not_called()

    def test_database_error_redacts_both_key_and_password_from_reports(self):
        self.client.get_documents_list.return_value = api_data([doc()])
        store = Mock()
        store.conn.closed = False
        store.is_import_complete.return_value = False
        store.import_document_csvs.side_effect = RuntimeError('password secret')
        (_,stats),messages = self.run_worker(db=True,store=store)
        self.assertEqual(stats['errors'],1)
        text = json.dumps(messages,ensure_ascii=False)
        report = next(self.output.glob('run_report_*.json')).read_text(encoding='utf-8')
        self.assertNotIn('password',text + report)
        self.assertNotIn('secret',text + report)

    def test_restored_empty_db_ignores_local_complete_flag(self):
        self.client.get_documents_list.return_value = api_data([doc()])
        store = Mock()
        store.conn.closed = False
        store.is_import_complete.return_value = False
        store.import_document_csvs.return_value = 2
        self.run_worker(db=True, store=store)
        store.import_document_csvs.reset_mock()
        self.run_worker(db=True, store=store)
        self.assertEqual(store.import_document_csvs.call_count, 1)
        store.is_import_complete.return_value = True
        store.import_document_csvs.reset_mock()
        (_, stats), _ = self.run_worker(db=True, store=store)
        self.assertEqual(stats["skipped"], 1)
        store.import_document_csvs.assert_not_called()

    def test_force_refresh_bypasses_cache(self):
        self.run_worker()
        self.client.get_documents_list.reset_mock()
        self.run_worker(refresh=True)
        self.assertEqual(self.client.get_documents_list.call_count, 2)


@unittest.skipUnless(os.environ.get("EDINET_TEST_HOST"), "EDINET_TEST_HOST is not set")
class PostgresIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.path = Path(self.temp.name)
        (self.path / "facts.csv").write_bytes(csv_bytes())
        self.config = app.DBConfig(os.environ["EDINET_TEST_HOST"], int(os.environ.get("EDINET_TEST_PORT", "5432")),
                                   os.environ.get("EDINET_TEST_DB", "postgres"), os.environ.get("EDINET_TEST_USER", "postgres"),
                                   os.environ.get("EDINET_TEST_PASSWORD", ""), "edinet_test_" + os.urandom(6).hex())
        self.store = app.PostgresStore(self.config)
        self.store.ensure_schema()
        self.company = app.Company("E00942", "テスト会社", "医薬品", "上場", "45270", "")

    def tearDown(self):
        self.store.conn.rollback()
        with self.store.conn.cursor() as cur:
            cur.execute(f"DROP SCHEMA {self.store.s} CASCADE")
        self.store.conn.commit()
        self.store.close()
        self.temp.cleanup()

    def query_one(self, sql):
        with self.store.conn.cursor() as cur:
            cur.execute(sql)
            return cur.fetchone()

    def test_upsert_view_precision_and_completion(self):
        self.assertEqual(self.store.import_document_csvs(doc(), self.company, self.path), 2)
        self.assertEqual(self.store.import_document_csvs(doc(), self.company, self.path), 2)
        self.assertEqual(self.query_one(f"SELECT COUNT(*) FROM {self.store.s}.fd_num")[0], 2)
        self.assertTrue(self.store.is_import_complete("S1000001", "all"))
        row = self.query_one(f"SELECT company_name, fiscal_period_end, submit_date, value_numeric FROM {self.store.s}.fd_num WHERE element_id='jppfs_cor:NetSales'")
        self.assertEqual(row[:3], ("テスト会社", date(2025, 3, 31), date(2025, 6, 20)))
        self.assertEqual(str(row[3]), "123456789012345678.25")
        with self.store.conn.cursor() as cur:
            cur.execute(f"DELETE FROM {self.store.s}.fd_num WHERE element_id='jppfs_cor:Assets'")
        self.store.conn.commit()
        self.assertFalse(self.store.is_import_complete("S1000001", "all"))

    def test_bad_csv_rolls_back_previous_batch_and_receipt(self):
        many = [ROWS[0]] * 1100
        (self.path / "a.csv").write_bytes(csv_bytes(many))
        (self.path / "z.csv").write_text("invalid", encoding="utf-8")
        with self.assertRaises(ValueError):
            self.store.import_document_csvs(doc(), self.company, self.path)
        self.assertEqual(self.query_one(f"SELECT COUNT(*) FROM {self.store.s}.fd_num")[0], 0)
        self.assertEqual(self.query_one(f"SELECT COUNT(*) FROM {self.store.s}.documents")[0], 0)
        self.assertFalse(self.store.is_import_complete("S1000001", "all"))

    def test_cancellation_rolls_back(self):
        stop = threading.Event()
        stop.set()
        with self.assertRaises(InterruptedError):
            self.store.import_document_csvs(doc(), self.company, self.path, stop_event=stop)
        self.assertEqual(self.query_one(f"SELECT COUNT(*) FROM {self.store.s}.documents")[0], 0)

    def test_mapped_mode_rejected_without_writes(self):
        with self.assertRaises(ValueError):
            self.store.import_document_csvs(doc(),self.company,self.path,'mapped')
        self.assertEqual(self.query_one(f'SELECT count(*) FROM {self.store.s}.fd_num')[0],0)

    def test_existing_user_view_definition_is_preserved(self):
        with self.store.conn.cursor() as cur:
            cur.execute(f'CREATE VIEW {self.store.s}.user_view AS SELECT doc_id FROM {self.store.s}.documents')
        self.store.conn.commit();self.store.ensure_schema()
        self.assertEqual(self.query_one(f"SELECT count(*) FROM information_schema.columns WHERE table_schema='{self.config.schema}' AND table_name='user_view'")[0],1)

    def test_worker_multi_year_companies_with_real_store_and_resume(self):
        self.store.close()
        runner = SimpleNamespace(stop_event=threading.Event(), msg_queue=queue.Queue())
        companies = {code: app.Company(code, "テスト会社" + code, "業種", "上場", "", "") for code in ["E00942", "E00001"]}
        docs = [doc(), doc("S1000002", "E00001"), doc("S1000003", fiscal="2024-03-31", periodStart="2023-04-01")]
        client = Mock()
        client.get_documents_list.return_value = api_data(docs)
        client.download_csv_zip.return_value = zip_bytes()
        period = app.PeriodSelection("fiscal", date(2025, 6, 20), date(2025, 6, 21), date(2024, 3, 31), date(2025, 3, 31))
        try:
            with patch.object(app, "EdinetClient", return_value=client):
                for run in range(2):
                    app.ImportRunner.run(runner, "secret", period, 0.5, self.path, set(companies), False, True, True, "all", self.config, companies)
                    messages = []
                    while not runner.msg_queue.empty():
                        messages.append(runner.msg_queue.get_nowait())
                    kind, stats = messages[-1]
                    self.assertEqual(kind, "done", messages)
                    self.assertEqual(stats["errors"], 0, messages)
                    self.assertEqual(stats["db_docs"], 3 if run == 0 else 0)
                    self.assertEqual(stats["skipped"], 0 if run == 0 else 3)
            self.assertEqual(client.download_csv_zip.call_count, 3)
        finally:
            self.store = app.PostgresStore(self.config)
        self.assertEqual(self.query_one(f"SELECT COUNT(*) FROM {self.store.s}.fd_num")[0], 6)
        self.assertEqual(self.query_one(f"SELECT COUNT(*) FROM {self.store.s}.companies")[0], 2)
        self.assertEqual(self.query_one(f"SELECT COUNT(DISTINCT fiscal_period_end) FROM {self.store.s}.fd_num")[0], 2)

    def test_schema_sql_matches_importer_schema_and_can_repeat(self):
        schema_sql = (Path(app.__file__).parent / "schema.sql").read_text(encoding="utf-8")
        schema_sql = schema_sql.replace("edinet.", self.store.s + ".").replace("SCHEMA IF NOT EXISTS edinet;", "SCHEMA IF NOT EXISTS " + self.store.s + ";")
        with self.store.conn.cursor() as cur:
            cur.execute(schema_sql)
            cur.execute(schema_sql)
        self.store.conn.commit()
        self.assertEqual(self.query_one(f"SELECT COUNT(*) FROM information_schema.columns WHERE table_schema='{self.config.schema}' AND table_name='fd_num'")[0], 18)

    def test_cli_all_companies_two_periods_and_resume(self):
        import contextlib
        import edinet_importer as cli
        output = self.path / "all_companies"
        settings = cli.load_settings(cli.parser().parse_args([
            "--all-companies", "--period", "2024-06-20:2024-06-20", "--period", "2025-06-20:2025-06-20",
            "--output-dir", str(output)
        ]), date(2026, 10, 6))
        client = Mock()
        old = doc("S1000024", "E00001", fiscal="2024-03-31", submitDateTime="2024-06-20 09:00")
        def get_list(day):
            return api_data([old] if day.year == 2024 else [doc(), doc("S1000002", "E55555")])
        client.get_documents_list.side_effect = get_list
        client.download_csv_zip.return_value = zip_bytes()
        with patch.object(app, "EdinetClient", return_value=client), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(cli.run_import(settings, "secret", self.config), 0)
            self.assertEqual(cli.run_import(settings, "secret", self.config), 0)
        self.assertEqual(client.download_csv_zip.call_count, 3)
        self.assertEqual(self.query_one(f"SELECT COUNT(*) FROM {self.store.s}.fd_num")[0], 6)
        self.assertEqual(self.query_one(f"SELECT COUNT(*) FROM {self.store.s}.document_imports")[0], 3)
        self.assertEqual(self.query_one(f"SELECT COUNT(DISTINCT edinet_code) FROM {self.store.s}.fd_num")[0], 3)
        self.assertEqual(len(list(output.rglob("report.csv"))), 0)

    def test_cli_database_only_removes_temporary_csv(self):
        import contextlib
        import edinet_importer as cli
        output = self.path / "database_only"
        settings = cli.load_settings(cli.parser().parse_args([
            "--edinet-codes", "E00942", "--start", "2025-06-20", "--end", "2025-06-20",
            "--no-csv", "--output-dir", str(output)
        ]), date(2026, 10, 6))
        client = Mock()
        client.get_documents_list.return_value = api_data([doc()])
        client.download_csv_zip.return_value = zip_bytes()
        with patch.object(app, "EdinetClient", return_value=client), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(cli.run_import(settings, "secret", self.config), 0)
            self.assertEqual(cli.run_import(settings, "secret", self.config), 0)
        self.assertEqual(client.download_csv_zip.call_count, 1)
        self.assertFalse(list(output.rglob("*.csv")))
        self.assertFalse(list(output.glob(".partial_*")))
        self.assertEqual(self.query_one(f"SELECT COUNT(*) FROM {self.store.s}.fd_num")[0], 2)


if __name__ == "__main__":
    unittest.main()
