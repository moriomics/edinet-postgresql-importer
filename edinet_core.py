"""EDINETの取得・CSV検証・ローカル履歴・書類単位の実行を管理する。

入力は取得条件と会社情報、出力は進捗通知・取得CSV・DB登録・実行記録。
取得対象はAPIがCSVを提供する有価証券報告書で、全年度の網羅を保証しない。
"""
from __future__ import annotations

import csv
import hashlib
import io
import json
import math
import os
import queue
import re
import shutil
import sqlite3
import sys
import threading
import tempfile
import time
import unicodedata
import zipfile
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path, PurePosixPath

import requests
from requests.adapters import HTTPAdapter

try:
    import psycopg
except ImportError:  # CSVのみの場合はDBドライバー不要
    psycopg = None

APP_TITLE = "EDINET Financial Data DB Importer"
BASE_URL = "https://api.edinet-fsa.go.jp/api/v2"
DOC_TYPE_ANNUAL = "120"
DOC_TYPE_ANNUAL_CORRECTION = "130"
APP_VERSION = "1.0.0"
csv.field_size_limit(16 * 1024 * 1024)


def japan_today() -> date:
    """取得日の基準を日本時間にそろえ、当日の日付を返す。"""
    return datetime.now(timezone(timedelta(hours=9))).date()


def retention_start(today: date) -> date:
    # 閏日の10年前が平年の場合は2月28日とする。
    """約10年の検索開始日を返し、閏日が存在しない年は2月28日へ補正する。"""
    try:
        return today.replace(year=today.year - 10)
    except ValueError:
        return today.replace(year=today.year - 10, day=28)


@dataclass(frozen=True)
class PeriodSelection:
    """APIへ問い合わせる提出日範囲と、任意の決算日フィルターを保持する。"""
    mode: str
    search_start: date
    search_end: date
    fiscal_start: date | None = None
    fiscal_end: date | None = None

    def accepts(self, doc: dict) -> bool:
        """決算日指定のときだけ、書類全体のperiodEndが指定範囲に入るか確認する。"""
        if self.mode != "fiscal":
            return True
        try:
            period_end = parse_iso_date(str(doc.get("periodEnd") or ""))
        except ValueError:
            return False
        return self.fiscal_start <= period_end <= self.fiscal_end


def resolve_period(mode: str, start_text: str, end_text: str, today: date | None = None) -> PeriodSelection:
    """期間の順序・未来日・検索可能範囲を検証し、検索条件を返す。"""
    today = today or japan_today()
    # APIへ渡す検索範囲を定めるため、実行日から約10年前を下限とする。
    oldest = retention_start(today)
    if mode == "available":
        return PeriodSelection(mode, oldest, today)
    if mode not in ("submission", "fiscal"):
        raise ValueError("期間の指定方法が不正です。")
    start, end = parse_iso_date(start_text), parse_iso_date(end_text)
    if start > end:
        raise ValueError("開始日は終了日以前にしてください。")
    if end > today:
        raise ValueError("終了日に未来の日付は指定できません。")
    if mode == "submission":
        if start < oldest:
            raise ValueError(f"提出日指定の開始日は {oldest} 以降にしてください（一覧APIの約10年の範囲）。")
        return PeriodSelection(mode, start, end)
    # 決算後の遅延提出・数年後の訂正も拾うため、終了決算日の数か月後で打ち切らない。
    return PeriodSelection(mode, max(oldest, start), today, start, end)


def import_signature(import_mode: str, enabled_ids: set[str] | None = None) -> str:
    """全要素または指定要素集合を識別する署名を返す。"""
    if import_mode == "all":
        return "all"
    if import_mode != "mapped" or not enabled_ids:
        raise ValueError("要素マップで有効な要素を1件以上登録してください。")
    return "mapped:" + hashlib.sha256("\n".join(sorted(enabled_ids)).encode("utf-8")).hexdigest()


def csv_directory_complete(path: Path | None, expected_count: int = 0) -> bool:
    """再利用候補のCSV群が存在し、必要な件数と空でないことを確認する。"""
    if path is None or not path.is_dir():
        return False
    files = [p for p in path.rglob("*") if p.is_file() and p.suffix.lower() == ".csv"]
    return bool(files) and (not expected_count or len(files) == expected_count) and all(p.stat().st_size > 0 for p in files)


class OutputLock:
    """同じ保存先での多重実行を防ぐため、OSのファイルロックを保持する。"""
    def __init__(self, output: Path):
        self.file = (output / ".edinet_run.lock").open("a+b")
        self.file.seek(0)
        if not self.file.read(1):
            self.file.write(b"0")
            self.file.flush()
        self.file.seek(0)
        try:
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(self.file.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(self.file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            self.file.close()
            raise RuntimeError("同じ保存先で別の取得処理が実行中です。終了してから再実行してください。") from None

    def close(self):
        if os.name == "nt":
            import msvcrt
            self.file.seek(0)
            msvcrt.locking(self.file.fileno(), msvcrt.LK_UNLCK, 1)
        self.file.close()


def app_dir() -> Path:
    """ソース実行と実行形式の起動位置に応じて、アプリの基準フォルダを返す。"""
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent


@dataclass(frozen=True)
class Company:
    """EDINETコードをキーに、会社マスタの13項目を保持する。"""
    edinet: str
    name: str
    industry: str
    listed: str
    sec_code: str
    submitter_type: str
    consolidated: str = ""
    capital: Decimal | None = None
    fiscal_year_end: str = ""
    name_en: str = ""
    name_kana: str = ""
    address: str = ""
    corporate_number: str = ""


@dataclass(frozen=True)
class MasterInfo:
    """読み込んだ会社一覧と、マスタの取得日・件数表示・文字コードを保持する。"""
    companies: list[Company]
    as_of: str
    advertised_count: str
    encoding: str


@dataclass(frozen=True)
class DBConfig:
    """DB接続先と取込条件を保持し、reprではパスワードを表示しない。"""
    host: str
    port: int
    dbname: str
    user: str
    password: str = field(repr=False)
    schema: str
    backend: str = "postgresql"
    sslmode: str = "prefer"
    sslrootcert: str = ""
    schema_file: Path | None = None
    object_names: dict[str, str] = field(default_factory=dict)
    load_method: str = "copy"
    xbrl: bool = True


def _clean_header(value: str) -> str:
    """BOMと前後の空白を除き、会社マスタの列名を照合できる形にする。"""
    return (value or "").replace("\ufeff", "").strip()


def _row_value(row: dict[str, str], *names: str) -> str:
    """複数の列名候補から、空白を除いた最初の値を取り出す。"""
    for name in names:
        if name in row and row[name] is not None:
            return str(row[name]).strip()
    return ""


def load_edinet_master(path: str | Path) -> MasterInfo:
    """会社マスタをUTF-8またはCP932で読み、列数・コード・会社名を検証する。"""
    p = Path(path)
    if not p.exists():
        raise FileNotFoundError(f"マスタファイルが見つかりません: {p}")

    last_error: Exception | None = None
    for encoding in ("utf-8-sig", "cp932"):
        try:
            with p.open("r", encoding=encoding, newline="") as f:
                reader0 = csv.reader(f)
                first = next(reader0, None)
                if not first:
                    raise ValueError("マスタCSVが空です。")

                as_of = ""
                advertised_count = ""
                if _clean_header(first[0]) == "ダウンロード実行日":
                    if len(first) >= 2:
                        as_of = first[1].strip()
                    if len(first) >= 4:
                        advertised_count = first[3].strip()
                    header = next(reader0, None)
                else:
                    header = first

                if not header:
                    raise ValueError("マスタCSVのヘッダーがありません。")
                header = [_clean_header(x) for x in header]

                rows = csv.DictReader(f, fieldnames=header)
                companies: list[Company] = []
                seen: set[str] = set()

                # 誤った会社を選ばないため、列数・コード形式・会社名を検証する。
                for row in rows:
                    edinet = _row_value(row, "ＥＤＩＮＥＴコード", "EDINETコード", "edinet", "edinet_code")
                    name = _row_value(row, "提出者名", "name")
                    if not any(row.values()):
                        continue
                    edinet = edinet.upper()
                    if None in row or any(value is None for value in row.values()) or not re.fullmatch(r"E[0-9]{5}", edinet) or not name:
                        raise ValueError(f"企業CSVの{reader0.line_num}行目の列数・EDINETコード・会社名を確認してください。")
                    if edinet in seen:
                        continue
                    seen.add(edinet)
                    companies.append(
                        Company(
                            edinet=edinet,
                            name=name,
                            industry=_row_value(row, "提出者業種", "industry"),
                            listed=_row_value(row, "上場区分", "listed"),
                            sec_code=_row_value(row, "証券コード", "sec_code"),
                            submitter_type=_row_value(row, "提出者種別", "submitter_type"),
                            consolidated=_row_value(row,"連結の有無"),
                            capital=master_capital(_row_value(row,"資本金")),
                            fiscal_year_end=_row_value(row,"決算日"),
                            name_en=_row_value(row,"提出者名（英字）","提出者名(英字)"),
                            name_kana=_row_value(row,"提出者名（ヨミ）","提出者名(ヨミ)"),
                            address=_row_value(row,"所在地"),
                            corporate_number=_row_value(row,"提出者法人番号"),
                        )
                    )

                if not companies:
                    raise ValueError("EDINETコードと提出者名を読み取れませんでした。")

                return MasterInfo(
                    companies=companies,
                    as_of=as_of,
                    advertised_count=advertised_count,
                    encoding=encoding,
                )
        except UnicodeDecodeError as e:
            last_error = e
            continue
        except Exception as e:
            last_error = e
            break

    if last_error:
        raise last_error
    raise ValueError("マスタCSVを読み込めませんでした。")


def safe_name(value: str, max_len: int = 80) -> str:
    """ファイル名に使えない文字等を置換し、保存先の名前を長さ上限内に収める。"""
    value = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", value or "")
    value = re.sub(r"\s+", " ", value).strip(" .")
    if not value:
        value = "unknown"
    return value[:max_len]


def parse_iso_date(text: str) -> date:
    """YYYY-MM-DD形式の文字列を日付として解析する。"""
    return datetime.strptime(text.strip(), "%Y-%m-%d").date()


def iter_dates(start: date, end: date):
    """開始日と終了日を含む日付を、1日ずつ返す。"""
    current = start
    while current <= end:
        yield current
        current += timedelta(days=1)


def build_session() -> requests.Session:
    """接続アダプターを設定したHTTPセッションを用意する。"""
    session = requests.Session()
    # 再試行の待機はEdinetClientで管理し、中止操作を受け付ける。
    adapter = HTTPAdapter(max_retries=0, pool_connections=4, pool_maxsize=4)
    session.mount("https://", adapter)
    session.headers.update({"User-Agent": f"EDINET-Database-Importer/{APP_VERSION}"})
    return session


def validate_schema_name(schema: str) -> str:
    """SQL識別子へ埋め込む前に、スキーマ名の文字種と長さを検証する。"""
    schema = schema.strip()
    if len(schema) > 63 or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", schema):
        raise ValueError("DBスキーマ名は半角英数字とアンダースコアで指定してください。")
    return schema


def normalize_col_name(value: str) -> str:
    """文字幅・BOM・空白・中黒を正規化し、CSV列名を照合する。"""
    value = unicodedata.normalize("NFKC", value or "")
    value = value.replace("\ufeff", "")
    value = re.sub(r"\s+", "", value)
    value = value.replace("・", "")
    return value.casefold()


CSV_COLUMN_ALIASES = {
    "element_id": {"要素id", "elementid"},
    "element_name_ja": {"項目名", "elementname", "label"},
    "context_id": {"コンテキストid", "contextid"},
    "relative_year": {"相対年度", "relativeyear"},
    "consolidated_type": {"連結個別", "consolidatednonconsolidated", "consolidatedtype"},
    "period_type": {"期間時点", "periodinstant", "periodtype"},
    "unit_id": {"ユニットid", "unitid"},
    "unit_name": {"単位", "unit"},
    "value_text": {"値", "value"},
}


def decimal_or_none(value: str) -> Decimal | None:
    """数値表記をDecimalへ変換し、空欄・変換不能ならNoneを返す。"""
    s = (value or "").strip()
    if not s:
        return None
    s2 = s.replace(",", "")
    if not re.fullmatch(r"[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[Ee][+-]?\d+)?", s2):
        return None
    try:
        return Decimal(s2)
    except InvalidOperation:
        return None


def detect_csv_encoding(path: Path) -> str:
    """先頭バイトのBOMとNULLバイトを確認し、CSVの文字コードを選ぶ。"""
    with path.open("rb") as f:
        head = f.read(200)
    if head.startswith(b"\xff\xfe"):
        return "utf-16"
    if head.startswith(b"\xfe\xff"):
        return "utf-16"
    if head.startswith(b"\xef\xbb\xbf"):
        return "utf-8-sig"
    # EDINET CSVの公式形式はUTF-16LE。BOMが無いケースにも備える。
    if b"\x00" in head:
        return "utf-16le"
    return "utf-8-sig"


def master_capital(value):
    """会社マスタの資本金を有限のDecimalへ変換し、不正値は拒否する。"""
    if not value.strip():
        return None
    number=decimal_or_none(value)
    if number is None or not number.is_finite():
        raise ValueError("マスタの資本金が数値ではありません。")
    return number


def iter_edinet_facts(csv_path: Path):
    """CSVを1回走査し、列と数値を検証した財務行を原表記とともに返す。"""
    from edinet_store import classify_value
    with csv_path.open("r",encoding=detect_csv_encoding(csv_path),newline="") as f:
        reader=csv.DictReader(f,delimiter="\t",quotechar='"',strict=True)
        if not reader.fieldnames:
            raise ValueError(f"CSVヘッダーがありません: {csv_path.name}")
        normalized=[normalize_col_name(h) for h in reader.fieldnames]
        if len(set(normalized))!=len(normalized):
            raise ValueError(f"CSVヘッダーが重複しています: {csv_path.name}")
        # 日本語・英語の列名を共通の内部名へ対応付け、必須列の不足や曖昧さを拒否する。
        canonical={}
        for name,aliases in CSV_COLUMN_ALIASES.items():
            candidates=[h for h,n in zip(reader.fieldnames,normalized) if n in aliases]
            if len(candidates)!=1:
                raise ValueError(f"CSVの必須列または重複列を確認してください: {csv_path.name} / {name}")
            canonical[name]=candidates[0]
        for row_no,row in enumerate(reader,start=2):
            if None in row or any(v is None for v in row.values()):
                raise ValueError(f"CSV列数不正: {csv_path.name}:{row_no}")
            fact={name:row[key] for name,key in canonical.items()}
            for name in fact:
                if name!='value_text':fact[name]=fact[name].strip()
            if not fact['element_id']:
                raise ValueError(f"要素IDが空です: {csv_path.name}:{row_no}")
            # 原文を保持したまま、単位IDと数値書式を検証して登録先を決める。
            kind,number=classify_value(fact['unit_id'],fact['value_text'])
            fact.update(source_row=row_no,value_kind=kind,value_numeric=number)
            yield fact


class HistoryDB:
    """取得履歴と一覧キャッシュをSQLiteへ保存し、財務データ本体は保持しない。"""

    def __init__(self, path: Path):
        self.path = path
        self.conn = sqlite3.connect(path)
        self.conn.execute(
            """
            CREATE TABLE IF NOT EXISTS downloads (
                doc_id TEXT PRIMARY KEY,
                edinet_code TEXT,
                filer_name TEXT,
                submit_date TEXT,
                doc_type_code TEXT,
                status TEXT NOT NULL,
                save_dir TEXT,
                csv_count INTEGER DEFAULT 0,
                download_complete INTEGER DEFAULT 0,
                db_complete INTEGER DEFAULT 0,
                fact_count INTEGER DEFAULT 0,
                db_target TEXT,
                error TEXT,
                updated_at TEXT NOT NULL
            )
            """
        )
        self._migrate_columns()
        self.conn.execute("""CREATE TABLE IF NOT EXISTS list_cache (
            file_date TEXT PRIMARY KEY, fetched_at TEXT NOT NULL, payload TEXT NOT NULL
        )""")
        self.conn.commit()

    def get_cached_list(self, target_date: date, now: datetime | None = None) -> dict | None:
        """当日以外の一覧を、取得から24時間未満なら再利用する。"""
        now = now or datetime.now(timezone.utc)
        if target_date >= now.astimezone(timezone(timedelta(hours=9))).date():
            return None  # 当日分は提出が増えるため毎回更新する。
        row = self.conn.execute("SELECT fetched_at, payload FROM list_cache WHERE file_date=?", (target_date.isoformat(),)).fetchone()
        if not row:
            return None
        try:
            age = now - datetime.fromisoformat(row[0])
            data = json.loads(row[1])
            if timedelta(0) <= age < timedelta(hours=24) and isinstance(data, dict) and isinstance(data.get("results"), list):
                return data
        except (ValueError, TypeError):
            pass
        return None

    def cache_list(self, target_date: date, data: dict):
        # 企業を変えても共用できるよう全社の有報・訂正有報を保持する。
        """企業をまたいで再利用できるよう、有報・訂正有報の一覧を保存する。"""
        payload = dict(data)
        payload["results"] = [d for d in data["results"] if str(d.get("docTypeCode") or "").zfill(3) in (DOC_TYPE_ANNUAL, DOC_TYPE_ANNUAL_CORRECTION)]
        self.conn.execute("INSERT OR REPLACE INTO list_cache VALUES (?, ?, ?)",
                          (target_date.isoformat(), datetime.now(timezone.utc).isoformat(), json.dumps(payload, ensure_ascii=False)))
        self.conn.commit()

    def _migrate_columns(self):
        """既存SQLite履歴へ不足列を追加し、旧版の取得完了状態を引き継ぐ。"""
        cols = {row[1] for row in self.conn.execute("PRAGMA table_info(downloads)")}
        additions = {
            "download_complete": "INTEGER DEFAULT 0",
            "db_complete": "INTEGER DEFAULT 0",
            "fact_count": "INTEGER DEFAULT 0",
            "db_target": "TEXT",
        }
        for name, type_sql in additions.items():
            if name not in cols:
                self.conn.execute(f"ALTER TABLE downloads ADD COLUMN {name} {type_sql}")
        # 旧版でcompleteかつsave_dirがあるものはダウンロード完了として扱う
        self.conn.execute(
            """
            UPDATE downloads
               SET download_complete = 1
             WHERE status = 'complete'
               AND COALESCE(download_complete, 0) = 0
               AND COALESCE(save_dir, '') <> ''
            """
        )

    def get(self, doc_id: str) -> dict | None:
        """書類IDに対応するローカル取得・登録履歴を辞書として返す。"""
        row = self.conn.execute(
            """
            SELECT status, save_dir, csv_count, download_complete, db_complete, fact_count, db_target, error
              FROM downloads WHERE doc_id = ?
            """,
            (doc_id,),
        ).fetchone()
        if not row:
            return None
        return {
            "status": row[0],
            "save_dir": row[1] or "",
            "csv_count": row[2] or 0,
            "download_complete": bool(row[3]),
            "db_complete": bool(row[4]),
            "fact_count": row[5] or 0,
            "db_target": row[6] or "",
            "error": row[7] or "",
        }

    def is_complete(self, doc_id: str, require_files: bool, require_db: bool, db_target: str = "") -> bool:
        """必要なCSVの存在と登録先を、ローカル履歴に照らして確認する。"""
        state = self.get(doc_id)
        if not state:
            return False
        files_ok = True
        if require_files:
            save_dir = state["save_dir"]
            files_ok = bool(state["download_complete"] and save_dir and csv_directory_complete(Path(save_dir), state["csv_count"]))
        db_ok = True if not require_db else bool(state["db_complete"] and state.get("db_target", "") == db_target)
        return files_ok and db_ok

    def mark(
        self,
        doc_id: str,
        edinet_code: str,
        filer_name: str,
        submit_date: str,
        doc_type_code: str,
        status: str,
        save_dir: str = "",
        csv_count: int = 0,
        download_complete: bool = False,
        db_complete: bool = False,
        fact_count: int = 0,
        db_target: str = "",
        error: str = "",
    ) -> None:
        """書類単位の処理結果とCSV・DBの完了状態をローカルへ保存する。"""
        self.conn.execute(
            """
            INSERT INTO downloads
            (doc_id, edinet_code, filer_name, submit_date, doc_type_code,
             status, save_dir, csv_count, download_complete, db_complete,
             fact_count, db_target, error, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(doc_id) DO UPDATE SET
                edinet_code=excluded.edinet_code,
                filer_name=excluded.filer_name,
                submit_date=excluded.submit_date,
                doc_type_code=excluded.doc_type_code,
                status=excluded.status,
                save_dir=excluded.save_dir,
                csv_count=excluded.csv_count,
                download_complete=excluded.download_complete,
                db_complete=excluded.db_complete,
                fact_count=excluded.fact_count,
                db_target=excluded.db_target,
                error=excluded.error,
                updated_at=excluded.updated_at
            """,
            (
                doc_id,
                edinet_code,
                filer_name,
                submit_date,
                doc_type_code,
                status,
                save_dir,
                csv_count,
                1 if download_complete else 0,
                1 if db_complete else 0,
                fact_count,
                db_target,
                error,
                datetime.now().isoformat(timespec="seconds"),
            ),
        )
        self.conn.commit()

    def close(self) -> None:
        self.conn.close()


class APIError(RuntimeError):
    """APIステータスと操作名を保持する通信エラーを表す。"""
    def __init__(self, status: int, operation: str):
        self.status = status
        super().__init__(f"{operation}: APIステータス {status}")


def validate_api_json(response: requests.Response, require_results: bool = False) -> dict:
    """HTTP応答とJSON内のステータスを検証し、成功した一覧データを返す。"""
    if response.status_code != 200:
        raise APIError(response.status_code, "書類一覧API")
    try:
        data = response.json()
    except ValueError:
        raise RuntimeError("書類一覧API: JSONを解析できません。") from None
    if not isinstance(data, dict) or not isinstance(data.get("metadata"), dict):
        raise RuntimeError("書類一覧API: メタデータがありません。")
    status = str(data["metadata"].get("status") or "")
    if status != "200":
        raise APIError(int(status) if status.isdigit() else 0, "書類一覧API")
    if require_results and (not isinstance(data.get("results"), list) or any(not isinstance(d, dict) for d in data["results"])):
        raise RuntimeError("書類一覧API: 提出書類一覧が不正です。")
    return data


class EdinetClient:
    """APIキー・通信間隔・中止状態を保持し、EDINET APIへの取得を行う。"""
    def __init__(self, api_key: str, request_interval: float, stop_event: threading.Event):
        self.api_key = api_key.strip()
        self.interval = max(0.0, request_interval)
        self.stop_event = stop_event
        self.session = build_session()
        self._last_request_at = 0.0

    def close(self):
        self.session.close()

    def _wait_interval(self):
        """通信間隔を確保し、待機中の中止要求を確認する。"""
        elapsed = time.monotonic() - self._last_request_at
        wait = self.interval - elapsed
        if wait > 0:
            self.stop_event.wait(wait)
        if self.stop_event.is_set():
            raise InterruptedError("処理を中止しました。")

    def _get(self, url: str, params: dict, timeout: int) -> requests.Response:
        """一時的な通信失敗を最大5回再試行し、APIキーを含む例外表示を避ける。"""
        # 一時的な過負荷だけを再試行し、認証エラー等は呼出元で判断できるよう返す。
        for attempt in range(5):
            self._wait_interval()
            response = None
            try:
                response = self.session.get(url, params=params, timeout=(10, timeout))
            except (requests.Timeout, requests.ConnectionError):
                if attempt == 4:
                    # requestsの例外はURL中のAPIキーを含むため表示しない。
                    raise RuntimeError("EDINET APIの通信に失敗しました（5回試行）。再実行してください。") from None
            except requests.RequestException:
                raise RuntimeError("EDINET APIへのリクエストに失敗しました。通信設定を確認してください。") from None
            finally:
                self._last_request_at = time.monotonic()
            if self.stop_event.is_set():
                if response is not None:
                    response.close()
                raise InterruptedError("処理を中止しました。")
            if response is not None and (response.status_code not in (429, 500, 502, 503, 504) or attempt == 4):
                return response
            wait = min(60.0, 2.0 ** attempt)
            if response is not None:
                retry_after = response.headers.get("Retry-After", "")
                if retry_after.isdigit():
                    wait = min(300.0, max(wait, float(retry_after)))
                response.close()
            if self.stop_event.wait(wait):
                raise InterruptedError("処理を中止しました。")
        raise RuntimeError("EDINET APIの通信に失敗しました。")

    def get_documents_list(self, target_date: date) -> dict:
        """指定日の書類一覧とメタデータを取得し、形式を検証する。"""
        response = self._get(
            f"{BASE_URL}/documents.json",
            {
                "date": target_date.strftime("%Y-%m-%d"),
                "type": 2,
                "Subscription-Key": self.api_key,
            },
            timeout=45,
        )
        try:
            return validate_api_json(response, require_results=True)
        finally:
            response.close()

    def test_connection(self) -> dict:
        """当日のメタデータを要求し、APIキーと通信の接続状態を確認する。"""
        response = self._get(
            f"{BASE_URL}/documents.json",
            {
                "date": japan_today().isoformat(),
                "type": 1,
                "Subscription-Key": self.api_key,
            },
            timeout=30,
        )
        try:
            return validate_api_json(response)
        finally:
            response.close()

    def download_csv_zip(self, doc_id: str) -> bytes:
        """書類IDに対するtype=5のCSV ZIPを取得する。"""
        response = self._get(
            f"{BASE_URL}/documents/{doc_id}",
            {"type": 5, "Subscription-Key": self.api_key},
            timeout=120,
        )
        try:
            if response.status_code != 200:
                raise APIError(response.status_code, "書類取得API")
            if not zipfile.is_zipfile(io.BytesIO(response.content)):
                raise RuntimeError("書類取得API: CSV ZIPではない応答です。")
            return response.content
        finally:
            response.close()


    def download_xbrl_zip(self, doc_id):
        """期間等を補うため、書類IDに対するXBRL ZIPを取得する。"""
        response=self._get(f"{BASE_URL}/documents/{doc_id}",{"type":1,"Subscription-Key":self.api_key},180)
        try:
            if response.status_code!=200:raise APIError(response.status_code,"XBRL取得")
            if not zipfile.is_zipfile(io.BytesIO(response.content)):
                raise RuntimeError("XBRL ZIPではない応答です。")
            return response.content
        finally:
            response.close()


def extract_csv_zip(zip_bytes: bytes, destination: Path) -> int:
    """ZIP中のCSVを保存先配下へ展開し、出力先の衝突を拒否する。"""
    destination.mkdir(parents=True, exist_ok=True)
    dest_resolved = destination.resolve()
    count = 0

    with zipfile.ZipFile(io.BytesIO(zip_bytes)) as zf:
        targets = set()
        for info in zf.infolist():
            if info.is_dir() or not info.filename.lower().endswith(".csv"):
                continue

            raw_parts = [p for p in PurePosixPath(info.filename).parts if p not in ("", ".", "..")]
            if not raw_parts:
                continue
            safe_parts = [safe_name(part, 120) for part in raw_parts]
            target = destination.joinpath(*safe_parts)
            target.parent.mkdir(parents=True, exist_ok=True)
            target_resolved = target.resolve()
            if target_resolved in targets:
                raise ValueError("ZIP内のCSVファイル名が重複しています。")
            targets.add(target_resolved)
            try:
                target_resolved.relative_to(dest_resolved)
            except ValueError:
                continue

            with zf.open(info, "r") as src, target.open("wb") as dst:
                shutil.copyfileobj(src, dst)
            count += 1

    if count == 0:
        raise ValueError("ZIP内にCSVファイルがありませんでした。")
    return count



# 旧構成を使わないため、10テーブル構成の保存処理を読み込む。
from edinet_store import OBJECT_NAMES, REQUIRED_COLUMNS, object_names, render_schema_sql, PostgresStore


def target_name(config: DBConfig) -> str:
    """ローカル履歴で登録先を区別するため、DB接続先とスキーマを文字列化する。"""
    return f"{config.host}:{config.port}/{config.dbname}/{config.schema}"

def open_store(config: DBConfig):
    """設定されたPostgreSQL接続と保存処理を用意する。"""
    return PostgresStore(config)


def error_text(error, config=None, api_key=""):
    """表示や記録に含まれるAPIキー・DBパスワードを伏字へ置換する。"""
    text = str(error)
    for secret in (api_key, config.password if config else ""):
        if secret:
            text = text.replace(secret, "[REDACTED]")
    return text


class ImportRunner:
    """一覧取得・書類の選別・CSV取得・DB登録を進め、進捗を通知する。"""
    def __init__(self):
        self.stop_event = threading.Event()
        self.msg_queue = queue.Queue()

    def run(self, api_key, period, interval, output, target_codes, include_corrections, save_csv, db_enabled, db_import_mode, db_config, company_by_code, refresh_lists=False):
        """取得条件に合う書類を処理し、完了・中止・失敗と統計をキューへ通知する。"""
        start, end = period.search_start, period.search_end
        total_days = (end - start).days + 1
        doc_types = {DOC_TYPE_ANNUAL}
        if include_corrections:
            doc_types.add(DOC_TYPE_ANNUAL_CORRECTION)

        client = None
        history = None
        output_lock = None
        store: PostgresStore | None = None
        db_target = ""
        if db_enabled and db_config:
            db_target = target_name(db_config)
        stats = {"matched": 0, "downloaded": 0, "skipped": 0, "errors": 0, "csv": 0, "db_docs": 0, "facts": 0,
                 "cached_days": 0, "api_days": 0, "unavailable": 0, "missing_period": 0}
        failures = []
        seen_docs = set()
        matched_companies = set()
        temporary = None
        outcome = "fatal"
        reason = ""
        signature = "all"

        try:
            output_lock = OutputLock(output)
            client = EdinetClient(api_key, interval, self.stop_event)
            history = HistoryDB(output / "_edinet_history.sqlite3")
            if db_enabled:
                store = open_store(db_config)
                store.ensure_schema()
                if db_import_mode != 'all':
                    raise ValueError("この構成は全要素の数値・文字列分割登録のみ対応します。")
                signature = 'all'
                store.sync_companies(company_by_code.values())

            for index, d in enumerate(iter_dates(start, end), 1):
                if self.stop_event.is_set():
                    raise InterruptedError("ユーザー操作により中止しました。")

                date_str = d.isoformat()
                self.msg_queue.put(("status", f"{date_str} を確認中..."))
                try:
                    data = None if refresh_lists else history.get_cached_list(d)
                    if data is None:
                        data = client.get_documents_list(d)
                        history.cache_list(d, data)
                        stats["api_days"] += 1
                    else:
                        stats["cached_days"] += 1
                except InterruptedError:
                    raise
                except Exception as e:
                    if isinstance(e, APIError) and e.status in (401, 403):
                        raise
                    stats["errors"] += 1
                    error = error_text(e,db_config,api_key)
                    failures.append({"file_date": date_str, "error": error})
                    self.msg_queue.put(("log", f"[{date_str}] 一覧取得エラー: {error}"))
                    self.msg_queue.put(("progress", index / total_days * 100))
                    continue

                results = data.get("results") or []
                for doc in results:
                    if self.stop_event.is_set():
                        raise InterruptedError("ユーザー操作により中止しました。")

                    edinet_code = str(doc.get("edinetCode") or "").strip()
                    doc_type = str(doc.get("docTypeCode") or "").strip().zfill(3)
                    csv_flag = str(doc.get("csvFlag") or "").strip()
                    withdrawal_status = str(doc.get("withdrawalStatus") or "0").strip()
                    legal_status = str(doc.get("legalStatus") or "").strip()

                    # 指定会社・書類種別・期間・CSV公開状態を確認し、取得可能な書類だけを処理する。
                    if not re.fullmatch(r"E[0-9]{5}", edinet_code) or (target_codes is not None and edinet_code not in target_codes) or doc_type not in doc_types:
                        continue
                    if not period.accepts(doc):
                        if period.mode == "fiscal" and not doc.get("periodEnd"):
                            stats["missing_period"] += 1
                        continue
                    if csv_flag != "1":
                        stats["unavailable"] += 1
                        continue
                    if withdrawal_status not in ("", "0"):
                        continue
                    if legal_status and legal_status not in ("1", "2"):
                        continue
                    if str(doc.get("disclosureStatus") or "0") not in ("0", ""):
                        continue

                    doc_id = str(doc.get("docID") or "").strip()
                    if not doc_id:
                        continue
                    if doc_id in seen_docs:
                        continue
                    seen_docs.add(doc_id)
                    stats["matched"] += 1
                    matched_companies.add(edinet_code)
                    company = company_by_code.get(edinet_code, Company(edinet_code, str(doc.get("filerName") or "unknown"), "", "", str(doc.get("secCode") or ""), ""))
                    filer_name = str(doc.get("filerName") or company.name).strip()
                    submit_dt = str(doc.get("submitDateTime") or date_str)
                    submit_day = submit_dt[:10] if len(submit_dt) >= 10 else date_str

                    # 完了確認をDB内の記録と照合。旧版の書類は初回のみ再登録（UPSERT）。
                    if store and store.conn.closed:
                        store.close()
                        store = open_store(db_config)
                    if store:
                        store.sync_document_metadata(doc,company)
                    # ローカル履歴だけで完了とせず、登録先DBの実件数も照合する。
                    db_complete = store.is_import_complete(doc_id, signature) if db_enabled else False
                    files_complete = history.is_complete(doc_id, require_files=True, require_db=False)
                    if (not save_csv or files_complete) and (not db_enabled or db_complete):
                        stats["skipped"] += 1
                        self.msg_queue.put(("log", f"[SKIP] {submit_day} {edinet_code} {filer_name} {doc_id}"))
                        continue

                    folder_name = f"{submit_day}_{edinet_code}_{safe_name(filer_name, 60)}_{doc_id}"
                    final_dir = output / folder_name
                    partial_dir = output / f".partial_{doc_id}"
                    state = history.get(doc_id) or {}
                    existing_dir = Path(state.get("save_dir", "")) if state.get("save_dir") else None
                    source_dir: Path | None = existing_dir if state.get("download_complete") and csv_directory_complete(existing_dir, int(state.get("csv_count", 0) or 0)) else None
                    csv_count = int(state.get("csv_count", 0) or 0)
                    fact_count = int(state.get("fact_count", 0) or 0)
                    download_complete = bool(state.get("download_complete", False))

                    try:
                        # DBだけ未完了で保存CSVがある場合は再ダウンロードせず再利用する
                        need_source_files = (save_csv and not source_dir) or (db_enabled and not db_complete and not source_dir)
                        if need_source_files:
                            if not save_csv:
                                if temporary is None:temporary=tempfile.TemporaryDirectory(prefix='edinet_import_')
                                partial_dir=Path(temporary.name)/f'.partial_{doc_id}'
                            if partial_dir.exists():
                                shutil.rmtree(partial_dir, ignore_errors=True)
                            self.msg_queue.put(("log", f"[GET] {submit_day} {edinet_code} {filer_name} {doc_id}"))
                            content = client.download_csv_zip(doc_id)
                            csv_count = extract_csv_zip(content, partial_dir)
                            download_complete = True
                            stats["downloaded"] += 1
                            stats["csv"] += csv_count

                            info = {
                                "docID": doc_id,
                                "edinetCode": edinet_code,
                                "filerName": filer_name,
                                "docTypeCode": doc_type,
                                "submitDateTime": submit_dt,
                                "periodStart": doc.get("periodStart"),
                                "periodEnd": doc.get("periodEnd"),
                                "docDescription": doc.get("docDescription"),
                                "csvCount": csv_count,
                                "downloadedAt": datetime.now().isoformat(timespec="seconds"),
                            }
                            (partial_dir / "_download_info.json").write_text(json.dumps(info, ensure_ascii=False, indent=2), encoding="utf-8")

                            if save_csv:
                                if final_dir.exists():
                                    # 同一docIDの既存フォルダがあれば置換する
                                    shutil.rmtree(final_dir, ignore_errors=True)
                                partial_dir.rename(final_dir)
                                source_dir = final_dir
                            else:
                                source_dir = partial_dir

                        # 保存CSVだけ必要で既存DB履歴はあるがファイルが無い場合も上で再取得される
                        if db_enabled and not db_complete:
                            if not source_dir or not source_dir.exists():
                                raise RuntimeError("DB登録に必要なCSV展開フォルダがありません。")
                            self.msg_queue.put(("log", f"[DB] {doc_id} {filer_name} をPostgreSQLへ登録中"))
                            # 財務値をXBRLへ切り替えず、期間・分類・会計基準の補足だけを取得する。
                            if db_config.xbrl and str(doc.get('xbrlFlag') or '')=='1':
                                from edinet_xbrl import parse_contexts
                                try:
                                    metadata=parse_contexts(client.download_xbrl_zip(doc_id))
                                    (source_dir/'_xbrl_contexts.json').write_text(json.dumps(metadata,ensure_ascii=False),encoding='utf-8')
                                except InterruptedError:
                                    raise
                                except Exception as error:
                                    if isinstance(error,APIError) and error.status in (401,403):raise
                                    self.msg_queue.put(('log','[WARN] XBRL補足情報取得失敗: '+error_text(error,db_config,api_key)))
                            fact_count = store.import_document_csvs(doc, company, source_dir, db_import_mode, self.stop_event)
                            db_complete = True
                            stats["db_docs"] += 1
                            stats["facts"] += fact_count
                            self.msg_queue.put(("log", f"[DB OK] {doc_id}: fd_num / fd_text 合計 {fact_count:,}行"))

                        # CSV保存無効の場合は一時ファイルを消す
                        if not save_csv and source_dir and source_dir.name.startswith(".partial_"):
                            shutil.rmtree(source_dir, ignore_errors=True)
                            source_dir = None

                        history.mark(
                            doc_id, edinet_code, filer_name, submit_day, doc_type,
                            "complete",
                            save_dir=str(source_dir) if save_csv and source_dir else "",
                            csv_count=csv_count,
                            download_complete=download_complete,
                            db_complete=db_complete,
                            fact_count=fact_count,
                            db_target=db_target if db_complete else "",
                        )
                        self.msg_queue.put(("log", f"[OK] {doc_id} / CSV {csv_count} / DB facts {fact_count:,}"))
                    except InterruptedError:
                        raise
                    except Exception as e:
                        if isinstance(e, APIError) and e.status in (401, 403):
                            raise
                        stats["errors"] += 1
                        error = error_text(e,db_config,api_key)
                        failures.append({"file_date": date_str, "doc_id": doc_id, "edinet_code": edinet_code, "error": error})
                        # 保存CSVが完成している場合は次回DB登録に再利用できる
                        save_path = str(source_dir) if save_csv and source_dir and source_dir.exists() else ""
                        history.mark(
                            doc_id, edinet_code, filer_name, submit_day, doc_type,
                            "error",
                            save_dir=save_path,
                            csv_count=csv_count,
                            download_complete=download_complete,
                            db_complete=db_complete,
                            fact_count=fact_count,
                            db_target=db_target if db_complete else "",
                            error=error,
                        )
                        self.msg_queue.put(("log", f"[ERROR] {doc_id} {filer_name}: {error}"))
                        if not save_csv and partial_dir.exists():
                            shutil.rmtree(partial_dir, ignore_errors=True)

                self.msg_queue.put(("progress", index / total_days * 100))

            # 全日付の走査終了を通知する。個別エラーの有無は統計と終了コードで区別する。
            outcome = "done"
        except InterruptedError as e:
            outcome, reason = "cancelled", str(e)
        except Exception as e:
            outcome, reason = "fatal", error_text(e,db_config,api_key)
        finally:
            if temporary is not None:
                try:temporary.cleanup()
                except OSError as e:self.msg_queue.put(('log','[WARN] 一時CSV削除失敗。DB登録済みデータは保持します: '+error_text(e,db_config,api_key)))
            for resource in (store, history, client, output_lock):
                if resource:
                    try:
                        resource.close()
                    except Exception:
                        pass
            # 再実行時の確認に使うため、期間・件数・失敗書類を実行記録へ残す。
            report = {"version": APP_VERSION, "outcome": outcome, "reason": reason,
                      "period_mode": period.mode, "search_start": str(start), "search_end": str(end),
                      "fiscal_start": str(period.fiscal_start) if period.fiscal_start else None,
                      "fiscal_end": str(period.fiscal_end) if period.fiscal_end else None,
                      "stats": stats, "failures": failures,
                      "all_companies": target_codes is None,
                      "companies_without_matching_csv": sorted(target_codes - matched_companies) if target_codes is not None else []}
            try:
                report_path = output / f"run_report_{datetime.now().strftime('%Y%m%d_%H%M%S_%f')}.json"
                report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
                self.msg_queue.put(("log", f"実行結果: {report_path}"))
            except Exception as e:
                stats["errors"] += 1
                self.msg_queue.put(("log", f"実行結果ファイルの保存失敗: {error_text(e,db_config,api_key)}"))
            if outcome == "done":
                self.msg_queue.put(("done", stats))
            else:
                self.msg_queue.put((outcome, (reason, stats)))
