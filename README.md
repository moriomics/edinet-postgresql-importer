# EDINET Financial Data DB Importer

**1.0.0 · 開発中 / In development · Windows GUI（日本語UI）・CLI**

## 日本語

EDINET APIが提供する有価証券報告書のCSVを取得し、PostgreSQLの10テーブル構成へ登録するPythonアプリです。

- 数値・文字列を分け、値の原表記を保持します。
- 全CSVの検証後に書類単位で確定し、再実行時は完了記録と実件数を確認します。
- 任意のXBRL取得で、期間・ディメンション・会計基準を補足します。

## English

A Python application that imports CSV files available through the EDINET API for annual securities reports into a ten-table PostgreSQL schema.

- Separates numeric and text values while preserving their original representation.
- Validates all CSVs before committing each document and checks completion records and actual row counts on reruns.
- Optionally enriches periods, dimensions and accounting standards from XBRL.

## 使い方 / Quick start

必要環境 / Requirements: Python 3.10+ with Tkinter, PostgreSQL, an EDINET API key.

1. [公式のEDINETコードリスト](https://disclosure2dl.edinet-fsa.go.jp/searchdocument/codelist/Edinetcode.zip)を取得・展開し、`EdinetcodeDlInfo.csv`をアプリと同じフォルダへ配置します。取得データは同梱していません。  
   Download and extract the official code list, then place its CSV beside the application. Downloaded data are not bundled.
2. Windowsで`run_gui.bat`を実行します。初回は仮想環境・依存関係・`.env`を準備します。  
   On Windows, run `run_gui.bat` to prepare the environment, dependencies and local settings.
3. 接続情報・会社コード・短い期間を設定して保存し、「取得計画」「接続確認」「必要テーブル・同期処理を作成」を確認後、取込を開始します。最初は検証用DBで試してください。  
   Save the connection details, company code and a short date range; review the plan, check connections and prepare the tables before importing. Start with a test database.

CLIで計画のみ確認 / Preview the plan with the CLI:

```powershell
.\.venv\Scripts\python.exe edinet_importer.py --env-file .env --plan
```

詳細 / Details: [操作手順](docs/USAGE.md) · [DB設計](DATABASE_DESIGN.md) · [検証状況](TEST_REPORT.md)

## 注意点 / Notes

- APIの提供範囲・CSV有無に依存し、全社・全年度の完全取得は保証しません。訂正報告書は任意指定です。  
  Coverage depends on API availability and CSV presence; complete coverage of all companies and years is not guaranteed. Amendments are optional.
- `.env`はAPIキーとDBパスワードを平文で保持します。取得データ・履歴・実設定はGitへ登録しないでください。  
  `.env` stores credentials in plain text. Keep real settings, downloaded data and run history out of Git.
- DB準備は同名の同期関数・トリガーを更新します。既存DBへ適用する前にバックアップと検証が必要です。  
  Database setup updates the named synchronization functions and triggers. Back up and test before using an existing database.
- 実EDINET API、Windows実機、長時間・全社取得は今回未検証です。金融庁の公式アプリではありません。  
  Live EDINET API access, Windows operation and long full-company runs were not verified in this preparation. This is not an official FSA application.

## ライセンス / License

アプリ本体のライセンスは未設定です。第三者の表示は[THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)を参照してください。  
No project license is specified. See the third-party notices for dependency information.
