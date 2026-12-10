"""月次キャンセルのコメント（状況／傾向／方針）を「◆CS返金報告_楽天」「◆CS返金報告_Yahoo」へ書き込む。

コメントの文章は comments/YYYY-MM.json に保存したものを使う（文章はAIの自動生成ではなく、
チャットで作成・確認したものを保存している）。

- 対象月の行（A列の月ラベルの行）の I/J/K 列（見出しで特定）に書く。結合セルなので上の行へ書く。
- 既定はドライラン。WRITE=1 のときだけ書き込む。
- すでに値が入っているセルは書き換えない（OVERWRITE=1 のときだけ上書き）。

環境変数: GOOGLE_CREDENTIALS / SALES_KPI_SPREADSHEET_ID / TARGET_MONTH(例 2026-10) / WRITE / OVERWRITE
"""
import json
import os
import sys

import gspread
from google.oauth2.service_account import Credentials

GOOGLE_CREDENTIALS = os.environ["GOOGLE_CREDENTIALS"]
SPREADSHEET_ID = os.environ["SALES_KPI_SPREADSHEET_ID"].strip()
WRITE = os.environ.get("WRITE") == "1"
OVERWRITE = os.environ.get("OVERWRITE") == "1"

TABS = {"楽天": "◆CS返金報告_楽天", "Yahoo": "◆CS返金報告_Yahoo"}
HEADERS = {"状況": "【今月の総括】", "傾向": "【返金・低評価の主な要因】", "方針": "【来月の重点改善】"}


def a1(col, row):
    name = ""
    col += 1
    while col:
        col, rem = divmod(col - 1, 26)
        name = chr(65 + rem) + name
    return f"{name}{row}"


def main():
    raw = os.environ.get("TARGET_MONTH", "").strip()
    if not raw:
        sys.exit("TARGET_MONTH（例 2026-10）を指定してください")
    path = os.path.join(os.path.dirname(__file__), "comments", f"{raw}.json")
    if not os.path.exists(path):
        sys.exit(f"コメントファイルがありません: {path}")
    data = json.load(open(path, encoding="utf-8"))
    month = data["month"]
    print(f"=== コメント書き込み: {month} / {'書き込み' if WRITE else 'ドライラン'} ===")

    creds = Credentials.from_service_account_info(
        json.loads(GOOGLE_CREDENTIALS), scopes=["https://www.googleapis.com/auth/spreadsheets"])
    book = gspread.authorize(creds).open_by_key(SPREADSHEET_ID)

    total = 0
    for key, tab in TABS.items():
        ws = book.worksheet(tab)
        grid = ws.get_all_values(value_render_option="FORMATTED_VALUE")
        header = [c.replace("\n", "").replace(" ", "").replace("　", "") for c in grid[0]]
        cols = {}
        for label, head in HEADERS.items():
            idx = next((i for i, h in enumerate(header) if h.startswith(head.replace(" ", ""))), None)
            if idx is None:
                sys.exit(f"{tab}: 見出し {head} が見つかりません")
            cols[label] = idx

        rows = [i + 1 for i, r in enumerate(grid) if r and r[0].strip() == month]
        if len(rows) != 1:
            sys.exit(f"{tab}: {month} の行が{len(rows)}件見つかりました（1件のはずです）")
        row = rows[0]
        print(f"[{tab}] {month} は {row}行目（I/J/K列は2行結合）")

        updates = []
        for label, col in cols.items():
            cell = a1(col, row)
            current = grid[row - 1][col].strip() if len(grid[row - 1]) > col else ""
            text = data[key][label]
            if current and not OVERWRITE:
                print(f"  {cell} {label}: 既に入力があるためスキップ（{current[:20]}…）")
                continue
            print(f"  {cell} {label}: {text[:40]}…（{len(text)}文字）")
            updates.append({"range": cell, "values": [[text]]})

        if updates and WRITE:
            ws.batch_update(updates, value_input_option="RAW")
            print(f"  → {len(updates)}セル書き込みました")
        total += len(updates)

    if not WRITE:
        print(f"\nドライランのため書き込みません（{total}セル）。WRITE=1 で書き込みます")


if __name__ == "__main__":
    main()
