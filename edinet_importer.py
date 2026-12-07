"""CLI引数と設定を検証し、取得計画・接続確認・DB準備・取込を実行する。

入力は引数と.envまたはJSON設定、出力は終了コードと実行状況。
認証情報は環境変数・設定・対話入力から読み、表示時は伏字化する。
"""
from __future__ import annotations

import argparse
from dataclasses import dataclass, field, replace
from datetime import date, timedelta
import getpass
import json
import math
import os
from pathlib import Path
import queue
import re
import sys
import threading

import edinet_core as core
from env_settings import read_env


@dataclass(frozen=True)
class Settings:
    """検証済みのCLI・設定ファイルの値を、取得処理へ渡すために保持する。"""
    codes: set[str] | None
    periods: list[core.PeriodSelection]
    output: Path
    save_csv: bool
    database_import: bool
    corrections: bool
    interval: float
    refresh_lists: bool
    database: dict
    api_key_env: str
    master_csv: Path | None
    values: dict = field(default_factory=dict, repr=False)
    companies: dict | None = field(default=None, repr=False)
    schema_file: Path | None = None
    object_names: dict = field(default_factory=dict)
    load_method: str = "copy"
    xbrl: bool = True


def parser() -> argparse.ArgumentParser:
    """CLIの取得条件と、計画・接続確認・DB準備の操作を定義する。"""
    p = argparse.ArgumentParser(description="EDINETの有価証券報告書CSVを取得し、PostgreSQLへ登録します。")
    configuration = p.add_mutually_exclusive_group()
    configuration.add_argument("--env-file", type=Path, help="設定ファイル（既定: スクリプトと同じ場所の.env）")
    configuration.add_argument("--config", type=Path, help="秘密情報を含まないJSON設定ファイル")
    targets = p.add_mutually_exclusive_group()
    targets.add_argument("--edinet-codes", help="EDINETコード。複数指定はカンマ区切り")
    targets.add_argument("--all-companies", action="store_true", help=".env使用時は企業CSV内の全提出者")
    p.add_argument("--period-mode", choices=["submission", "fiscal"], help="提出日 / 書類の決算日")
    p.add_argument("--start", help="開始日 YYYY-MM-DD")
    p.add_argument("--end", help="終了日 YYYY-MM-DD")
    p.add_argument("--period", action="append", help="START:END。複数回指定可")
    p.add_argument("--all-periods", action="store_true", help="実行日から約10年前までの提出日を検索")
    for name in ["host", "database", "user", "schema"]:
        p.add_argument("--" + name)
    p.add_argument("--port", type=int)
    p.add_argument("--output-dir", type=Path)
    p.add_argument("--schema-file", type=Path, help="PostgreSQLのSQL定義ファイル")
    p.add_argument("--companies-csv", "--master-csv", dest="master_csv", type=Path, help="任意のEDINETコードリストCSV。業種等の補完に使用")
    p.add_argument("--no-database", action="store_true", help="CSV保存のみ")
    p.add_argument("--no-csv", action="store_true", help="DB登録のみ。展開CSVは登録後に削除")
    p.add_argument("--include-corrections", action="store_true", help="訂正有価証券報告書も取得")
    p.add_argument("--refresh-lists", action="store_true", help="提出書類一覧のキャッシュを使わず再取得")
    p.add_argument("--interval", type=float, help="APIアクセス間隔（秒）。既定3秒、最小1秒")
    action = p.add_mutually_exclusive_group()
    action.add_argument("--init-db", action="store_true", help="必要な10テーブルと同期トリガーを準備")
    action.add_argument("--db-counts", action="store_true", help="10テーブルの件数を表示")
    action.add_argument("--repair-dom", action="store_true", help="国内法人テーブルを全件再同期（明示操作のみ）")
    p.add_argument("--cancel-file", type=Path, help=argparse.SUPPRESS)
    action.add_argument("--plan", action="store_true", help="取得計画だけ表示。通信・書き込み・秘密情報入力なし")
    action.add_argument("--check", action="store_true", help="APIとDBの接続確認。テーブル作成なし")
    p.add_argument("--non-interactive", action="store_true", help="秘密情報を対話入力せず環境変数から読む")
    p.add_argument("--verbose", action="store_true", help="日別の確認状況も表示")
    p.add_argument("--version", action="version", version=core.APP_VERSION)
    return p


def flag(config: dict, name: str, default: bool) -> bool:
    """JSON設定の真偽値がboolであることを確認する。"""
    value = config.get(name, default)
    if not isinstance(value, bool):
        raise ValueError(f"{name} は true または false を指定してください。")
    return value


def normalize_codes(value) -> set[str]:
    """指定コードを大文字の集合にそろえ、EDINETコードの形式を検証する。"""
    if isinstance(value, str):
        values = re.split(r"[,\s]+", value.strip())
    elif isinstance(value, list) and all(isinstance(v, str) for v in value):
        values = value
    else:
        raise ValueError("edinet_codes はコードの配列またはカンマ区切り文字列を指定してください。")
    codes = {v.strip().upper() for v in values if v.strip()}
    if not codes or any(not re.fullmatch(r"E[0-9]{5}", c) for c in codes):
        raise ValueError("EDINETコードは E と半角数字5桁で指定してください。")
    return codes


def merge_periods(mode: str, ranges: list[tuple[str, str]], today: date) -> list[core.PeriodSelection]:
    """重複または隣接する指定期間をまとめ、二重走査を避ける。"""
    validated = [core.resolve_period(mode, a, b, today) for a, b in ranges]
    intervals = sorted((p.fiscal_start, p.fiscal_end) if mode == "fiscal" else
                       (p.search_start, p.search_end) for p in validated)
    merged = []
    for start, end in intervals:
        if merged and start <= merged[-1][1] + timedelta(days=1):
            merged[-1] = (merged[-1][0], max(end, merged[-1][1]))
        else:
            merged.append((start, end))
    return [core.resolve_period(mode, a.isoformat(), b.isoformat(), today) for a, b in merged]


def load_settings(args, today: date | None = None) -> Settings:
    """引数に応じて.envまたはJSON設定を読み、実行条件を返す。"""
    today = today or core.japan_today()
    default_env = Path(__file__).resolve().with_name(".env")
    if args.env_file is not None or (args.config is None and default_env.exists()):
        return load_env_settings(args, args.env_file or default_env, today)
    return load_config_settings(args, today)


def load_config_settings(args, today, supplied=None, base=None):
    """JSONとCLIの値を統合し、期間・接続条件・保存条件を検証する。"""
    config = supplied if supplied is not None else {}
    base = base or Path.cwd()
    if args.config:
        path = args.config.expanduser().resolve()
        config = json.loads(path.read_text(encoding="utf-8-sig"))
        base = path.parent
    if not isinstance(config, dict):
        raise ValueError("設定ファイルはJSONオブジェクトにしてください。")
    allowed = {"api_key_env", "postgresql", "edinet_codes", "all_companies", "all_periods", "period_mode",
               "periods", "output_dir", "save_csv", "database_import", "include_corrections",
               "request_interval", "refresh_lists", "master_csv", "load_method", "xbrl"}
    if set(config) - allowed:
        raise ValueError("設定ファイルに未対応の項目があります。APIキー・パスワードは環境変数または対話入力を使用してください。")
    all_companies = args.all_companies or (not args.edinet_codes and flag(config, "all_companies", False))
    if all_companies:
        codes = None
    else:
        codes = normalize_codes(args.edinet_codes if args.edinet_codes is not None else config.get("edinet_codes", []))

    mode = args.period_mode or config.get("period_mode", "submission")
    if mode not in {"submission", "fiscal"}:
        raise ValueError("period_mode は submission または fiscal を指定してください。")
    specified_dates = bool(args.start or args.end or args.period)
    if (args.start is None) != (args.end is None):
        raise ValueError("--start と --end を両方指定してください。")
    if args.period and args.start:
        raise ValueError("--period と --start/--end は併用できません。")
    if args.all_periods and specified_dates:
        raise ValueError("--all-periods と個別の期間指定は併用できません。")
    all_periods = args.all_periods or (not specified_dates and flag(config, "all_periods", False))
    if all_periods:
        if args.period_mode == "fiscal":
            raise ValueError("--all-periods は提出日全期間指定です。決算日は --start/--end で指定してください。")
        periods = [core.resolve_period("available", "", "", today)]
    else:
        if args.period:
            ranges = []
            for value in args.period:
                pair = value.split(":")
                if len(pair) != 2:
                    raise ValueError("--period は YYYY-MM-DD:YYYY-MM-DD で指定してください。")
                ranges.append(tuple(pair))
        elif args.start:
            ranges = [(args.start, args.end)]
        else:
            values = config.get("periods", [])
            if not isinstance(values, list) or not values or any(not isinstance(v, dict) or set(v) != {"start", "end"} for v in values):
                raise ValueError("開始日・終了日、--period、--all-periods のいずれかを指定してください。")
            ranges = [(v["start"], v["end"]) for v in values]
        if any(not isinstance(a, str) or not isinstance(b, str) for a, b in ranges):
            raise ValueError("期間の日付は文字列で指定してください。")
        periods = merge_periods(mode, ranges, today)

    db = dict(host="localhost", port=5432, database="postgres", user="postgres", schema="edinet",
              password_env="EDINET_DB_PASSWORD", sslmode="prefer", sslrootcert="")
    configured_db = config.get("postgresql", {})
    if not isinstance(configured_db, dict) or set(configured_db) - set(db):
        raise ValueError("postgresql の項目が不正です。パスワードは password_env で指定してください。")
    db.update(configured_db)
    for name in ["host", "port", "database", "user", "schema"]:
        if getattr(args, name) is not None:
            db[name] = getattr(args, name)
    if type(db["port"]) is not int or not 1 <= db["port"] <= 65535:
        raise ValueError("PostgreSQLのポートは1～65535の整数で指定してください。")
    for key in ["host", "database", "user", "schema", "password_env", "sslmode"]:
        if not isinstance(db[key], str) or not db[key].strip():
            raise ValueError(f"postgresql.{key} を指定してください。")
    core.validate_schema_name(db["schema"])
    if db["sslmode"] not in {"disable", "allow", "prefer", "require", "verify-ca", "verify-full"}:
        raise ValueError("sslmode の指定が不正です。")
    if not isinstance(db["sslrootcert"], str):
        raise ValueError("sslrootcert はパス文字列で指定してください。")
    if db["sslrootcert"]:
        db["sslrootcert"] = str((base / Path(db["sslrootcert"]).expanduser()).resolve())
    api_env = config.get("api_key_env", "EDINET_API_KEY")
    for name in [api_env, db["password_env"]]:
        if not isinstance(name, str) or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name):
            raise ValueError("環境変数名の指定が不正です。")
    method=config.get("load_method","copy")
    if method not in ("copy","batch"):raise ValueError("load_method はcopyまたはbatchです。")
    save_csv = not args.no_csv and (args.no_database or flag(config, "save_csv", False))
    database_import = not args.no_database and flag(config, "database_import", True)
    if not save_csv and not database_import:
        raise ValueError("CSV保存またはDB登録の少なくとも一方を有効にしてください。")
    interval = args.interval if args.interval is not None else config.get("request_interval", 3.0)
    if isinstance(interval, bool) or not isinstance(interval, (int, float)) or not math.isfinite(interval) or interval < 1:
        raise ValueError("request_interval / --interval は1秒以上の有限の数値にしてください。")
    output = args.output_dir if args.output_dir is not None else config.get("output_dir", "downloaded_csvs")
    master = args.master_csv if args.master_csv is not None else config.get("master_csv", "")
    if not isinstance(output, (str, Path)) or not str(output).strip() or not isinstance(master, (str, Path)):
        raise ValueError("保存先・マスタはパス文字列で指定してください。")
    # コマンドラインの相対パスは実行位置、JSON内は設定ファイル位置を基準にする。
    output_base = Path.cwd() if args.output_dir is not None else base
    master_base = Path.cwd() if args.master_csv is not None else base
    return Settings(codes, periods, (output_base / Path(output).expanduser()).resolve(), save_csv,
                    database_import, args.include_corrections or flag(config, "include_corrections", False),
                    float(interval), args.refresh_lists or flag(config, "refresh_lists", False), db, api_env,
                    (master_base / Path(master).expanduser()).resolve() if master else None,
                    schema_file=args.schema_file.expanduser().resolve() if args.schema_file else None,
                    load_method=method,xbrl=flag(config,"xbrl",True))


ENV_OBJECTS = {key: "PG_TABLE_" + key.upper() for key in core.OBJECT_NAMES}
ENV_OBJECTS["financial_data_view"] = "PG_VIEW_FINANCIAL_DATA"
ENV_DATABASE = dict(host="PGHOST", port="PGPORT", database="PGDATABASE", user="PGUSER",
                    schema="PGSCHEMA", sslmode="PG_SSLMODE", sslrootcert="PG_SSLROOTCERT")
ENV_FLAGS = dict(all_periods="ALL_PERIODS", save_csv="SAVE_CSV", database_import="DATABASE_IMPORT",
                 include_corrections="INCLUDE_CORRECTIONS", refresh_lists="REFRESH_LISTS")
ENV_KEYS = set(ENV_OBJECTS.values()) | set(ENV_DATABASE.values()) | set(ENV_FLAGS.values()) | {
    "EDINET_API_KEY", "PGPASSWORD", "COMPANIES_CSV", "EDINET_CODES", "DB_SCHEMA_FILE",
    "PERIOD_MODE", "START_DATE", "END_DATE", "PERIODS", "OUTPUT_DIR", "REQUEST_INTERVAL", "DB_LOAD_METHOD", "FETCH_XBRL",
}


def load_env_settings(args, path, today):
    """環境変数を優先して.envを読み、会社選択と相対パスを解決する。"""
    path = path.expanduser().resolve()
    values = read_env(path)
    unknown = set(values) - ENV_KEYS
    if unknown:
        raise ValueError(".env に未対応の項目があります: " + ", ".join(sorted(unknown)))
    # 明示的な環境設定を優先するため、同名の環境変数で.envの値を上書きする。
    values.update({key: os.environ[key] for key in ENV_KEYS if key in os.environ})

    def boolean(key, default):
        value = values.get(key, str(default)).lower()
        if value in {"true", "yes", "1", "on"}:
            return True
        if value in {"false", "no", "0", "off"}:
            return False
        raise ValueError(f"{key} には true または false を指定してください。")

    def relative(key, fallback, override=None):
        if override is not None:
            return override.expanduser().resolve()
        name = values.get(key, fallback)
        if not name:
            raise ValueError(f"{key} を指定してください。")
        return (path.parent / Path(name).expanduser()).resolve()

    # ダウンロード済み会社マスタを検証し、対象コードが含まれることを確認する。
    master = relative("COMPANIES_CSV", "EdinetcodeDlInfo.csv", args.master_csv)
    companies = {c.edinet: c for c in core.load_edinet_master(master).companies}
    selection = args.edinet_codes if args.edinet_codes is not None else values.get("EDINET_CODES", "")
    codes = set(companies) if args.all_companies or not selection.strip() else normalize_codes(selection)
    missing = codes - companies.keys()
    if missing:
        raise ValueError("指定したEDINETコードが企業CSVにありません: " + ", ".join(sorted(missing)))

    flags = {name: boolean(key, name == "database_import") for name, key in ENV_FLAGS.items()}
    ranges = []
    if not (args.start is not None or args.end is not None or args.period or args.all_periods or flags["all_periods"]):
        default_period = values.get("PERIODS", "").strip()
        items = default_period.split(",") if default_period else [values.get("START_DATE", "") + ":" + values.get("END_DATE", "")]
        for item in items:
            pair = item.split(":")
            if len(pair) != 2:
                raise ValueError("PERIODS は YYYY-MM-DD:YYYY-MM-DD をカンマ区切りで指定してください。")
            ranges.append(dict(start=pair[0].strip(), end=pair[1].strip()))

    database = {name: values[key] for name, key in ENV_DATABASE.items() if key in values}
    try:
        if "port" in database and args.port is None:
            database["port"] = int(database["port"])
        elif args.port is not None:
            database.pop("port", None)
        interval = args.interval if args.interval is not None else float(values.get("REQUEST_INTERVAL", "3"))
    except ValueError:
        raise ValueError("PGPORT と REQUEST_INTERVAL は数値で指定してください。") from None
    database["password_env"] = "PGPASSWORD"
    cfg = dict(postgresql=database, period_mode=values.get("PERIOD_MODE", "submission"),
               periods=ranges, output_dir=values.get("OUTPUT_DIR", "downloaded_csvs"),
               request_interval=interval, master_csv=str(master), all_companies=True,
               load_method=values.get("DB_LOAD_METHOD","copy"), xbrl=boolean("FETCH_XBRL",True), **flags)
    settings = load_config_settings(args, today, supplied=cfg, base=path.parent)
    sql = relative("DB_SCHEMA_FILE", "database_schema.sql", args.schema_file) if settings.database_import else None
    settings = replace(settings, codes=codes, values=values, companies=companies,
                       schema_file=sql, object_names={k: values[v] for k, v in ENV_OBJECTS.items() if v in values})
    if sql is not None:
        core.render_schema_sql(database_config(settings, ""))
    return settings


def show_plan(settings: Settings) -> None:
    """通信やDB更新を始める前に、取得対象・期間・保存条件を表示する。"""
    if settings.codes is None:
        print("対象: 全提出者（対象の有価証券報告書がある提出者）")
    else:
        codes = sorted(settings.codes)
        print(f"対象企業: {len(codes):,}件 / " + ", ".join(codes[:10]) + (" …" if len(codes) > 10 else ""))
    if settings.master_csv:
        print(f"企業CSV: {settings.master_csv}")
    if settings.schema_file:
        print(f"SQL定義: {settings.schema_file}")
    for index, p in enumerate(settings.periods, 1):
        print(f"期間{index}: 提出日 {p.search_start} ～ {p.search_end} / {(p.search_end-p.search_start).days+1:,}日")
        if p.mode == "fiscal":
            print(f"  決算日フィルター: {p.fiscal_start} ～ {p.fiscal_end}")
    print(f"CSV保存: {settings.save_csv} / DB登録: {settings.database_import} / 訂正: {settings.corrections}")
    print(f"DB登録方式: {settings.load_method} / XBRL補足情報: {settings.xbrl}")
    print(f"保存先: {settings.output} / APIアクセス間隔: {settings.interval:g}秒")
    print("対象はEDINETがCSVを提供している有価証券報告書です。全社・10年分の完全取得を保証する指定ではありません。")


def secret(name: str, label: str, non_interactive: bool, allow_empty: bool = False, values: dict | None = None) -> str:
    """環境変数・設定・対話入力から秘密情報を読み、サンプル値を拒否する。"""
    if name in os.environ:
        value = os.environ[name]
    elif values is not None and name in values:
        value = values[name]
    elif not non_interactive and sys.stdin.isatty():
        value = getpass.getpass(label + ": ")
    else:
        raise ValueError(f"環境変数 {name} を設定してください。対話入力する場合は端末から実行してください。")
    if value.strip() in {"YOUR_EDINET_API_KEY", "YOUR_POSTGRESQL_PASSWORD"}:
        raise ValueError(f"{label} がサンプルのままです。.env を編集してください。")
    if not value.strip() and not allow_empty:
        raise ValueError(f"{label} が空です。")
    return value


def database_config(settings: Settings, password: str) -> core.DBConfig:
    """検証済み設定とパスワードからDB接続設定を組み立てる。"""
    d = settings.database
    return core.DBConfig(d["host"], d["port"], d["database"], d["user"], password, d["schema"],
                         sslmode=d["sslmode"], sslrootcert=d["sslrootcert"],
                         schema_file=settings.schema_file, object_names=settings.object_names,load_method=settings.load_method,xbrl=settings.xbrl)


def run_import(settings: Settings, api_key: str, config: core.DBConfig | None, verbose: bool = False, cancel_file=None) -> int:
    """取得処理の進捗を表示し、成功0・一部失敗2・致命的失敗1・中止130を返す。"""
    companies = settings.companies or {}
    if settings.companies is None and settings.master_csv:
        companies = {c.edinet: c for c in core.load_edinet_master(settings.master_csv).companies}
    settings.output.mkdir(parents=True, exist_ok=True)
    exit_code = 0
    # 複数の取得期間を順に処理し、各期間の終了状態と個別エラーを集計する。
    for index, period in enumerate(settings.periods, 1):
        print(f"実行 {index}/{len(settings.periods)}: {period.search_start} ～ {period.search_end}", flush=True)
        runner = core.ImportRunner()
        worker = threading.Thread(target=runner.run, args=(api_key, period, settings.interval, settings.output,
                    settings.codes, settings.corrections, settings.save_csv, settings.database_import, "all", config,
                    companies, settings.refresh_lists), daemon=False)
        worker.start()
        terminal = None
        last_progress = -10
        interrupted = False
        while worker.is_alive() or not runner.msg_queue.empty():
            if cancel_file and cancel_file.exists():runner.stop_event.set()
            try:
                kind, payload = runner.msg_queue.get(timeout=0.2)
                if kind == "log" or (kind == "status" and verbose):
                    print(core.error_text(payload, config, api_key), flush=True)
                elif kind == "progress" and int(payload) >= last_progress + 10:
                    print(f"進捗: {payload:.0f}%", flush=True)
                    last_progress = int(payload)
                elif kind in {"done", "cancelled", "fatal"}:
                    terminal = (kind, payload)
            except queue.Empty:
                pass
            except KeyboardInterrupt:
                if not interrupted:
                    print("中止要求を受け付けました。現在の通信・トランザクションの終了を待ちます。", flush=True)
                interrupted = True
                runner.stop_event.set()
        worker.join()
        if terminal is None:
            print("処理が予期せず終了しました。", file=sys.stderr)
            return 1
        kind, payload = terminal
        stats = payload if kind == "done" else payload[1]
        print(f"対象書類 {stats['matched']:,} / ダウンロード {stats['downloaded']:,} / "
              f"DB登録 {stats['db_docs']:,} / 財務要素 {stats['facts']:,} / "
              f"処理済み {stats['skipped']:,} / エラー {stats['errors']:,}", flush=True)
        if stats["unavailable"]:
            print(f"CSVなし: {stats['unavailable']:,}（XBRLからの変換はこの版では行いません）", flush=True)
        if kind == "cancelled" or interrupted:
            return 130
        if kind == "fatal":
            print(core.error_text(payload[0], config, api_key), file=sys.stderr)
            return 1
        if stats["errors"]:
            exit_code = 2
    return exit_code


def main(argv=None) -> int:
    """起動引数と設定に従って処理を実行し、終了状態を返す。"""
    args = parser().parse_args(argv)
    config = None
    api_key = ""
    try:
        settings = load_settings(args)
        show_plan(settings)
        if args.plan:
            return 0
        if args.init_db or args.db_counts or args.repair_dom:
            password=secret(settings.database["password_env"],"PostgreSQLパスワード",args.non_interactive,allow_empty=True,values=settings.values)
            config=database_config(settings,password)
            store=core.PostgresStore(config)
            try:
                if args.init_db:
                    store.ensure_schema()
                    print("10テーブル・同期関数・トリガーの準備が完了しました。")
                elif args.repair_dom:
                    store.rebuild_domestic_tables();print("国内法人テーブルの全件再同期が完了しました。")
                else:
                    for name,count in store.table_counts().items():print(f"{name}: {count:,}")
            finally:store.close()
            return 0
        api_key = secret(settings.api_key_env, "EDINET APIキー", args.non_interactive, values=settings.values).strip()
        if settings.database_import:
            password = secret(settings.database["password_env"], "PostgreSQLパスワード（不要な場合は空欄）",
                              args.non_interactive, allow_empty=True, values=settings.values)
            config = database_config(settings, password)
        if args.check:
            client = core.EdinetClient(api_key, settings.interval, threading.Event())
            try:
                client.test_connection()
            finally:
                client.close()
            print("EDINET API: 接続成功")
            if config:
                store = core.PostgresStore(config)
                try:
                    name, _ = store.test_info()
                    print(f"PostgreSQL: 接続成功 ({name})")
                finally:
                    store.close()
            return 0
        return run_import(settings, api_key, config, args.verbose,args.cancel_file)
    except KeyboardInterrupt:
        return 130
    except Exception as error:
        print("エラー: " + core.error_text(error, config, api_key), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
