# 操作手順 / Usage

Japanese setup and operating notes for the Windows GUI and CLI. See the bilingual root README for a short overview.

## 準備

Python 3.10以上とTkinter、PostgreSQLサーバー、EDINET APIキーを用意します。EXEは含みません。GUIは日本語で、Meiryo UIを指定しています。依存関係の導入にはインターネット接続が必要です。

会社マスタは、[EDINETの公式コードリスト](https://disclosure2dl.edinet-fsa.go.jp/searchdocument/codelist/Edinetcode.zip)をダウンロードして展開します。`EdinetcodeDlInfo.csv`をアプリのフォルダに置くか、GUIの「会社マスタCSV」に実際のパスを指定してください。マスタの自動更新機能はありません。

Windowsでは`run_gui.bat`を起動します。初回は仮想環境と依存ライブラリを準備し、`.env.example`から`.env`を作成します。GUIを使わない場合は、自分で仮想環境へ`pip install -r requirements.txt`を実行して設定例をコピーしてください。

## 設定と取得

1. 新規または検証用のDB・スキーマを用意します。
2. 「取得・接続設定」でAPIキー、DBのHost・Port・Database・User・Password・Schemaを設定します。
3. 会社マスタ、対象コード、日付、保存先を確認して「設定を保存」を押します。公開用の設定例は1社を指定しています。これは書類が必ず存在する日付・会社の保証ではありません。
4. 「取得計画」で期間と対象を確認し、「接続確認」を実行します。
5. 「DB構成」の「必要テーブル・同期処理を作成」を実行します。この操作にはスキーマ・テーブル・関数・トリガーの作成権限が必要です。
6. 短い期間から「取得・DB登録開始」を試します。中止は協調的な停止要求で、現在の通信や処理を待つ場合があります。

画面の編集内容は保存後にCLIへ渡されます。同名の環境変数がある場合は環境変数が優先します。`.env`には認証情報も平文で保存されます。共有・公開しないでください。

## 取得範囲

対象は有価証券報告書（書類種別120）、任意で訂正有価証券報告書（130）です。APIの`csvFlag=1`等の公開条件を満たす書類だけを処理します。四半期報告書など全種類の書類を収集するアプリではありません。

`submission`は提出日、`fiscal`は書類全体の`periodEnd`による指定です。財務行ごとの期間はXBRL補足やCSVのコンテキストと区別してください。「全期間」は実行日から約10年の提出日範囲を検索する設定で、全年度の完全性を保証するものではありません。書類の閲覧期間・CSV有無・会社マスタに依存します。

複数期間は`.env`の`PERIODS=2025-06-01:2025-06-30,2026-06-01:2026-06-30`のように指定できます。`EDINET_CODES`が空欄なら会社マスタ全社を対象にします。会社マスタのDB同期自体は、取得対象企業の絞り込みと独立して全件照合します。

訂正報告書は別の書類IDで保持し、訂正前後の自動集約や最新書類の自動選択は行いません。

## 保存と再実行

既定はCOPYによるDB登録ON、CSV保存OFF、XBRL補足ONです。財務値はCSVから登録し、XBRLは期間・ディメンション・会計基準の補足に使います。

CSV保存OFFでは一時フォルダで取得・検証し、処理後に削除します。`OUTPUT_DIR`にはSQLite履歴、一覧キャッシュ、実行結果JSONが残ります。取得データ、マスタ、履歴、実設定を公開用リポジトリへ入れないでください。

全CSVを一時ステージへ読み込み検証した後、書類単位のトランザクションで財務行と完了記録を確定します。途中失敗時はその書類の変更を戻します。会社マスタと書類情報の同期は独立した処理です。

完了記録、解析識別子、実際のnum/text件数が一致すれば財務の再取得・登録をスキップします。XBRL不足だけを理由に、正常登録済み財務行を洗い替えしません。同じ出力先とDBを指定すると履歴を再利用できます。

## DB操作とCLI

```powershell
.\.venv\Scripts\python.exe edinet_importer.py --plan
.\.venv\Scripts\python.exe edinet_importer.py --check
.\.venv\Scripts\python.exe edinet_importer.py --init-db
.\.venv\Scripts\python.exe edinet_importer.py --db-counts
.\.venv\Scripts\python.exe edinet_importer.py
```

`--plan`以外は、操作に応じてAPI通信やDBへの接続・書込みを行います。`--init-db`は同名の同期関数・トリガーを更新します。既存の独自処理を使っているDBには、バックアップと検証用コピーで内容を確認してから適用してください。

`fd_dom_num`と`fd_dom_text`は実テーブルです。通常はトリガーで元の財務テーブルと会社マスタへ追従します。GUIの全件再同期または`--repair-dom`は明示的な保守操作で、この2テーブルを元データから再構築します。通常の起動・取得で全件再同期は行いません。

旧テーブルの自動削除・移行、所有者の強制変更は行いません。旧版の設定やSQLを上書きコピーしないでください。DBの詳細は[DATABASE_DESIGN.md](../DATABASE_DESIGN.md)を参照してください。

## 公式資料

- [EDINET API仕様書と操作ガイド](https://disclosure2dl.edinet-fsa.go.jp/guide/static/disclosure/WZEK0110.html)
- [EDINET FAQ](https://disclosure2dl.edinet-fsa.go.jp/guide/static/disclosure/WZEK0090_001.html)

公式FAQはCSV有無フラグとtype=5の関係を説明しています。認証・提供期間・利用条件等は公式資料の更新を確認してください。
