""".envをテキストとして読み込み、設定値の辞書を返す。

入力はUTF-8の設定ファイル、出力は文字列のキーと値。
シェルの実行・変数展開は行わず、重複キーや不正な引用符を拒否する。
"""
from pathlib import Path
import re


def read_env(path: Path) -> dict[str, str]:
    """設定をシェルとして実行せず、キーの重複と引用符を検証して辞書へ読む。"""
    if not path.is_file():
        raise FileNotFoundError(f"設定ファイルが見つかりません: {path}。 .env.example を .env にコピーしてください。")
    result = {}
    for n, line in enumerate(path.read_text(encoding="utf-8-sig").splitlines(), 1):
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[7:].lstrip()
        # 設定の取り違えを防ぐため、キー形式と重複を確認する。
        key, sep, value = line.partition("=")
        key = key.strip()
        if not sep or not re.fullmatch(r"[A-Z_][A-Z0-9_]*", key) or key in result:
            raise ValueError(f".env の {n} 行目が不正か、項目が重複しています。")
        value = value.strip()
        # パスや#を含む値を保持するため、引用符だけを解釈し、シェル展開は行わない。
        if value.startswith(("'", '"')):
            if value[0] == "'":
                m = re.fullmatch(r"'([^']*)'(?:\s*#.*)?", value)
                if m:
                    value = m[1]
            else:
                m = re.fullmatch(r'"((?:\\["\\]|[^"])*)"(?:\s*#.*)?', value)
                if m:
                    value = re.sub(r'\\(["\\])', r'\1', m[1])
            if not m:
                raise ValueError(f".env の {n} 行目の引用符を確認してください。")
        else:
            value = re.split(r"\s+#", value, maxsplit=1)[0].rstrip()
        result[key] = value
    return result
