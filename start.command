#!/bin/bash
# ダブルクリックで起動 → ブラウザが開く。終わるときはこのウィンドウを閉じる。
DIR="$(cd "$(dirname "$0")" && pwd)"

# 初回だけ: 似てる画像チェック用の Pillow を専用環境(.venv)に入れる
if [ ! -x "$DIR/.venv/bin/python" ]; then
  echo "初回セットアップ中（Pillow をインストール）…"
  python3 -m venv "$DIR/.venv" && "$DIR/.venv/bin/pip" install -q -r "$DIR/requirements.txt" \
    || echo "※ セットアップに失敗。似てる画像チェック以外は使えるよ"
fi
PY="$DIR/.venv/bin/python"
[ -x "$PY" ] || PY=python3

# 前回のビューアが残っていたら止めてから起動する
pkill -f "$DIR/server.py" 2>/dev/null && sleep 0.5
(sleep 1; open http://127.0.0.1:8765) &
"$PY" "$DIR/server.py"
