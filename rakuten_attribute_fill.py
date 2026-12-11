"""楽天の必須商品属性が未入力のとき、商品データから補完するための共通処理。
価格更新（rakuten_price_adjust）と倉庫入れ（case_orders_auto_close）の両方で使う。
外部通信は楽天RMSのみ。AIによる推測は行わない。"""

import time
from copy import deepcopy

import requests

from rakuten_attribute_values import infer_attribute_value

API_INTERVAL = 1.0


def build_required_attribute_patch(item: dict, definitions: list, new_price=None) -> tuple:
    """未入力の必須属性を商品データから補い、不明な場合だけ「-」を使う。

    attributes配列は置き換えになるため、既存の任意属性・値・単位もすべて保持する。
    SKUごとの値を推測してコピーしたり、数値項目へ仮の1を入力したりはしない。
    """
    required = [a for a in definitions if (a.get("properties") or {}).get("rmsMandatoryFlg") is True]
    if not required or any(not a.get("nameJa") for a in required):
        raise ValueError("必須の商品属性定義を確認できません")
    variants = item.get("variants") or {}
    if not variants:
        raise ValueError("variantsが空のため補完できません")
    updates, filled = {}, 0
    for variant_id, variant in variants.items():
        update = {"standardPrice": new_price} if new_price is not None else {}
        attributes = deepcopy(variant.get("attributes") or [])
        changed = False
        for definition in required:
            name = definition["nameJa"]
            matching = [a for a in attributes if a.get("name") == name]
            if not matching:
                matching = [{"name": name, "values": []}]
                attributes.extend(matching)
            for attribute in matching:
                values = attribute.get("values") or []
                if any(value is not None and str(value).strip() for value in values):
                    continue
                value = infer_attribute_value(item, variant, definition, unit=attribute.get("unit"))
                attribute["values"] = [value if value is not None else "-"]
                if not attribute.get("unit") and definition.get("unit"):
                    attribute["unit"] = definition["unit"]
                filled += 1
                changed = True
        if changed:
            update["attributes"] = attributes
        if update:
            updates[variant_id] = update
    if not filled:
        raise ValueError("補完できる未入力の必須属性がありません。RMSで確認してください")
    return {"variants": updates}, filled


def retry_with_required_attributes(url: str, headers: dict, new_price=None, extra_payload=None) -> tuple:
    """属性不足エラー時だけ、最新データを読み直して1回だけ再送する。

    new_priceを指定すれば価格も同時に更新、extra_payload（例: {"hideItem": True}）は
    同じPATCHにそのまま含める。"""
    time.sleep(API_INTERVAL)
    try:
        current = requests.get(url, headers=headers, timeout=30)
    finally:
        time.sleep(API_INTERVAL)
    if current.status_code != 200:
        raise RuntimeError(f"商品の再取得失敗({current.status_code})")
    item = current.json()
    if item.get("hideItem") is True and not (extra_payload or {}).get("hideItem"):
        raise RuntimeError("商品が倉庫に移動したため、自動補完・価格更新を中止しました")
    genre_id = int(item.get("genreId") or 0)
    if genre_id <= 0:
        raise ValueError("genreIdが未設定のため必須属性を取得できません")
    try:
        definition = requests.get(
            f"https://api.rms.rakuten.co.jp/es/2.0/navigation/genres/{genre_id}/attributes/",
            headers=headers, timeout=30,
        )
    finally:
        time.sleep(API_INTERVAL)
    if definition.status_code != 200:
        raise RuntimeError(f"商品属性定義の取得失敗({definition.status_code})。NavigationAPIの利用権限を確認してください")
    data = definition.json()
    if data.get("errors"):
        raise RuntimeError("商品属性定義APIがエラーを返しました")
    payload, filled = build_required_attribute_patch(
        item, (data.get("genre") or {}).get("attributes") or [], new_price,
    )
    payload = {**(extra_payload or {}), **payload}
    return requests.patch(url, headers=headers, json=payload, timeout=30), filled
