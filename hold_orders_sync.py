"""Copy missing Rakuten and Yahoo Alt Offer orders to HOLD一覧."""

import argparse
from collections import Counter
import json
import os
import re
from datetime import datetime
from urllib.parse import urlencode, urljoin, urlsplit

import gspread
from google.oauth2.service_account import Credentials
from playwright.sync_api import sync_playwright


HEADERS = (
    "No", "受注番号", "注文番号", "注文URL", "ケースURL", "商品名", "理由",
    "オリジナル商品の調達可否", "オリジナル商品の調達メモ（12/9時点）",
    "他の仕入先で調達できるか（代替品）", "代替候補・メモ", "連絡した日",
    "連絡方法（メール・電話）", "お客様のお返事・結果", "最終更新者", "最終更新日時",
    "登録仕入先", "元の発注URL", "商品コード", "ショップ", "理由（原文）",
    "予算上限", "ケースID", "ケースステータス",
)
CHANNELS = {"3": "楽天 _ Americana", "12": "Yahoo (new)"}
YAHOO_ORDER = re.compile(r"(Meta Store|American Kitchen)\s*(\d+)", re.I)
CASE_STATUS = "Awaiting Customer Response"
CASE_TYPE = "Alt Offer"


class SyncError(ValueError):
    """An error message that can be shown in Actions logs."""


def order_key(value):
    value = str(value).strip()
    yahoo = YAHOO_ORDER.fullmatch(value)
    return yahoo[2] if yahoo else value


def existing_keys(rows):
    keys = set()
    for row in rows:
        row = row + [""] * max(0, len(HEADERS) - len(row))
        keys.update((kind, value) for kind, value in (
            ("order", order_key(row[1])), ("sale", str(row[2]).strip()),
            ("case", str(row[22]).strip()),
        ) if value)
        for col, pattern, kind in (
            (3, r"/sales/view/(\d+)$", "sale"),
            (4, r"/case-orders/cs-(?:view|edit)/(\d+)$", "case"),
        ):
            match = re.search(pattern, urlsplit(str(row[col]).strip()).path.rstrip("/"))
            if match:
                keys.add((kind, match[1]))
    return keys


def table_by_headers(page, *headers):
    table = page.locator("table")
    for header in headers:
        table = table.filter(has=page.get_by_role("columnheader", name=header, exact=True))
    return table


def fetch_cases(page, base_url, channel):
    params = dict(case_status_id="5", case_type_id="26", sales_account_id=channel)
    url = f"{base_url}/case-orders/cs-index?{urlencode(params)}"
    cases = []
    total = None
    visited = set()
    searched = False
    while url:
        if url in visited:
            raise SyncError("CaseOrders pagination repeated a page")
        visited.add(url)
        response = page.goto(url, wait_until="domcontentloaded")
        if not response or not response.ok or urlsplit(page.url).path != "/case-orders/cs-index":
            raise SyncError("CaseOrders list did not load")
        for field, value in params.items():
            if page.locator(f"select[name='{field}']").input_value() != value:
                raise SyncError(f"CaseOrders filter mismatch: {field}")

        table = table_by_headers(page, "Order Number", "Case Type", "Product")
        details = table.locator('a[href*="/case-orders/cs-view/"]').all()
        body = page.locator("body").inner_text()
        count = re.search(r"Showing\s+([\d,]+)\s+records?\s+out\s+of\s+([\d,]+)\s+total", body, re.I)
        if not details and not cases and not searched:
            # Some sessions only populate results after submitting the visible search form.
            search = page.get_by_role("button", name="SEARCH", exact=True)
            if search.count() == 1:
                print(f"{CHANNELS[channel]}: 検索フォームを再実行")
                search.click()
                page.wait_for_load_state("domcontentloaded")
                url = page.url
                visited.clear()
                searched = True
                continue
        if count:
            page_count, result_total = (int(value.replace(",", "")) for value in count.groups())
            if total is not None and result_total != total:
                raise SyncError("CaseOrders results changed during pagination")
            total = result_total
            if len(details) != page_count:
                raise SyncError("CaseOrders row count does not match the list")
        elif not details:
            empty = re.search(r"\b(?:no (?:matching )?(?:records|results)(?: found)?|0 (?:records|results))\b", body, re.I)
            if not empty or cases:
                raise SyncError(f"CaseOrders result count could not be verified ({CHANNELS[channel]}, tables: {table.count()})")
            total = 0
        for detail in details:
            row = detail.locator("xpath=ancestor::tr[1]")
            cells = row.locator("td").all_inner_texts()
            order_link = row.locator('a[href*="/sales/view/"]')
            order = order_link.inner_text().strip()
            sale_path = urlsplit(order_link.get_attribute("href")).path
            case_path = urlsplit(detail.get_attribute("href")).path
            sale_id = re.fullmatch(r"/sales/view/(\d+)", sale_path)
            case_id = re.fullmatch(r"/case-orders/cs-view/(\d+)", case_path)
            if (not order or not sale_id or not case_id or cells[1].strip() != CASE_STATUS
                    or cells[2].strip() != CASE_TYPE or cells[4].strip() != CHANNELS[channel]):
                raise SyncError("Unexpected CaseOrders result row")
            yahoo = YAHOO_ORDER.fullmatch(order) if channel == "12" else None
            cases.append({
                "case_id": case_id[1], "sale_id": sale_id[1], "order": order,
                "sku": cells[9].strip(), "shop": yahoo[1] if yahoo else CHANNELS[channel],
                "sale_url": urljoin(base_url, sale_path), "case_url": urljoin(base_url, case_path),
            })

        next_link = page.get_by_role("link", name="next >", exact=True)
        href = next_link.get_attribute("href") if next_link.count() else None
        url = urljoin(base_url, href) if href else None
        if url and (urlsplit(url).netloc != urlsplit(base_url).netloc
                    or urlsplit(url).path != "/case-orders/cs-index"):
            raise SyncError("Unexpected next page URL")
    if ((total is not None and len(cases) != total)
            or len({case["case_id"] for case in cases}) != len(cases)):
        raise SyncError("CaseOrders results were incomplete")
    return cases


def contact_days(email_rows):
    dates = set()
    for subject, sent in email_rows:
        if not re.search(r"欠品|品切れ|代替|入荷状況|入荷及び発送予定|alt.?offer|out of stock", subject, re.I):
            continue
        match = re.match(r"\s*(\d{1,2}/\d{1,2}/(?:\d{4}|\d{2}))\b", sent)
        if match:
            value = match[1]
            try:
                dates.add(datetime.strptime(value, "%m/%d/%Y" if len(value.split("/")[-1]) == 4 else "%m/%d/%y"))
            except ValueError:
                continue
    return [f"{date.month}/{date.day}" for date in sorted(dates)]


def checked_open(page, url, expected):
    response = page.goto(url, wait_until="domcontentloaded")
    if not response or not response.ok or not expected.count():
        raise SyncError("Expected order or case detail was not displayed")


def collect_details(page, case):
    product_row = page.get_by_role("row").filter(
        has=page.get_by_role("rowheader", name="Product Detail", exact=True))
    checked_open(page, case["case_url"], page.get_by_role("heading", name=case["case_id"], exact=True))
    name = product_row.locator("td").inner_text().strip() if product_row.count() else ""
    description = page.get_by_role("heading", name="Description", exact=True)
    text = description.evaluate("""heading => {
        const parts = [];
        for (let el = heading.nextElementSibling; el && !/^H[1-6]$/.test(el.tagName); el = el.nextElementSibling) {
            parts.push(el.innerText);
        }
        return parts.join('\\n');
    }""") if description.count() else ""
    reason_match = re.search(r"★\s*([^\n]+)", text)
    raw_reason = reason_match[1].strip() if reason_match else ""
    reason = ""
    if "out of stock" in raw_reason.lower():
        reason = "欠品"
    elif "design changed" in raw_reason.lower():
        reason = "デザイン変更"
    elif "discontinued" in raw_reason.lower():
        reason = "その他（廃番）"
    alt = re.search(r"ALT\s+Item:\s*([^\n]+)", text, re.I)
    budget = re.search(r"Max\s+Budget:\s*\$([\d,]+(?:\.\d{1,2})?)", text, re.I)
    alt_value = alt[1].strip() if alt and not alt[1].lstrip().startswith(("【", "*")) else ""

    checked_open(page, case["sale_url"], page.get_by_role("heading", name="CS Requests", exact=True))
    email_table = table_by_headers(page, "Subject", "Date Sent")
    email_rows = email_table.locator("tbody tr").evaluate_all("""rows => rows.flatMap(row => {
        const headers = [...row.closest('table').querySelectorAll('th')].map(th => th.innerText.trim());
        const subject = row.cells[headers.indexOf('Subject')];
        const sent = row.cells[headers.indexOf('Date Sent')];
        return subject && sent ? [[subject.innerText, sent.innerText]] : [];
    })""")
    return {
        **case, "name": name, "reason": reason, "raw_reason": raw_reason, "alt": alt_value,
        "budget": float(budget[1].replace(",", "")) if budget else "",
        "days": contact_days(email_rows),
    }


def read_rows(sheet):
    rows = sheet.get_all_values()
    if not rows or tuple(rows[0][:len(HEADERS)]) != HEADERS:
        raise SyncError("HOLD一覧 headers do not match")
    return rows


def missing_cases(cases, rows):
    known = existing_keys(rows[1:])
    missing = []
    for case in cases:
        keys = {("case", case["case_id"]), ("sale", case["sale_id"]), ("order", order_key(case["order"]))}
        if not known.intersection(keys):
            missing.append(case)
        known.update(keys)
    return missing


def build_row(case, serial):
    return [serial, case["order"], int(case["sale_id"]), case["sale_url"], case["case_url"],
            case["name"], case["reason"], "", "", "", case["alt"], "\n".join(case["days"]),
            "\n".join("メール" for _ in case["days"]), "", "", "", "", "", case["sku"],
            case["shop"], case["raw_reason"], case["budget"], int(case["case_id"]), CASE_STATUS]


def append_cases(book, sheet, rows, cases):
    serial = max((int(row[0]) for row in rows[1:] if row and row[0].isdigit()), default=0)
    expected = [build_row(case, serial + i) for i, case in enumerate(cases, start=1)]
    row_data = []
    for row in expected:
        cells = []
        for column, value in enumerate(row):
            fmt = {"verticalAlignment": "TOP"}
            if column in {1, 3, 4, 5, 10, 11, 12, 20, 23}:
                fmt["wrapStrategy"] = "WRAP"
            if column == 21:
                fmt["numberFormat"] = {"type": "CURRENCY", "pattern": '"$"#,##0.00'}
            if column in {3, 4, 10} and isinstance(value, str) and value.startswith("https://"):
                fmt["textFormat"] = {"link": {"uri": value}}
            cell = {"userEnteredFormat": fmt}
            if value != "":
                kind = "numberValue" if isinstance(value, (float, int)) else "stringValue"
                cell["userEnteredValue"] = {kind: value}
            cells.append(cell)
        row_data.append({"values": cells})
    book.batch_update({"requests": [{"appendCells": {
        "sheetId": sheet.id, "rows": row_data, "fields": "userEnteredValue,userEnteredFormat",
    }}]})
    actual = sheet.get(f"A{len(rows) + 1}:X", value_render_option="UNFORMATTED_VALUE", pad_values=True)
    if any(row not in actual for row in expected):
        raise SyncError("Could not verify all appended rows; check the sheet before retrying")


def run(write):
    from rakuten_ship_notify import BASE_URL, login

    scope = "https://www.googleapis.com/auth/spreadsheets"
    try:
        account = json.loads(os.environ.get("GOOGLE_CREDENTIALS") or os.environ["GOOGLE_CREDENTIALS_JSON"])
        credentials = Credentials.from_service_account_info(account, scopes=[scope if write else scope + ".readonly"])
    except (KeyError, TypeError, ValueError) as error:
        raise SyncError("Configure valid Google service-account JSON in GOOGLE_CREDENTIALS") from error
    sheet_id = os.environ.get("HOLD_SPREADSHEET_ID", "").strip()
    if not sheet_id:
        raise SyncError("Configure HOLD_SPREADSHEET_ID")
    book = gspread.authorize(credentials).open_by_key(sheet_id)
    sheet = book.worksheet("HOLD一覧")
    rows = read_rows(sheet)
    print(f"Mode: {'write' if write else 'dry-run (read only)'}")
    cases = []
    grouped_cases = {}
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=True)
        page = browser.new_page()
        login(page)
        for channel, label in CHANNELS.items():
            found = fetch_cases(page, BASE_URL, channel)
            print(f"{label}: {len(found)} cases")
            grouped_cases[label] = found
            cases.extend(found)
        pending = [collect_details(page, case) for case in missing_cases(cases, rows)]
        if not write and not pending:
            # A run with no missing orders can still check the live Emails table.
            for label, channel_cases in grouped_cases.items():
                for case in reversed(channel_cases[-5:]):
                    sample = collect_details(page, case)
                    if sample["days"]:
                        print(f"{label}: 登録済み注文のメール取得確認 / {', '.join(sample['days'])}")
                        break
                else:
                    print(f"{label}: 確認した登録済み注文では対象メールなし")
        browser.close()

    rows = read_rows(sheet)
    pending = missing_cases(pending, rows)
    for dates, count in sorted(Counter(tuple(case["days"]) for case in pending).items()):
        print(f"送信日 {', '.join(dates) or '不明'}: {count} 件")
    print(f"未登録: {len(pending)} 件")
    if write and pending:
        append_cases(book, sheet, rows, pending)
        print(f"追記・確認済み: {len(pending)} 件")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--write", action="store_true", help="Actually append rows (default: read only)")
    args = parser.parse_args()
    try:
        run(args.write)
    except Exception as error:
        # Browser exception text can contain the credential-bearing URL from the shared login.
        message = f": {error}" if isinstance(error, SyncError) else ""
        raise SystemExit(f"HOLD sync failed ({type(error).__name__}){message}") from None


if __name__ == "__main__":
    main()
