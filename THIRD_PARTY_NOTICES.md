# 第三者依存ライブラリ

このソース一式には、アプリのPythonソース・設定例・SQL・説明書・人工データを使うテストを含めています。Python本体、PostgreSQLサーバー、依存ライブラリの実装やバイナリは同梱していません。利用者が `pip install -r requirements.txt` で依存ライブラリを取得する構成です。

直接依存はRequests 2.34.2、Psycopg 3.3.6（binary extra）、defusedxml 0.7.1です。RequestsはApache-2.0、Psycopgとpsycopg-binaryはLGPL-3.0です。依存ライブラリのライセンス文は参考として `LICENSES` に収録しています。そこに記載された権利は当該第三者ライブラリに適用され、アプリの自作部分の販売条件を決めるものではありません。

推移的依存のライセンス文も、旧版の配布時に使用した版のものを収録しました。pipが解決する版はPythonやOS、導入時期で変わる場合があります。導入した版のライセンスは各パッケージの配布元でも確認できます。

依存ライブラリ、Python本体、DBサーバーなどを将来同梱する方式へ変更した場合は、その配布物に適用される著作権表示、ライセンス文、ソース提供等の条件を改めて確認してください。この資料はすべての配布方式でのライセンス対応完了を証明するものではありません。

Psycopg公式: https://github.com/psycopg/psycopg

Requests公式: https://github.com/psf/requests

Python公式: https://docs.python.org/3/license.html

PostgreSQL公式: https://www.postgresql.org/about/licence/

## 2026-12-07追加

XBRL解析にdefusedxml 0.7.1（PSF License）を使用します。LICENSES/defusedxml-0.7.1/LICENSEを参照してください。
今回の実行環境の依存版はTEST_REPORT.mdに記載しています。ソースZIPには第三者ライブラリの実装・バイナリを同梱しません。
