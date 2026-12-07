"""模擬APIと一時設定でCLIの計画・実行・中止・秘密情報の非表示を確認する。"""
import contextlib
from datetime import date
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

import edinet_importer as cli
import edinet_core as core
from test_core import api_data, doc, zip_bytes


class SelectionTests(unittest.TestCase):
    def settings(self, *args):
        return cli.load_settings(cli.parser().parse_args(list(args)), date(2026, 10, 6))

    def test_multiple_companies_and_overlapping_periods(self):
        s = self.settings("--edinet-codes", "e00942,E00001,E00942", "--period", "2025-01-01:2025-01-05",
                          "--period", "2025-01-04:2025-01-10", "--period", "2024-06-01:2024-06-02")
        self.assertEqual(s.codes, {"E00942", "E00001"})
        self.assertEqual(len(s.periods), 2)
        self.assertEqual(s.periods[1].search_end, date(2025, 1, 10))

    def test_full_ten_year_scope_and_leap_date(self):
        s = self.settings("--all-companies", "--all-periods")
        self.assertIsNone(s.codes)
        self.assertEqual((s.periods[0].search_start, s.periods[0].search_end), (date(2016, 10, 6), date(2026, 10, 6)))
        s = cli.load_settings(cli.parser().parse_args(["--all-companies", "--all-periods"]), date(2024, 2, 29))
        self.assertEqual(s.periods[0].search_start, date(2014, 2, 28))

    def test_fiscal_disjoint_periods_keep_filters(self):
        s = self.settings("--all-companies", "--period-mode", "fiscal", "--period", "2024-03-31:2024-03-31",
                          "--period", "2025-03-31:2025-03-31")
        self.assertEqual(len(s.periods), 2)
        self.assertTrue(s.periods[0].accepts(doc(fiscal="2024-03-31")))
        self.assertFalse(s.periods[0].accepts(doc(fiscal="2025-03-31")))
        self.assertEqual(s.periods[0].search_end, date(2026, 10, 6))

    def test_bad_codes_dates_conflicts_and_no_output(self):
        invalid = [
            ["--edinet-codes", "bad", "--all-periods"],
            ["--all-companies", "--start", "2025-01-01"],
            ["--all-companies", "--all-periods", "--period", "2025-01-01:2025-01-02"],
            ["--all-companies", "--all-periods", "--period-mode", "fiscal"],
            ["--all-companies", "--period", "bad"],
            ["--all-companies", "--period", "2025-02-30:2025-03-01"],
            ["--all-companies", "--all-periods", "--no-csv", "--no-database"],
            ["--all-companies", "--all-periods", "--interval", "nan"],
            ["--all-companies", "--all-periods", "--interval", "0"],
            ["--all-companies", "--all-periods", "--schema", 'public;DROP TABLE x'],
            ["--all-companies", "--all-periods", "--port", "65536"],
        ]
        for args in invalid:
            with self.subTest(args=args), self.assertRaises(ValueError):
                self.settings(*args)

    def test_config_paths_and_cli_scope_override(self):
        with tempfile.TemporaryDirectory() as d:
            file = Path(d) / "config.json"
            file.write_text(json.dumps({"all_companies": True, "all_periods": True, "output_dir": "csv"}))
            s = self.settings("--config", str(file), "--edinet-codes", "E00942", "--start", "2025-01-01", "--end", "2025-01-02")
            self.assertEqual(s.codes, {"E00942"})
            self.assertEqual(s.periods[0].search_start, date(2025, 1, 1))
            self.assertEqual(s.output, Path(d) / "csv")
            s = self.settings("--config", str(file), "--output-dir", "elsewhere")
            self.assertEqual(s.output, Path.cwd() / "elsewhere")

    def test_reject_plaintext_secrets_and_non_boolean_options(self):
        with tempfile.TemporaryDirectory() as d:
            file = Path(d) / "config.json"
            for extra in [{"api_key": "secret"}, {"postgresql": {"password": "secret"}},
                          {"save_csv": "false"}, {"postgresql": {"port": True}}]:
                file.write_text(json.dumps({"all_companies": True, "all_periods": True, **extra}))
                with self.subTest(extra=extra), self.assertRaises(ValueError):
                    self.settings("--config", str(file))

    def test_plan_does_not_prompt_connect_or_write(self):
        with tempfile.TemporaryDirectory() as d, patch.object(cli, "secret") as secret, patch.object(core, "PostgresStore") as store:
            output = Path(d) / "new"
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(cli.main(["--all-companies", "--all-periods", "--output-dir", str(output), "--plan"]), 0)
            secret.assert_not_called()
            store.assert_not_called()
            self.assertFalse(output.exists())

    def test_secrets_from_env_and_empty_db_password(self):
        with patch.dict(os.environ, {"TEST_SECRET": "hidden", "TEST_EMPTY": ""}, clear=True):
            self.assertEqual(cli.secret("TEST_SECRET", "key", True), "hidden")
            self.assertEqual(cli.secret("TEST_EMPTY", "password", True, True), "")
            with self.assertRaises(ValueError):
                cli.secret("TEST_EMPTY", "key", True)
            with self.assertRaises(ValueError):
                cli.secret("TEST_ABSENT", "key", True)


class RunTests(unittest.TestCase):
    def settings(self, path, *extra):
        return cli.load_settings(cli.parser().parse_args(["--all-companies", "--start", "2025-06-20", "--end", "2025-06-20",
                                 "--output-dir", str(path), "--no-database", *extra]), date(2026, 10, 6))

    def test_all_companies_without_master_resume_and_filter(self):
        with tempfile.TemporaryDirectory() as d:
            client = Mock()
            client.get_documents_list.return_value = api_data([doc(), doc("S1000002", "E00001"),
                doc("S1000003", "E99999", csvFlag="0"), doc("S1000004", "E33333", docTypeCode="140"),
                doc("S1000005", "", csvFlag="1"), doc("S1000006", "E44444", docTypeCode="130")])
            client.download_csv_zip.return_value = zip_bytes()
            s = self.settings(d)
            with patch.object(core, "EdinetClient", return_value=client), contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(cli.run_import(s, "secret", None), 0)
                self.assertEqual(client.download_csv_zip.call_count, 2)
                self.assertEqual(cli.run_import(s, "secret", None), 0)
                self.assertEqual(client.download_csv_zip.call_count, 2)
            reports = [json.loads(p.read_text()) for p in Path(d).glob("run_report_*.json")]
            self.assertTrue(all(r["all_companies"] for r in reports))
            self.assertEqual(sum(r["stats"]["downloaded"] for r in reports), 2)
            self.assertEqual(sum(r["stats"]["skipped"] for r in reports), 2)
            self.assertEqual(len(list(Path(d).rglob("report.csv"))), 2)

    def test_ten_year_scan_visits_each_day(self):
        with tempfile.TemporaryDirectory() as d:
            args = cli.parser().parse_args(["--all-companies", "--all-periods", "--no-database", "--output-dir", d])
            s = cli.load_settings(args, date(2026, 10, 6))
            client = Mock()
            client.get_documents_list.return_value = api_data([])
            with patch.object(core, "EdinetClient", return_value=client), contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(cli.run_import(s, "secret", None), 0)
            calls = client.get_documents_list.call_args_list
            self.assertEqual(len(calls), (date(2026, 10, 6)-date(2016, 10, 6)).days+1)
            self.assertEqual(calls[0].args[0], date(2016, 10, 6))
            self.assertEqual(calls[-1].args[0], date(2026, 10, 6))

    def test_multiple_periods_and_partial_failure_exit(self):
        with tempfile.TemporaryDirectory() as d:
            s = cli.load_settings(
                cli.parser().parse_args(["--all-companies", "--period", "2024-06-20:2024-06-20", "--period", "2025-06-20:2025-06-20",
                                        "--no-database", "--output-dir", d]), date(2026, 10, 6))
            client = Mock()
            client.get_documents_list.side_effect = [RuntimeError("one failed day secret"), api_data([doc()])]
            client.download_csv_zip.return_value = zip_bytes()
            log = io.StringIO()
            with patch.object(core, "EdinetClient", return_value=client), contextlib.redirect_stdout(log):
                self.assertEqual(cli.run_import(s, "secret", None), 2)
            self.assertEqual(client.get_documents_list.call_count, 2)
            self.assertEqual(client.download_csv_zip.call_count, 1)
            self.assertNotIn("secret", log.getvalue())

    def test_auth_failure_exit_and_no_secret_in_report(self):
        with tempfile.TemporaryDirectory() as d:
            client = Mock()
            client.get_documents_list.side_effect = core.APIError(401, "API")
            with patch.object(core, "EdinetClient", return_value=client), contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(cli.run_import(self.settings(d), "very-secret-key", None), 1)
            self.assertNotIn("very-secret-key", next(Path(d).glob("run_report_*.json")).read_text())

    def test_check_is_readonly_and_csv_only_needs_no_db_secret(self):
        client, store = Mock(), Mock()
        store.test_info.return_value = ("postgres", "version")
        args = ["--all-companies", "--all-periods", "--check", "--non-interactive"]
        with patch.dict(os.environ, {"EDINET_API_KEY": "key", "EDINET_DB_PASSWORD": "pass"}), \
             patch.object(core, "EdinetClient", return_value=client), patch.object(core, "PostgresStore", return_value=store), \
             contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(cli.main(args), 0)
        store.ensure_schema.assert_not_called()
        with patch.dict(os.environ, {"EDINET_API_KEY": "key"}, clear=True), \
             patch.object(core, "EdinetClient", return_value=client), patch.object(core, "PostgresStore") as pg, \
             contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(cli.main([*args, "--no-database"]), 0)
            pg.assert_not_called()


if __name__ == "__main__":
    unittest.main()
