# 検証状況 / Validation

公開用ソース整理日：2026年12月7日 / アプリ版：1.0.0

## 今回の結果

Linux・Python 3.12.16で76件を収集し、**52件成功・24件スキップ・失敗0件**でした。24件は専用PostgreSQLの接続先未指定によりスキップしたDB結合試験です。全76件成功と読み替えないでください。

The public-source preparation collected 76 tests: **52 passed, 24 database integration tests skipped, no failures**. The skipped tests require a dedicated PostgreSQL test database.

依存関係は同梱のrequirements.txtから仮想環境へ導入しました。直接依存はrequests 2.34.2、psycopg/psycopg-binary 3.3.6、defusedxml 0.7.1です。

## 確認内容

- 模擬APIと人工CSVによる、期間指定、CSV解析、履歴、再実行、中止、秘密情報の非表示。
- num/text分類、数値書式、原表記、XMLのエンティティ展開拒否、XBRL補足の解析。
- GUIから渡すCLI引数と設定の引用符・Windowsパスの往復。GUI実画面の試験ではありません。
- 公開用に会社マスタを除外しても実行できるよう、会社一覧依存の2試験を人工生成データへ変更。
- アプリ本体6ファイルはdocstringを除くASTが元ソースと一致。
- SQL2ファイル、requirements.txt、run_gui.bat、VERSION.txtは元ソースと同一バイト列。

今回の整備はコード説明、設定例、公開ファイル構成の変更です。アプリ本体の計算・登録処理は変更していません。元の添付資料にある別環境での検証報告を、今回の実行結果として流用していません。

## 未実施

- PostgreSQL実サーバーでの今回のDB結合試験。
- 実EDINET APIキーによる取得、長時間・全社・全期間の取込、実データの完全性検証。
- Windows実機、Meiryo UIの日本語表示・画面配置、EXE生成・起動。
- 巨大DBの性能、複数利用者による同時書込み、利用者独自トリガーとの整合。

These checks do not establish Windows acceptance, live API coverage, database integration in this environment, or production-scale performance.

## 再実行

```powershell
.\.venv\Scripts\python.exe -m unittest discover -s tests -v
```

DB結合試験は、専用テストDBへEDINET_TEST_HOST・EDINET_TEST_PORT・EDINET_TEST_DB・EDINET_TEST_USER・EDINET_TEST_PASSWORDを設定すると実行されます。専用スキーマを作成・削除するため、業務DBを指定しないでください。未設定の場合はDB試験をスキップします。
