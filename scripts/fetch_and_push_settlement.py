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
from google.api_core import exceptions as gexc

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


def _ledger_text(snap):
    """장부 문서가 없거나 misugeum 칸이 없으면 빈 장부로 여기지 않고 멈춥니다(새로 만들지 않습니다)."""
    if not snap.exists:
        raise RuntimeError(f"장부 문서(soogeum/{LIVE_DOC})가 없어 쓰지 않았습니다(새로 만들지 않습니다).")
    data = snap.to_dict()
    if "misugeum" not in data:
        raise RuntimeError(f"장부(soogeum/{LIVE_DOC})에 misugeum 칸이 없어 쓰지 않았습니다(새로 만들지 않습니다).")
    return data["misugeum"]


def load_existing_order_nos(doc_ref):
    snap = doc_ref.get()
    misugeum = json.loads(_ledger_text(snap))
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


# ---- 덮어쓰기 방지(2026-12-29) ----
# 읽을 때 받은 update_time을 쓰기의 전제조건으로 겁니다. 읽은 뒤 앱이 저장했으면 서버가 쓰기를 거절합니다.
# 그때는 최신 장부를 다시 읽어 중복 판정을 처음부터 다시 합니다. SAVE_TRIES번 안에 안 되면 쓰지 않고 오류로 끝냅니다(종료 코드 1).
SAVE_TRIES = 5
# 전제조건 실패(쓰이지 않음): 읽은 뒤 문서가 바뀜 / 그새 만들어짐 / 그새 지워짐 / 다른 쓰기와 겹침
_CONFLICT = (gexc.FailedPrecondition, gexc.AlreadyExists, gexc.NotFound, gexc.Aborted)
# 쓰였는지 알 수 없음(응답 유실·일시 장애): 다시 읽어서 확인합니다.
_UNSURE = (gexc.ServiceUnavailable, gexc.DeadlineExceeded, gexc.InternalServerError, gexc.Unknown,
           gexc.Cancelled, gexc.RetryError, ConnectionError, TimeoutError)
# 그 밖의 오류(권한 PermissionDenied 등)는 재시도하지 않고 그대로 올립니다.


def _write_if_unchanged(db, ref, snap, payload):
    """snap을 읽은 뒤로 문서가 그대로일 때만 payload 칸을 씁니다(다른 칸은 그대로). 문서가 없었으면 없을 때만 만듭니다(settleMeta만 해당. 장부는 없으면 만들지 않습니다)."""
    if snap.exists:
        if snap.to_dict().get("updatedAt") == payload.get("updatedAt"):
            # updatedAt은 앱이 변경을 알아채는 값이라 지금 값과 같으면 안 됩니다.
            payload = dict(payload, updatedAt=(datetime.datetime.utcnow() + datetime.timedelta(microseconds=1)).isoformat())
        ref.update(payload, option=db.write_option(last_update_time=snap.update_time))
    else:
        ref.create(payload)


def push_new_entries(doc_ref, misugeum, new_entries, db=None):
    if not new_entries:
        return 0
    db = db or firestore.client()
    last_exc, unsure, sent_links = None, False, {}
    for attempt in range(1, SAVE_TRIES + 1):
        if attempt > 1:
            print(f"[재시도 {attempt}/{SAVE_TRIES}] 장부를 다시 읽어 처음부터 다시 판정합니다: {last_exc}")
            time.sleep(0.4 * (attempt - 1))
        sent, notes, links = False, [], {}
        try:
            # 수집하는 동안(또는 앞선 시도 뒤에) 앱에서 장부가 바뀌었을 수 있으니, 매번 최신 장부를 새로 읽어 그 위에 덧붙입니다.
            # 이전에 읽은 목록이나 이전 시도에서 고친 목록은 쓰지 않습니다.
            snap = doc_ref.get()
            misugeum = json.loads(_ledger_text(snap))
            if not isinstance(misugeum, list):
                raise ValueError("장부 misugeum이 목록이 아니라서 쓰지 않았습니다.")
            have = {str(it.get("naverOrderNo")): it for it in misugeum if isinstance(it, dict) and it.get("naverOrderNo")}
            archived = load_archived_order_nos(db, datetime.date.today().year)
            todo, already = [], 0
            for e in new_entries:
                no = str(e.get("naverOrderNo"))
                if no in have:
                    # 응답을 못 받은 앞선 저장이 실제로는 들어가 있던 경우(항목 id가 같음): 다시 넣지 않고 반영된 것으로 셉니다.
                    if have[no].get("id") == e.get("id"):
                        already += 1
                    elif no in sent_links and have[no].get("id") == sent_links[no][0]:
                        notes.append(sent_links[no][1])  # 앞선 저장에서 그 수기 항목에 주문번호 연결이 들어가 있던 경우: 한 번만 알립니다
                elif no not in archived:
                    todo.append(e)
            # 손으로 적은 항목과 같은 거래면 새로 넣지 않고 주문번호만 연결, 의심되면 넣지 않는다.
            fresh, linked, held = [], 0, []
            for e in todo:
                no = str(e.get("naverOrderNo"))
                dup = find_manual_dup(e, misugeum, datetime.date.today().year)
                if dup is None:
                    fresh.append(e)
                elif dup[0] == "same":
                    dup[1]["naverOrderNo"] = str(e.get("naverOrderNo"))
                    linked += 1
                    links[no] = (dup[1].get("id"), f"[중복] 이미 적힌 항목이라 주문번호만 연결: {e.get('date')} {e.get('amt')}원")
                    notes.append(links[no][1])
                else:
                    held.append(e)
                    notes.append(f"[보류] 비슷한 항목이 있어 넣지 않음: {e.get('date')} {e.get('amt')}원")
            if fresh or linked:
                combined = fresh + misugeum  # 최신 항목을 앞에 (unshift와 동일한 순서)
                sent = True
                _write_if_unchanged(db, doc_ref, snap, {
                    "misugeum": json.dumps(combined, ensure_ascii=False),
                    "updatedAt": datetime.datetime.utcnow().isoformat(),
                })
            for line in notes:
                print(line)
            _HELD[:] = held
            return len(fresh) + already
        except _CONFLICT as exc:
            last_exc = exc
            if sent:
                sent_links.update(links)  # 저장된 뒤 라이브러리가 같은 쓰기를 다시 보내면 전제조건 실패로 돌아옵니다(실제로는 저장됨)
        except _UNSURE as exc:
            last_exc = exc
            if sent:
                unsure = True
                sent_links.update(links)
    if unsure:
        raise RuntimeError(f"장부 저장 실패: {SAVE_TRIES}번 시도했지만 저장 응답을 확인하지 못했습니다. 저장 여부를 모릅니다"
                           f"(다시 실행해도 같은 주문번호는 중복 등록되지 않습니다). 마지막 오류: {last_exc}") from last_exc
    raise RuntimeError(f"장부 저장 실패: {SAVE_TRIES}번 시도하는 동안 장부가 계속 바뀌었거나 읽지 못해 쓰지 않았습니다. "
                       f"마지막 오류: {last_exc}") from last_exc


import re

_HELD = []  # 마지막 판정에서 보류돼 장부에 들어가지 못한 건


def _meta_day(latest_date_str, tag):
    """settleMeta에 적을 날짜. 미래 정산일은 오늘(한국 날짜)까지만, 보류돼 장부에 못 들어간 건이 있으면 그 정산일 전날까지만 표시합니다.
    (기존 표시보다 뒤로 가지 않는 것은 update_settle_meta가 막습니다.) add.mjs와 같은 규칙."""
    if not latest_date_str:
        return latest_date_str
    y, m, d = (int(x) for x in latest_date_str.split("-"))
    day = min(datetime.date(y, m, d), (datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(hours=9)).date())
    for e in _HELD:
        if str(e.get("company") or "").startswith(tag):
            hm, hd = (int(x) for x in str(e.get("date")).split("/"))
            day = min(day, datetime.date(int(e.get("y")), hm, hd) - datetime.timedelta(days=1))
    return day.strftime("%Y-%m-%d")


def _parse_meta_date(meta_str):
    """'2026년 7월 11일까지' 형식을 (2026,7,11) 튜플로 변환 (비교용)"""
    if not meta_str:
        return None
    m = re.match(r"(\d+)년\s*(\d+)월\s*(\d+)일", meta_str)
    if not m:
        return None
    return tuple(int(x) for x in m.groups())


def update_settle_meta(db, platform, latest_date_str):
    """latest_date_str: YYYY-MM-DD"""
    if not latest_date_str:
        return
    ref = db.collection("soogeum").document("settleMeta")
    y, m, d = latest_date_str.split("-")
    new_tuple = (int(y), int(m), int(d))
    last_exc = None
    for attempt in range(1, SAVE_TRIES + 1):
        if attempt > 1:
            time.sleep(0.4 * (attempt - 1))
        try:
            # 매번 새로 읽어 합칩니다(그 사이 앱이나 다른 실행이 고친 값을 지우지 않게).
            snap = ref.get()
            meta = {}
            if snap.exists:
                meta = json.loads(snap.to_dict().get("data", "{}"))
            existing_tuple = _parse_meta_date(meta.get(platform))
            if existing_tuple and new_tuple <= existing_tuple:
                return  # 기존 기록보다 뒤로 밀리는 갱신은 하지 않음
            meta[platform] = f"{y}년 {int(m)}월 {int(d)}일까지"
            _write_if_unchanged(db, ref, snap, {"data": json.dumps(meta, ensure_ascii=False), "updatedAt": datetime.datetime.utcnow().isoformat()})
            return
        except _CONFLICT + _UNSURE as exc:
            last_exc = exc
    # 장부는 이미 저장된 뒤입니다. 다음 실행 때 장부에 들어 있는 건의 정산일로 다시 맞춰집니다(중복 등록 없음).
    raise RuntimeError(f"settleMeta({platform}) 저장 실패: {SAVE_TRIES}번 시도했지만 쓰지 못했습니다. 마지막 오류: {last_exc}") from last_exc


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
        if not v["date"]:
            continue
        if latest_date is None or v["date"] > latest_date:
            latest_date = v["date"]
        if order_no in existing_order_nos:
            continue  # 이미 장부에 있는 건의 정산일도 마지막 정산일에는 넣습니다(지난 실행에서 settleMeta만 실패했어도 다음 실행에서 맞춰지게)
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
        added = push_new_entries(doc_ref, misugeum, all_new, db)
        print(f"\nFirestore에 {added}건 반영 완료!")
    else:
        print("\n새로 추가할 항목이 없습니다.")

    if coupang_latest:
        update_settle_meta(db, "coupang", _meta_day(coupang_latest, "[쿠팡]"))
    if naver_latest:
        update_settle_meta(db, "naver", _meta_day(naver_latest, "[네이버]"))


if __name__ == "__main__":
    main()
