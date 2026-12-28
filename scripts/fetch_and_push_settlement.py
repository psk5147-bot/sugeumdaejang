# -*- coding: utf-8 -*-
"""
화천이티씨 - 정산내역 자동 수집 → 수금대장(Firestore) 자동 반영 스크립트

GitHub Actions에서 매일 자동 실행됩니다. (Secrets에서 키값을 읽어옵니다)
로컬에서 직접 실행하려면 아래 환경변수를 미리 설정해야 합니다:
  NAVER_CLIENT_ID, NAVER_CLIENT_SECRET,
  COUPANG_ACCESS_KEY, COUPANG_SECRET_KEY, COUPANG_VENDOR_ID,
  FIREBASE_SERVICE_ACCOUNT (JSON 문자열 전체)
"""

import base64
import bcrypt
import hashlib
import hmac
import json
import os
import sys
import time
import datetime
import requests
import firebase_admin
from firebase_admin import credentials, firestore

NAVER_TOKEN_URL = "https://api.commerce.naver.com/external/v1/oauth2/token"
COUPANG_DOMAIN = "https://api-gateway.coupang.com"


def env(name):
    v = os.environ.get(name)
    if not v:
        print(f"환경변수 {name} 가 설정되지 않았습니다.")
        sys.exit(1)
    return v


# ---------- Firebase ----------

def init_firestore():
    sa_json = env("FIREBASE_SERVICE_ACCOUNT")
    cred = credentials.Certificate(json.loads(sa_json))
    if not firebase_admin._apps:
        firebase_admin.initialize_app(cred)
    return firestore.client()


# 현재 장부 문서. 이름만 "2026"이고, 해가 바뀌어도 수금대장 앱은 같은 문서를 계속 씁니다.
# (지난해 장부는 앱이 archive_연도 문서로 따로 보관합니다. 연도별 문서를 새로 만들지 않습니다)
LIVE_DOC = os.environ.get("LEDGER_DOC") or "2026"
ARCHIVE_PREFIX = "archive_" if LIVE_DOC == "2026" else f"tar_{LIVE_DOC}_"


def get_year_doc(db, year=None):
    return db.collection("soogeum").document(LIVE_DOC)


def load_archived_order_nos(db, this_year):
    """보관된 지난 장부의 주문번호. 새해에 지난해 정산분이 다시 들어가지 않게 함께 확인합니다."""
    nos = set()
    for y in (this_year - 2, this_year - 1, this_year):
        snap = db.collection("soogeum").document(f"{ARCHIVE_PREFIX}{y}").get()
        if not snap.exists:
            continue
        for it in json.loads(snap.to_dict().get("misugeum", "[]")):
            if isinstance(it, dict) and it.get("naverOrderNo"):
                nos.add(str(it.get("naverOrderNo")))
    return nos


def load_existing_order_nos(doc_ref):
    snap = doc_ref.get()
    if not snap.exists:
        return set(), []
    data = snap.to_dict()
    misugeum = json.loads(data.get("misugeum", "[]"))
    existing = {str(it.get("naverOrderNo")) for it in misugeum if it.get("naverOrderNo")}
    return existing, misugeum


_MARKET_KEYS = {"네이버": "네이버|스마트스토어|스스", "쿠팡": "쿠팡", "지마켓": "지마켓|g마켓", "옥션": "옥션", "번개장터": "번개"}


def _day_no(md, year):
    try:
        m, d = str(md or "").split("/")[:2]
        return datetime.date(int(year), int(m), int(d)).toordinal()
    except (ValueError, TypeError):
        return None


def find_manual_dup(entry, items, base_year):
    """손으로 적은 항목(주문번호 없음)과 같은 거래인지 본다.
    ("same", 항목)=같은 거래, ("hold", 항목)=의심(넣지 않고 알림), None=새 거래.
    같은 규칙: settle-extra/dup.mjs, 앱 index.html findManualDup, 파이썬 두 곳. 네 곳을 같이 고친다."""
    import re as _re
    company = str(entry.get("company") or "")
    found = _re.match(r"\[(.+?)\]\s*(.*)", company)
    market, name = (found.group(1), found.group(2)) if found else ("", "")
    name = _re.sub(r"[\s*]", "", name)
    no, amt = str(entry.get("naverOrderNo") or ""), round(float(entry.get("amt") or 0))
    day, hold = _day_no(entry.get("date"), entry.get("y") or base_year), None
    for it in items:
        if not isinstance(it, dict) or it.get("naverOrderNo"):
            continue
        txt = " ".join(str(it.get(k) or "") for k in ("company", "content", "desc"))
        if len(no) >= 6 and no in txt:
            return "same", it
        try:
            a = float(it.get("amt") or 0)
        except (ValueError, TypeError):
            continue
        d2 = _day_no(it.get("date"), it.get("y") or base_year)
        if day is None or d2 is None or abs(day - d2) > 45:
            continue
        mk = market in _MARKET_KEYS and _re.search(_MARKET_KEYS[market], txt, _re.I)
        if mk and a == amt:
            return "same", it
        near = a * 0.8 <= amt <= a
        if hold is None and (a == amt or (near and (mk or (len(name) >= 2 and name in _re.sub(r"\s", "", txt))))):
            hold = ("hold", it)
    return hold


def push_new_entries(doc_ref, misugeum, new_entries):
    if not new_entries:
        return 0
    # 수집하는 동안 앱에서 장부가 바뀌었을 수 있으니, 쓰기 직전에 다시 읽어 그 위에 덧붙입니다.
    snap = doc_ref.get()
    if snap.exists:
        misugeum = json.loads(snap.to_dict().get("misugeum", "[]"))
        have = {str(it.get("naverOrderNo")) for it in misugeum if isinstance(it, dict) and it.get("naverOrderNo")}
        new_entries = [e for e in new_entries if str(e.get("naverOrderNo")) not in have]
        if not new_entries:
            return 0
    # 손으로 적은 항목과 같은 거래면 새로 넣지 않고 주문번호만 연결, 의심되면 넣지 않는다.
    fresh, linked = [], 0
    for e in new_entries:
        dup = find_manual_dup(e, misugeum, datetime.date.today().year)
        if dup is None:
            fresh.append(e)
        elif dup[0] == "same":
            dup[1]["naverOrderNo"] = str(e.get("naverOrderNo"))
            linked += 1
            print(f"[중복] 이미 적힌 항목이라 주문번호만 연결: {e.get('date')} {e.get('amt')}원")
        else:
            print(f"[보류] 비슷한 항목이 있어 넣지 않음: {e.get('date')} {e.get('amt')}원")
    new_entries = fresh
    if not new_entries and not linked:
        return 0
    combined = new_entries + misugeum  # 최신 항목을 앞에 (unshift와 동일한 순서)
    doc_ref.set({
        "misugeum": json.dumps(combined, ensure_ascii=False),
        "updatedAt": datetime.datetime.utcnow().isoformat(),
    }, merge=True)
    return len(new_entries)


def update_settle_meta(db, platform, latest_date_str):
    """latest_date_str: YYYY-MM-DD"""
    if not latest_date_str:
        return
    ref = db.collection("soogeum").document("settleMeta")
    snap = ref.get()
    meta = {}
    if snap.exists:
        meta = json.loads(snap.to_dict().get("data", "{}"))
    y, m, d = latest_date_str.split("-")
    meta[platform] = f"{y}년 {int(m)}월 {int(d)}일까지"
    ref.set({"data": json.dumps(meta, ensure_ascii=False), "updatedAt": datetime.datetime.utcnow().isoformat()})


_id_seq = 0


def make_id():
    # 한 번 실행에서 만든 항목끼리 번호가 겹치지 않게 순번을 더합니다.
    global _id_seq
    _id_seq += 1
    return int(time.time() * 1000) + (os.getpid() % 1000) + _id_seq


# ---------- 네이버 ----------

def naver_get_token():
    client_id = env("NAVER_CLIENT_ID")
    client_secret = env("NAVER_CLIENT_SECRET")
    timestamp = str(int(time.time() * 1000))
    password = f"{client_id}_{timestamp}"
    hashed = bcrypt.hashpw(password.encode("utf-8"), client_secret.encode("utf-8"))
    sign = base64.b64encode(hashed).decode("utf-8")
    data = {
        "client_id": client_id, "timestamp": timestamp,
        "client_secret_sign": sign, "grant_type": "client_credentials", "type": "SELF",
    }
    res = requests.post(NAVER_TOKEN_URL, data=data, headers={"Content-Type": "application/x-www-form-urlencoded"})
    result = res.json()
    if "access_token" not in result:
        print("[네이버] 토큰 발급 실패:", json.dumps(result, ensure_ascii=False))
        return None
    return result["access_token"]


def fetch_naver_entries(existing_order_nos):
    """
    실험적: 정확한 정산 API 경로가 아직 확정되지 않아 후보 경로들을 시도합니다.
    성공하면 [수금대장 misugeum 항목, ...] 리스트와 최신 정산완료일을 반환합니다.
    실패하면 (빈 리스트, None) 을 반환하고 이유를 로그로 남깁니다.
    """
    token = naver_get_token()
    if not token:
        return [], None

    candidate_paths = [
        "/external/v1/seller/settle-summaries",
        "/external/v1/settle/summary",
        "/external/v1/settlements",
        "/external/v1/seller/settlements",
    ]
    headers = {"Authorization": f"Bearer {token}"}
    today = datetime.date.today()
    from_date = (today - datetime.timedelta(days=30)).strftime("%Y-%m-%d")
    to_date = today.strftime("%Y-%m-%d")

    for path in candidate_paths:
        url = f"https://api.commerce.naver.com{path}"
        try:
            res = requests.get(url, headers=headers, params={"fromDate": from_date, "toDate": to_date})
        except requests.RequestException as e:
            print(f"[네이버] {path} 호출 오류: {e}")
            continue
        print(f"[네이버] 시도: {path} -> {res.status_code}")
        if res.status_code == 200:
            try:
                rows = res.json()
            except ValueError:
                continue
            # TODO: 정확한 응답 스키마 확인 후 misugeum 항목으로 변환하는 로직 완성 필요
            print("[네이버] 응답 성공! 아래 구조를 확인해서 변환 로직을 완성해야 합니다:")
            print(json.dumps(rows, ensure_ascii=False, indent=2)[:1500])
            return [], None
        else:
            print("   ", res.text[:200])

    print("[네이버] 모든 후보 경로 실패. 정확한 API 경로 확인이 더 필요합니다.")
    return [], None


# ---------- 쿠팡 ----------

def coupang_auth_header(method, path, query, access_key, secret_key):
    os.environ["TZ"] = "GMT+0"
    try:
        time.tzset()
    except AttributeError:
        pass
    datetime_str = time.strftime("%y%m%d") + "T" + time.strftime("%H%M%S") + "Z"
    message = datetime_str + method + path + (query or "")
    signature = hmac.new(secret_key.encode("utf-8"), message.encode("utf-8"), hashlib.sha256).hexdigest()
    return f"CEA algorithm=HmacSHA256, access-key={access_key}, signed-date={datetime_str}, signature={signature}"


def coupang_call(method, path, query=""):
    access_key = env("COUPANG_ACCESS_KEY")
    secret_key = env("COUPANG_SECRET_KEY")
    url = COUPANG_DOMAIN + path + (("?" + query) if query else "")
    headers = {
        "Authorization": coupang_auth_header(method, path, query, access_key, secret_key),
        "Content-Type": "application/json;charset=UTF-8",
        "X-Requested-By": env("COUPANG_VENDOR_ID"),
    }
    return requests.request(method, url, headers=headers)


def fetch_coupang_entries(existing_order_nos):
    vendor_id = env("COUPANG_VENDOR_ID")
    today = datetime.date.today()
    date_from = (today - datetime.timedelta(days=30)).strftime("%Y-%m-%d")
    date_to = today.strftime("%Y-%m-%d")

    order_map = {}
    token = ""
    while True:
        path = "/v2/providers/openapi/apis/api/v1/revenue-history"
        query = f"vendorId={vendor_id}&recognitionDateFrom={date_from}&recognitionDateTo={date_to}&token={token}&maxPerPage=50"
        res = coupang_call("GET", path, query)
        try:
            data = res.json()
        except ValueError:
            print("[쿠팡] 응답 파싱 실패:", res.status_code, res.text[:300])
            break
        if data.get("code") not in (200, "200"):
            print("[쿠팡] 오류:", json.dumps(data, ensure_ascii=False)[:500])
            break
        for order in data.get("data", []):
            order_no = str(order.get("orderId"))
            settle_date = order.get("settlementDate", "")
            for item in order.get("items", []):
                sale = item.get("salePrice", 0)
                fee = abs(item.get("serviceFee", 0))
                settle_amt = sale - fee
                if order_no not in order_map:
                    order_map[order_no] = {"amt": 0, "date": settle_date, "product": "", "name": ""}
                order_map[order_no]["amt"] += settle_amt
                if not order_map[order_no]["product"]:
                    order_map[order_no]["product"] = item.get("productName", "")
        if not data.get("hasNext"):
            break
        token = data.get("nextToken", "")
        if not token:
            break

    new_entries = []
    latest_date = None
    for order_no, v in order_map.items():
        if v["amt"] <= 0:
            continue
        if order_no in existing_order_nos:
            continue
        if not v["date"]:
            continue
        if latest_date is None or v["date"] > latest_date:
            latest_date = v["date"]
        y, m, d = v["date"].split("-")
        date_str = f"{int(m)}/{int(d)}"
        product = v["product"]
        short_product = (product[:25] + "…") if len(product) > 25 else product
        new_entries.append({
            "desc": f"[쿠팡]  {short_product}",
            "company": "[쿠팡] ",
            "content": short_product,
            "amt": round(v["amt"]),
            "date": date_str,
            "done": True,
            "tax": "issued",
            "isSplit": False,
            "splits": [],
            "naverOrderNo": order_no,
            "id": make_id(),
            "y": int(y),  # 정산일의 연도(앱이 연도별로 구분해 집계)
        })
    return new_entries, latest_date


def main():
    db = init_firestore()
    year = datetime.date.today().year
    doc_ref = get_year_doc(db, year)

    existing_order_nos, misugeum = load_existing_order_nos(doc_ref)
    existing_order_nos |= load_archived_order_nos(db, year)
    print(f"기존 등록된 주문번호 수: {len(existing_order_nos)}")

    print("\n===== 쿠팡 정산 수집 =====")
    coupang_entries, coupang_latest = fetch_coupang_entries(existing_order_nos)
    print(f"[쿠팡] 새로 추가할 항목: {len(coupang_entries)}건")

    print("\n===== 네이버 정산 수집 (실험적) =====")
    naver_entries, naver_latest = fetch_naver_entries(existing_order_nos)
    print(f"[네이버] 새로 추가할 항목: {len(naver_entries)}건")

    all_new = coupang_entries + naver_entries
    if all_new:
        added = push_new_entries(doc_ref, misugeum, all_new)
        print(f"\nFirestore에 {added}건 반영 완료!")
    else:
        print("\n새로 추가할 항목이 없습니다.")

    if coupang_latest:
        update_settle_meta(db, "coupang", coupang_latest)
    if naver_latest:
        update_settle_meta(db, "naver", naver_latest)


if __name__ == "__main__":
    main()
