"""
社内システム（app.jrcreators.com）で楽天チャネルの注文が発送済みになったら、
発送日・追跡番号・配送会社を楽天RMSへ自動反映する。

処理の流れ:
  1. Playwrightで app.jrcreators.com にログイン（Basic認証 + フォームログインの2段階）
  2. /so-heads を開き、start_date/end_date（created_time範囲、既定で当日から
     CREATED_TIME_LOOKBACK_DAYS日前まで）だけをフォームに入力して1回だけ検索する
     （so_sheets.pyと同じ、実績のある方式。ship_date・sales_account_idのようなURL
     フィルターはbotセッションだと検索結果が常に0件になる既知のクセがあるため使わない。
     詳しくは検証時の会話を参照。1回のログインで検索も1回だけ行う）
  3. 取得したCSVをPython側でフィルタする：order_number単位に集約し、プレフィックスで
     店舗（Americana/Founder）を判定、ship_time列が直近LOOKBACK_DAYS日以内のものだけを
     対象にし、ship_methodを配送会社コードに変換する（対象外・変換不能なものはスキップ）
  4. 店舗ごとに getOrder でまとめて取得し、PackageModelList[].ShippingModelList が
     既に値を持つもの（＝登録済み。-Rの再送注文で手動登録済みの場合も含む）はスキップ
  5. 未登録のものだけ updateOrderShipping で発送情報を登録する
     （送付先が複数ある注文は、全basketIdに同じ発送情報を登録する）
  6. エラー・要確認（未知の配送会社名等）があった場合のみ Chatworkに通知する
"""

import os
import re
import csv
import time
import requests
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo
from urllib.parse import quote
from playwright.sync_api import sync_playwright

from rakuten_coupon_api import auth_headers

# 倉庫・ship_timeの記録はLA（現地）時間のため、対象期間の判定はすべてLA時間基準で行う
# （固定オフセットのJSTと違いLAは夏時間があるため、オフセット固定ではなくZoneInfoを使う）
LA_TZ = ZoneInfo("America/Los_Angeles")
JST = ZoneInfo("Asia/Tokyo")

DRY_RUN = os.environ.get("DRY_RUN", "true").lower() == "true"
# 2026-12-11、追跡番号が数日遅れて入力された注文が、3日の対象期間を過ぎて取り残された事例があり3→7に拡大
# （登録済みの注文はスキップされるので、広げても二重登録にはならない）
LOOKBACK_DAYS = int(os.environ.get("LOOKBACK_DAYS", "7"))  # 当日を含め何日分（ship_time基準）を対象にするか
# created_time（注文日）の検索範囲。発送はたいてい注文の数日〜数週間後になるため、
# LOOKBACK_DAYSより広めに取る必要がある
CREATED_TIME_LOOKBACK_DAYS = int(os.environ.get("CREATED_TIME_LOOKBACK_DAYS", "45"))
# 発送日時が入ってから、追跡番号が空のままこの時間を過ぎた注文を要確認として通知する
NO_TRACKING_ALERT_HOURS = 24
# 「追跡番号が空」の通知を出さない注文（手動対応済みなど）。追跡番号が空のままでも通知しない
NO_TRACKING_ALERT_IGNORE = {
    "296610-20261202-0478523650",  # 2026-12-15 ユーザー指示：通知不要
}
# 楽天への登録が失敗しても、エラー通知を出さない注文（対応済みなど）
REGISTER_ERROR_IGNORE = {
    "296610-20261216-0781327383",  # 2026-12-17 ユーザー指示：楽天側でキャンセル済みのため通知不要
}
# テスト用：指定した場合、この注文番号だけを対象にする（カンマ区切りで複数可）
ONLY_ORDER_NUMBERS = {
    s.strip() for s in os.environ.get("ONLY_ORDER_NUMBERS", "").split(",") if s.strip()
}
# テスト用：処理する件数の上限（登録対象になった注文の数。既登録スキップはカウントしない）
MAX_PER_RUN = int(os.environ.get("MAX_PER_RUN", "0")) or None

# ── 社内システム ──────────────────────────────────
APP_DOMAIN = os.environ["APP_DOMAIN"]
LOGIN_ID_1 = os.environ["LOGIN_ID_1"]
LOGIN_PASS_1 = os.environ["LOGIN_PASS_1"]
LOGIN_ID_2 = os.environ["LOGIN_ID_2"]
LOGIN_PASS_2 = os.environ["LOGIN_PASS_2"]
LOGIN_ID_1_ENC = quote(LOGIN_ID_1, safe="")
LOGIN_PASS_1_ENC = quote(LOGIN_PASS_1, safe="")
LOGIN_URL = f"https://{LOGIN_ID_1_ENC}:{LOGIN_PASS_1_ENC}@{APP_DOMAIN}/"
BASE_URL = f"https://{APP_DOMAIN}"
SO_HEADS_URL = f"https://{LOGIN_ID_1_ENC}:{LOGIN_PASS_1_ENC}@{APP_DOMAIN}/so-heads"

USER_AGENT = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"

# ── 楽天RMS 店舗ごとの認証情報 ────────────────────
# 遅延読み込みにしている。login/collect_shipped_ordersはこの認証情報を使わないため、
# yahoo_ship_notify.pyがそれらだけを再利用する際にRAKUTEN_RMS_*の設定を不要にするため
# （2026-08-26、モジュールimport時点でos.environ[...]するとYahoo側にも必須になってしまう問題を修正）
def get_rakuten_stores() -> dict:
    return {
        "americana": {
            "service_secret": os.environ["RAKUTEN_RMS_SERVICE_SECRET_1"],
            "license_key": os.environ["RAKUTEN_RMS_LICENSE_KEY_1"],
        },
        "founder": {
            "service_secret": os.environ["RAKUTEN_RMS_SERVICE_SECRET_2"],
            "license_key": os.environ["RAKUTEN_RMS_LICENSE_KEY_2"],
        },
    }

# 注文番号のプレフィックスから店舗を判定する
ORDER_PREFIX_TO_STORE = {
    "296610": "americana",
    "374383": "founder",
}

ORDER_BASE = "https://api.rms.rakuten.co.jp/es/2.0/order"
ORDER_API_VERSION = 10

# ship_method（社内システムの表記）→ 楽天の配送会社コード
CARRIER_CODES = {
    "Sagawa CDS": "1002",
    "ePacket": "1024",
    "Yamato Nekopos": "1001",
    "Yamato Over Size": "1001",  # 楽天のdeliveryCompanyは運送会社単位のコードのため、ヤマトはサービス種別によらず同じ1001
}

# 2026-09-10、社内システムのship_method欄は出荷後に配送業者が変更されても更新が
# 追いつかないことがあり、実データ12,046件を集計したところ追跡番号の先頭文字は
# 配送業者ごとにほぼ完全に一意だった（Sagawa CDS=5が5933/5934件、
# Yamato Nekopos=2が371/371件、ePacket=Lが627/627件）。詳細はyahoo_ship_notify.pyの
# 同日コメント参照。ship_methodより確定後の追跡番号の方が実態を反映しているとみて、
# 先頭文字による判定を優先する。
TRACKING_PREFIX_TO_CARRIER = {
    "5": "Sagawa CDS",
    "2": "Yamato Nekopos",
    "L": "ePacket",
}


CARRIER_CODES["Japan Post"] = "1003"  # 国内の日本郵便（楽天のdeliveryCompanyは運送会社単位のコード）

# 2026-10-15、社内システムは、Service Levelが「None」の注文の追跡番号の後ろに実際の配送方法を
# 「266023194791 [日本郵便]」の形で付けるようになった（CSVのtracking_num列にも同じ形で入る）。
# 追跡番号の先頭文字による推測（上記）は、この明示された配送方法より優先度が低い
# （実例: 先頭が2の日本郵便。推測ではヤマト扱いになり誤っていた）。
CARRIER_LABEL_TO_SHIP_METHOD = {
    "日本郵便": "Japan Post",
    "佐川急便": "Sagawa CDS",
    "ヤマト運輸": "Yamato Nekopos",
}


def split_tracking_label(raw: str):
    """"266023194791 [日本郵便]" → ("266023194791", "日本郵便")。[ ]が無ければ (元の値, "")。"""
    raw = (raw or "").strip()
    m = re.match(r"^(.*?)\s*\[([^\]]+)\]\s*$", raw)
    if not m:
        return raw, ""
    return m.group(1).strip(), m.group(2).strip()


def resolve_ship_method_from_tracking(tracking_num: str, fallback_ship_method: str, explicit: bool = False) -> str:
    """追跡番号の先頭文字から配送業者を判定する。既知のパターンに合致しなければ
    社内システムのship_method欄（fallback_ship_method）をそのまま使う。
    explicit=True（追跡番号の後ろに配送方法が明記されている）場合は、推測せずそのまま使う。"""
    if explicit:
        return fallback_ship_method
    prefix = tracking_num.strip()[:1] if tracking_num else ""
    return TRACKING_PREFIX_TO_CARRIER.get(prefix, fallback_ship_method)

CW_TOKEN = os.environ.get("CW_TOKEN", "")
CW_ROOM_ID = os.environ.get("CW_ROOM_ID") or "60101971"
CW_ASSIGNEE_ID = "2618849"  # Ryo Higuchiさん（[To:2618849]と同じアカウントID）
CW_MENTION = "[To:2618849]Ryo Higuchiさん"
CW_TITLE = "楽天出荷通知の自動反映でエラー・要確認がありました"


# ══ Chatwork 通知 ═════════════════════════════════
def post_chatwork_task(room_id: str, to_ids: str, body: str):
    if not room_id or not to_ids or not CW_TOKEN:
        print("  Chatworkルームid/担当者id/トークンが未指定のためタスクを作成しません。")
        return
    try:
        res = requests.post(
            f"https://api.chatwork.com/v2/rooms/{room_id}/tasks",
            headers={"X-ChatWorkToken": CW_TOKEN},
            data={"body": body, "to_ids": to_ids},
            timeout=30,
        )
        print(f"  Chatworkタスク作成: status={res.status_code}")
        if res.status_code >= 400:
            print(f"    {res.text[:300]}")
    except Exception as e:
        print(f"  Chatworkタスク作成に失敗しました: {e}")


def build_report(unmapped_carriers: list, errors: list, auth_error_stores: list = None,
                 bundled_orders: list = None, no_tracking_orders: list = None) -> str:
    """
    2026-09-14、エラー件数が多い時（例：APIキー失効で全件エラー）に注文番号を
    1件ずつ列挙するとChatworkの本文が長すぎて投稿自体が失敗する事象を確認
    （status=400、1156件エラー時）。件数だけ分かれば実行ログで詳細を確認できるため、
    注文番号の一覧は出さず件数のみ報告する。
    auth_error_storesが指定されていれば、APIキー失効（401 Un-Authorised）と
    分かっているので、原因を明示して更新を促す文言を出す（同日、原因特定に
    手間取ったため追加）。
    """
    lines = [CW_MENTION, f"[info][title]{CW_TITLE}[/title]", ""]
    if auth_error_stores:
        stores_label = "、".join(auth_error_stores)
        lines.append(f"■ APIキー認証エラー: {stores_label}店舗")
        lines.append("楽天RMSのService Secret / License Keyが失効している可能性があります。ライセンスキーを更新してください。")
        lines.append("")
    if unmapped_carriers:
        lines.append(f"■ 未知の配送会社名（要マッピング追加）: {len(unmapped_carriers)}件")
        lines.append("")
    if no_tracking_orders:
        lines.append(f"■ 発送済みになってから{NO_TRACKING_ALERT_HOURS}時間以上たつのに追跡番号が空の注文: {len(no_tracking_orders)}件")
        lines.append("社内システムで追跡番号を入力してください（入力後、次の実行で自動的に楽天へ登録されます）")
        for o in no_tracking_orders[:10]:
            lines.append(f"  {o['order_number']}（発送日時: {o['ship_time']}）")
        if len(no_tracking_orders) > 10:
            lines.append(f"  ほか{len(no_tracking_orders) - 10}件")
        lines.append("")
    if bundled_orders:
        lines.append(f"■ 追跡番号が数字ではない（例: 「同梱」）ため楽天へ送っていません。同梱先の追跡番号をRMSで手動登録してください: {len(bundled_orders)}件")
        for o in bundled_orders[:10]:
            lines.append(f"  {o['order_number']}（追跡番号欄: {o['tracking_num']}）")
        if len(bundled_orders) > 10:
            lines.append(f"  ほか{len(bundled_orders) - 10}件")
        lines.append("")
    if errors:
        lines.append(f"■ エラー: {len(errors)}件")
        lines.append("詳細はGitHub Actionsの実行ログを確認してください。")
        lines.append("")
    lines.append("[/info]")
    return "\n".join(lines)


# ══ 社内システム：CSV取得 ═════════════════════════
def login(page):
    print("社内システムにログイン中...")
    page.goto(LOGIN_URL, wait_until="networkidle")
    page.click('a:has-text("Login"), button:has-text("Login")')
    page.wait_for_load_state("networkidle")
    page.fill('input[name="username"]', LOGIN_ID_2)
    page.fill('input[type="password"]', LOGIN_PASS_2)
    page.click('button[type="submit"], input[type="submit"]')
    page.wait_for_load_state("networkidle")
    print("ログイン完了")


def fetch_recent_orders(page, context, start_date: str, end_date: str):
    """created_time範囲でso-headsを検索し、(ヘッダー行, データ行のリスト) を返す。
    データが無ければ (None, [])。

    so_sheets.pyの_fetch_so_rangeと同じ、実績のある方式（フォームにstart_date/end_date
    だけを入力してSearch）。ship_date・sales_account_idのようなURLフィルターはbotセッション
    だと検索結果が常に0件になることを確認済みのため使わない。
    """
    for attempt in range(1, 4):  # 最大3回
        try:
            page.goto(SO_HEADS_URL, wait_until="networkidle")
            page.wait_for_timeout(2000)

            page.locator('input[name="start_date"]').first.fill(start_date)
            page.locator('input[name="end_date"]').first.fill(end_date)
            page.click('button:has-text("Search"), input[value="Search"]')
            page.wait_for_load_state("networkidle")
            page.wait_for_timeout(2000)

            # so_sheets.pyと同じLocator方式でhrefを取得する（Playwrightの自動待機が効く。
            # page.evaluate()での即時JS評価は、結果テーブルの描画が完了する前に実行されて
            # href未取得のまま「0件」と誤判定することがあると判明したため使わない）
            download_link = page.locator('a:has-text("Download"), button:has-text("Download")').first
            href = download_link.get_attribute("href")
            if not href:
                print(f"  {start_date}〜{end_date}: Downloadリンクが見つかりません（該当データ無しの可能性）")
                return None, []
            download_url = f"https://{APP_DOMAIN}{href}" if href.startswith("/") else href

            cookie_dict = {c["name"]: c["value"] for c in context.cookies()}
            response = requests.get(
                download_url,
                cookies=cookie_dict,
                headers={"User-Agent": USER_AGENT},
                auth=(LOGIN_ID_1, LOGIN_PASS_1),
            )
            if response.status_code != 200:
                raise Exception(f"CSVダウンロード失敗 status={response.status_code}")

            text = response.content.decode("utf-8-sig", errors="replace")
            rows = list(csv.reader(text.splitlines()))
            if not rows:
                return None, []
            return rows[0], rows[1:]
        except Exception as e:
            if attempt == 3:
                raise
            wait = 15 * attempt
            print(f"  通信エラー、{wait}秒後に再試行 ({attempt}/3): {e}")
            time.sleep(wait)


def collect_shipped_orders(page, context) -> list:
    """created_time範囲でCSVを取得し、ship_timeが直近LOOKBACK_DAYS日以内の注文を
    order_number単位に集約したリストを返す。
    各要素: {"order_number": ..., "shop_name": ..., "ship_method": ..., "tracking_num": ..., "ship_time": ...}
    （shop_nameは楽天版では未使用。yahoo_ship_notify.pyが店舗判定に使う）
    """
    today = datetime.now(LA_TZ).date()
    start_date = (today - timedelta(days=CREATED_TIME_LOOKBACK_DAYS)).strftime("%Y-%m-%d")
    end_date = today.strftime("%Y-%m-%d")

    print(f"取得中: created_time {start_date} 〜 {end_date}")
    header, rows = fetch_recent_orders(page, context, start_date, end_date)
    if not header:
        return []
    print(f"  取得: {len(rows)}行")

    cutoff = datetime.now(LA_TZ).replace(tzinfo=None) - timedelta(days=LOOKBACK_DAYS)
    seen = {}
    for row in rows:
        if not any(row):
            continue
        record = dict(zip(header, row))
        order_number = record.get("order_number", "").strip()
        if not order_number or order_number in seen:
            continue
        ship_time = record.get("ship_time", "").strip()
        ship_dt = parse_ship_datetime(ship_time)
        if ship_dt is None or ship_dt < cutoff:
            continue
        tracking_num, carrier_label = split_tracking_label(record.get("tracking_num", ""))
        ship_method = record.get("ship_method", "").strip()
        if carrier_label:
            ship_method = CARRIER_LABEL_TO_SHIP_METHOD.get(carrier_label, carrier_label)
        seen[order_number] = {
            "order_number": order_number,
            "shop_name": record.get("shop_name", "").strip(),
            "ship_method": ship_method,
            "tracking_num": tracking_num,
            "carrier_label": carrier_label,
            "ship_time": ship_time,
        }
    return list(seen.values())


def parse_ship_datetime(ship_time: str):
    """CSVの ship_time（例 "2/4/26, 11:43 AM"）をdatetimeに変換する。失敗時はNone。"""
    try:
        return datetime.strptime(ship_time.strip(), "%m/%d/%y, %I:%M %p")
    except Exception:
        return None


def parse_ship_date(ship_time: str) -> str:
    """CSVの ship_time からLA時間の YYYY-MM-DD を返す（他モールでも使用）。"""
    dt = parse_ship_datetime(ship_time)
    if dt is not None:
        return dt.strftime("%Y-%m-%d")
    return datetime.now(LA_TZ).strftime("%Y-%m-%d")


def to_rakuten_ship_date(ship_time: str) -> str:
    """LA時間の出荷時刻を、楽天へ送る日本時間の発送日（YYYY-MM-DD）に変換する。

    LAの日付をそのまま送ると、日本の注文日より前の日付になり、
    updateOrderShipping が ERROR_107 を返すことがある。日付の上書きや
    今日への置き換えはせず、実際の出荷時刻を日本時間に変換する。
    """
    dt = parse_ship_datetime(ship_time)
    if dt is None:
        raise ValueError("ship_timeを解釈できないため、発送日を決められません")
    return dt.replace(tzinfo=LA_TZ).astimezone(JST).strftime("%Y-%m-%d")


def resolve_store(order_number: str):
    for prefix, store in ORDER_PREFIX_TO_STORE.items():
        if order_number.startswith(prefix):
            return store
    return None


def api_order_number(order_number: str) -> str:
    """社内システムの注文番号から、楽天RMS APIに渡せる実際の注文番号を求める。

    再送注文は社内システム側で末尾に -R, -R2 のような接尾辞が付き、分割発送注文は
    -A, -B, -C のような接尾辞が付くが、これらは楽天RMS上に存在しない番号で
    getOrder/updateOrderShippingがエラーになる（2026-09-03、-B付き注文1件が原因で
    同じバッチの他の全注文まで「見つかりません」になる事象が発生。getOrderは
    100件まとめてのバッチ呼び出しのため、1件でも書式不正があるとバッチ全体が失敗する）。
    実際の楽天注文はあくまで接尾辞なしの元注文なので、それを取り除いた番号でAPIを呼ぶ
    （1回の実行で同じ元注文の複数分割・再送分が同時に対象になることはない前提）。
    """
    return re.sub(r"-[A-Z]\d*$", "", order_number)


class RMSAuthError(RuntimeError):
    """楽天RMS APIキー（Service Secret / License Key）が無効な場合に送出する。
    2026-09-14、License Key失効時に全件が401 Un-Authorisedになり、1件ずつの
    無駄な再試行（1000件超）とChatwork本文の肥大化（投稿失敗）を招いたため、
    401検知時は即座にこの例外を送出して呼び出し側で店舗単位のエラーとして扱う。"""


def _is_auth_error(res: requests.Response) -> bool:
    return res.status_code == 401 or "Un-Authorised" in res.text or "ES01-01" in res.text


# ══ 楽天RMS 受注管理API ═══════════════════════════
def get_orders(headers: dict, order_numbers: list) -> dict:
    """getOrderをまとめて呼び、{orderNumber: OrderModel} を返す。

    バッチ（最大100件）内に1件でも書式不正等の注文番号があると、楽天API側は
    バッチ全体をエラーにして返す（2026-09-03、分割発送の-B接尾辞が原因で同じ
    バッチの他の全注文まで巻き添えで「見つかりません」になる事象が発生）。
    バッチが失敗した場合は1件ずつ再試行し、本当に問題のある注文番号だけを
    エラーとして扱う。ただし401（APIキー失効等）は全件同じ理由で失敗するのが
    確実なので、1件ずつの無駄な再試行はせずRMSAuthErrorを即座に送出する。
    """
    result = {}
    for i in range(0, len(order_numbers), 100):
        batch = order_numbers[i:i + 100]
        res = requests.post(
            f"{ORDER_BASE}/getOrder/",
            headers={**headers, "Content-Type": "application/json; charset=utf-8"},
            json={"orderNumberList": batch, "version": ORDER_API_VERSION},
            timeout=30,
        )
        if res.status_code == 200:
            data = res.json()
            for order in data.get("OrderModelList", []) or []:
                result[order.get("orderNumber")] = order
            continue

        if _is_auth_error(res):
            raise RMSAuthError(f"status={res.status_code} {res.text[:300]}")

        print(f"  getOrder失敗: status={res.status_code} {res.text[:300]}")
        print(f"  バッチ内の{len(batch)}件を1件ずつ再試行します。")
        for order_number in batch:
            res_single = requests.post(
                f"{ORDER_BASE}/getOrder/",
                headers={**headers, "Content-Type": "application/json; charset=utf-8"},
                json={"orderNumberList": [order_number], "version": ORDER_API_VERSION},
                timeout=30,
            )
            if res_single.status_code != 200:
                print(f"    {order_number}: getOrder失敗 status={res_single.status_code} {res_single.text[:200]}")
                continue
            data_single = res_single.json()
            for order in data_single.get("OrderModelList", []) or []:
                result[order.get("orderNumber")] = order
    return result


def update_order_shipping(headers: dict, order_number: str, basket_id, delivery_company: str,
                           shipping_number: str, shipping_date: str):
    body = {
        "orderNumber": order_number,
        "BasketidModelList": [{
            "basketId": basket_id,
            "ShippingModelList": [{
                "deliveryCompany": delivery_company,
                "shippingNumber": shipping_number,
                "shippingDate": shipping_date,
            }],
        }],
    }
    res = requests.post(
        f"{ORDER_BASE}/updateOrderShipping/",
        headers={**headers, "Content-Type": "application/json; charset=utf-8"},
        json=body,
        timeout=30,
    )
    if res.status_code != 200:
        return False, f"status={res.status_code} {res.text[:300]}"
    data = res.json()
    messages = data.get("MessageModelList", []) or []
    errors = [m for m in messages if m.get("messageType") == "ERROR"]
    if errors:
        return False, "; ".join(m.get("message", "") for m in errors)
    return True, ""


# ══ メイン ════════════════════════════════════════
def main():
    print("=== 楽天 出荷通知 自動反映 開始 ===")
    if DRY_RUN:
        print("※ DRY RUN モード：updateOrderShippingは呼びません")

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        try:
            context = browser.new_context(
                viewport={"width": 1800, "height": 900},
                device_scale_factor=2,
                user_agent=USER_AGENT,
            )
            page = context.new_page()
            login(page)
            orders = collect_shipped_orders(page, context)
        finally:
            browser.close()

    print(f"取得した発送済み注文（重複除去後）: {len(orders)}件")

    if ONLY_ORDER_NUMBERS:
        orders = [o for o in orders if o["order_number"] in ONLY_ORDER_NUMBERS]
        print(f"ONLY_ORDER_NUMBERS指定により絞り込み: {len(orders)}件（対象: {sorted(ONLY_ORDER_NUMBERS)}）")
        for o in orders:  # 単発調査用：社内システム側の値を出す
            print(f"  社内システム側: {o['order_number']} ship_time={o['ship_time']!r} "
                  f"tracking={o['tracking_num']!r} ship_method={o['ship_method']!r} label={o.get('carrier_label')!r}")

    by_store = {"americana": [], "founder": []}
    ignored_store = 0
    missing_info = 0
    unmapped_carriers = []
    bundled_orders = []
    no_tracking_orders = []
    errors = []
    now_la = datetime.now(LA_TZ).replace(tzinfo=None)

    for o in orders:
        if not o["tracking_num"]:
            missing_info += 1
            # 発送日時が入っているのに追跡番号が空のまま一定時間たった楽天注文は、要確認として通知する
            # （黙ってスキップすると、後から番号が入った時に対象期間を過ぎて取り残される恐れがある）
            ship_dt = parse_ship_datetime(o["ship_time"])
            if (o["order_number"] not in NO_TRACKING_ALERT_IGNORE
                    and resolve_store(o["order_number"]) is not None and ship_dt is not None
                    and now_la - ship_dt >= timedelta(hours=NO_TRACKING_ALERT_HOURS)):
                no_tracking_orders.append(o)
            continue
        # 追跡番号欄に「同梱」など数字・英字以外（日本語等）が入っている注文は、
        # 楽天が「入力できない文字」で拒否するため送らない。楽天側で未登録のものだけ
        # 要確認として通知する（手動でRMSに登録済みなら、通常の「登録済み」として無視される）。
        # （2026-12-11、296610-20261206-0297225165で発生）。
        if not o["tracking_num"].isascii():
            bundle_store = resolve_store(o["order_number"])
            if bundle_store is None:
                ignored_store += 1
                continue
            o["bundled"] = True
            o["delivery_company"] = ""
            o["shipping_date"] = ""
            by_store[bundle_store].append(o)
            continue
        store = resolve_store(o["order_number"])
        if store is None:
            ignored_store += 1
            continue
        resolved_ship_method = resolve_ship_method_from_tracking(
            o["tracking_num"], o["ship_method"], explicit=bool(o.get("carrier_label")))
        if not resolved_ship_method or resolved_ship_method.strip().lower() == "none":
            # ship_methodが未設定（空文字、または文字列"None"）の場合はSagawa CDSとして扱う
            code = CARRIER_CODES["Sagawa CDS"]
        else:
            code = CARRIER_CODES.get(resolved_ship_method)
            if code is None:
                unmapped_carriers.append(o)
                continue
        o["delivery_company"] = code
        try:
            o["shipping_date"] = to_rakuten_ship_date(o["ship_time"])
        except ValueError as e:
            errors.append({"order_number": o["order_number"], "message": str(e)})
            continue
        by_store[store].append(o)

    print(f"対象外（店舗判定不能）: {ignored_store}件 / 情報不足: {missing_info}件 / "
          f"配送会社名未マッピング: {len(unmapped_carriers)}件 / 追跡番号が空のまま{NO_TRACKING_ALERT_HOURS}時間以上: {len(no_tracking_orders)}件")

    auth_error_stores = []
    registered = 0
    skipped_already = 0
    not_found = 0

    rakuten_stores = get_rakuten_stores()
    for store, targets in by_store.items():
        if not targets:
            continue
        print(f"\n--- {store}（{len(targets)}件） ---")
        headers = auth_headers(**rakuten_stores[store])
        order_numbers = [api_order_number(t["order_number"]) for t in targets]
        try:
            order_map = get_orders(headers, order_numbers)
        except RMSAuthError as e:
            print(f"  APIキー認証エラー、{store}店舗はスキップします: {e}")
            auth_error_stores.append(store)
            continue

        for t in targets:
            if MAX_PER_RUN is not None and registered >= MAX_PER_RUN:
                print(f"  MAX_PER_RUN={MAX_PER_RUN}に達したため、残りは今回スキップします。")
                break

            order = order_map.get(api_order_number(t["order_number"]))
            if order is None:
                not_found += 1
                errors.append({"order_number": t["order_number"], "message": "getOrderで見つかりませんでした"})
                continue

            packages = order.get("PackageModelList", []) or []
            if not packages:
                errors.append({"order_number": t["order_number"], "message": "PackageModelListが空です"})
                continue

            for pkg in packages:
                basket_id = pkg.get("basketId")
                existing = pkg.get("ShippingModelList") or []
                if existing:
                    skipped_already += 1
                    print(f"  {t['order_number']} (basket {basket_id}): 登録済みのためスキップ")
                    if ONLY_ORDER_NUMBERS:
                        # 単発調査用：楽天側に実際に入っている発送情報を出す
                        print(f"    楽天側の登録内容: {existing} / 注文ステータス(progress): {order.get('orderProgress')}")
                    continue

                if t.get("bundled"):
                    # 同梱など追跡番号が数字でない注文は送らない（楽天側で未登録の場合のみここに来る）
                    print(f"  {t['order_number']} (basket {basket_id}): 追跡番号「{t['tracking_num']}」のため送信せず要確認")
                    if t not in bundled_orders:
                        bundled_orders.append(t)
                    continue

                if DRY_RUN:
                    print(f"  【DRY RUN】{t['order_number']} (basket {basket_id}): "
                          f"{t['ship_method']}({t['delivery_company']}) / {t['tracking_num']} / {t['shipping_date']}")
                    registered += 1
                    continue

                ok, message = update_order_shipping(
                    headers, api_order_number(t["order_number"]), basket_id,
                    t["delivery_company"], t["tracking_num"], t["shipping_date"],
                )
                if ok:
                    registered += 1
                    print(f"  {t['order_number']} (basket {basket_id}): 登録成功")
                elif t["order_number"] in REGISTER_ERROR_IGNORE:
                    # 対応済みの注文は、エラーとして通知しない（ログにだけ残す）
                    print(f"  {t['order_number']} (basket {basket_id}): 登録失敗（通知対象外に指定済み）{message}")
                else:
                    errors.append({"order_number": t["order_number"], "message": message})
                    print(f"  {t['order_number']} (basket {basket_id}): 登録失敗 {message}")
                    # 「入力できない文字」系のエラー調査用に、実際に送った値を出す（追跡番号は秘密情報ではない）
                    print(f"    送信値: shippingNumber={t['tracking_num']!r} "
                          f"carrier_label={t.get('carrier_label')!r} deliveryCompany={t['delivery_company']!r} "
                          f"shippingDate={t['shipping_date']!r}")

    print(f"\n=== 完了: 登録{registered}件 / 既登録スキップ{skipped_already}件 / "
          f"注文見つからず{not_found}件 / エラー{len(errors)}件 / 要確認{len(unmapped_carriers) + len(bundled_orders) + len(no_tracking_orders)}件 ===")

    if unmapped_carriers or errors or auth_error_stores or bundled_orders or no_tracking_orders:
        post_chatwork_task(CW_ROOM_ID, CW_ASSIGNEE_ID,
                           build_report(unmapped_carriers, errors, auth_error_stores, bundled_orders,
                                        no_tracking_orders))
    else:
        print("エラー・要確認とも無かったため、Chatworkへは通知しません。")

    print("=== 楽天 出荷通知 自動反映 完了 ===")


if __name__ == "__main__":
    main()
