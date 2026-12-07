"""GUIのCLI起動引数・設定往復・公開パッケージの整合性を確認する。

会社マスタは試験時に人工生成し、取得済みの会社一覧へ依存しない。
Tkの実画面を操作する試験ではない。
"""
import contextlib
from dataclasses import replace
from datetime import date
import io
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch
from uuid import uuid4

import edinet_core as core
import edinet_gui as gui
import edinet_importer as cli
from test_core import csv_bytes, doc

ROOT = Path(__file__).resolve().parents[1]


class PackageTests(unittest.TestCase):
    def test_gui_plan_uses_selected_env_and_relative_paths(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "settings dir"
            root.mkdir()
            (root / "small.csv").write_text("EDINETコード,提出者名\nE00942,会社A\n", encoding="utf-8-sig")
            (root / "custom.sql").write_bytes((ROOT / "database_schema.sql").read_bytes())
            env = root / "selected.env"
            env.write_text("EDINET_API_KEY=private-placeholder\nPGPASSWORD=private-db-value\n"
                           "COMPANIES_CSV=small.csv\nDB_SCHEMA_FILE=custom.sql\n"
                           "START_DATE=2025-06-20\nEND_DATE=2025-06-20\n", encoding="utf-8")
            proc = subprocess.run(gui.command(env, "plan"), cwd=ROOT, check=True,
                                  stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                  encoding="utf-8", env={**os.environ, "PYTHONIOENCODING": "utf-8"})
            self.assertIn("対象企業: 1件 / E00942", proc.stdout)
            self.assertIn(str(root / "custom.sql"), proc.stdout)
            self.assertNotIn("private-placeholder", proc.stdout)
            self.assertNotIn("private-db-value", proc.stdout)
            self.assertFalse((root / "downloaded_csvs").exists())

    def test_generated_company_list_and_existing_sql_placeholders(self):
        # 取得済みデータに依存しないよう、会社マスタを試験中だけ人工生成する。
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            master = root / "master.csv"
            with master.open("w", encoding="utf-8-sig") as f:
                f.write("EDINETコード,提出者名\n")
                for i in range(11410):
                    f.write(f"E{i:05d},Synthetic Company {i}\n")
            env = root / "settings.env"
            env.write_text((ROOT / ".env.example").read_text(), encoding="utf-8")
            args = cli.parser().parse_args(["--env-file", str(env), "--companies-csv", str(master),
                                            "--schema-file", str(ROOT / "database_schema.sql"), "--all-companies"])
            with patch.dict(os.environ, {}, clear=True):
                settings = cli.load_settings(args, date(2026, 12, 7))
            self.assertEqual(len(settings.codes), 11410)
            old = root / "previous.sql"
            old.write_text("CREATE INDEX IF NOT EXISTS {{facts_element_index}} "
                           "ON {{schema}}.{{financial_facts}}(element_id);", encoding="utf-8")
            db = replace(cli.database_config(settings, ""), schema_file=old,
                         object_names={"financial_facts": "my_facts"})
            with self.assertRaises(ValueError):
                core.render_schema_sql(db)

    def test_placeholder_key_does_not_make_request(self):
        # 設定例の秘密情報が未入力のとき、API通信へ進まないことを確認する。
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            master = root / "master.csv"
            master.write_text("EDINETコード,提出者名\nE00942,Synthetic Company\n", encoding="utf-8-sig")
            args = gui.command(ROOT / ".env.example", "check")[3:]
            args += ["--companies-csv", str(master)]
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()) as err, \
                    patch.object(core, "EdinetClient") as client, patch.dict(os.environ, {}, clear=True):
                self.assertEqual(cli.main(args), 1)
            self.assertIn("サンプルのまま", err.getvalue())
            client.assert_not_called()

    def test_gui_actions_and_settings_roundtrip(self):
        from edinet_gui import write_settings
        for action in ('plan','check','init-db','db-counts','repair-dom'):
            self.assertIn('--'+action,gui.command(ROOT/'.env',action))
        with tempfile.TemporaryDirectory() as temp:
            path=Path(temp)/'.env'
            write_settings(path,{'PGPASSWORD':'a"b\\c # d','OUTPUT_DIR':r'C:\EDINET data'})
            values=__import__('env_settings').read_env(path)
            self.assertEqual(values['PGPASSWORD'],'a"b\\c # d')
            self.assertEqual(values['OUTPUT_DIR'],r'C:\EDINET data')

    def test_new_schema_has_ten_tables_and_no_legacy_placeholders(self):
        from edinet_store import OBJECT_NAMES
        self.assertEqual(len(OBJECT_NAMES),10)
        db=core.DBConfig('localhost',5432,'postgres','postgres','', 'sample')
        sql=core.render_schema_sql(db)
        self.assertEqual(sql.count('CREATE TABLE IF NOT EXISTS'),10)
        self.assertNotIn('financial_facts',sql)
        self.assertIn('"sample".fd_dom_num',sql)
