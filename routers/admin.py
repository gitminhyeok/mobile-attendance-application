import re
import logging
from datetime import datetime
from typing import List
from fastapi import APIRouter, Request, Depends, Form
from fastapi.responses import HTMLResponse, RedirectResponse, JSONResponse
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel
from database import get_db
from logic import (
    get_current_kst_time, purge_expired_unnotified, member_status, count_class_days_in_year,
    store_unnotified_date, display_unnotified_date,
    DROPOUT_DAYS, WARNING_DAYS, MEMO_MAX_LENGTH,
)
from dependencies import get_current_user_uid, require_admin, ADMIN_UIDS
from google.cloud.firestore_v1.base_query import FieldFilter
from firebase_admin import firestore

logger = logging.getLogger(__name__)

router = APIRouter()
templates = Jinja2Templates(directory="templates")
templates.env.filters["dmy"] = display_unnotified_date


class BatchAttendanceRequest(BaseModel):
    date: str
    user_ids: List[str]
    status: str  # 'present', 'late', 'absent'


def get_last_attendance_map(db) -> dict:
    """Latest attendance date per user, in a single projected query instead
    of one Firestore round trip per member."""
    latest = {}
    docs = db.collection("attendance").select(["user_id", "date"]).stream()
    for doc in docs:
        data = doc.to_dict()
        user_id, date_str = data.get("user_id"), data.get("date")
        if user_id and date_str and date_str > latest.get(user_id, ""):
            latest[user_id] = date_str
    return latest


def get_yearly_attendance_counts(db) -> dict:
    """{year: {uid: distinct class days attended (present or late)}} for every
    year with records, for the yearly attendance ring and its year switcher.
    Each year counts on its own, so the ring resets every January."""
    days = {}
    docs = db.collection("attendance").select(["user_id", "date", "status"]).stream()
    for doc in docs:
        data = doc.to_dict()
        user_id, date_str = data.get("user_id"), data.get("date")
        if user_id and date_str and data.get("status") in ("present", "late"):
            days.setdefault(int(date_str[:4]), {}).setdefault(user_id, set()).add(date_str)
    return {
        year: {user_id: len(dates) for user_id, dates in users.items()}
        for year, users in days.items()
    }


@router.get("/admin/api/attendance/daily")
async def get_daily_attendance(request: Request, date: str, admin_uid: str = Depends(require_admin)):
    db = get_db()
    if not db:
        return JSONResponse(status_code=500, content={"message": "Database error"})

    docs = db.collection("attendance").where(filter=FieldFilter("date", "==", date)).stream()

    result = {}
    for doc in docs:
        data = doc.to_dict()
        result[data['user_id']] = data['status']

    return JSONResponse(result)


@router.get("/admin/api/attendance/monthly")
async def get_monthly_attendance(request: Request, year: int, month: int, admin_uid: str = Depends(require_admin)):
    """{date: {uid: status}} for every class day of the month, for the
    present/late counts shown on the admin calendar."""
    db = get_db()
    if not db:
        return JSONResponse(status_code=500, content={"message": "Database error"})

    prefix = f"{year}-{month:02d}"
    docs = (
        db.collection("attendance")
        .where(filter=FieldFilter("date", ">=", f"{prefix}-01"))
        .where(filter=FieldFilter("date", "<=", f"{prefix}-31"))
        .stream()
    )

    result = {}
    for doc in docs:
        data = doc.to_dict()
        if data.get("user_id") and data.get("date"):
            result.setdefault(data["date"], {})[data["user_id"]] = data.get("status")

    return JSONResponse(result)


@router.post("/admin/api/attendance/batch")
async def batch_update_attendance(request: Request, payload: BatchAttendanceRequest, admin_uid: str = Depends(require_admin)):
    # CSRF check
    if request.headers.get("X-Requested-With") != "XMLHttpRequest":
        return JSONResponse(status_code=403, content={"message": "잘못된 요청입니다."})

    db = get_db()
    if not db:
        return JSONResponse(status_code=500, content={"message": "Database error"})

    updated_count = 0

    for uid in payload.user_ids:
        # Fetch ALL docs for this user+date: duplicates would otherwise keep an
        # old 'present' doc alive and the ranking (which counts every doc) stale.
        existing_docs = list(
            db.collection("attendance")
            .where(filter=FieldFilter("user_id", "==", uid))
            .where(filter=FieldFilter("date", "==", payload.date))
            .stream()
        )

        if payload.status == 'absent':
            if existing_docs:
                for doc in existing_docs:
                    doc.reference.delete()
                updated_count += 1
        else:
            if existing_docs:
                changed = False
                primary = existing_docs[0]
                if primary.to_dict().get('status') != payload.status:
                    primary.reference.update({"status": payload.status})
                    changed = True
                # Remove duplicate docs so each user has one record per date
                for extra in existing_docs[1:]:
                    extra.reference.delete()
                    changed = True
                if changed:
                    updated_count += 1
            else:
                new_data = {
                    "user_id": uid,
                    "date": payload.date,
                    "timestamp": firestore.SERVER_TIMESTAMP,
                    "status": payload.status
                }
                db.collection("attendance").add(new_data)
                updated_count += 1

    return JSONResponse(status_code=200, content={"message": f"Processed {updated_count} updates."})


@router.post("/admin/api/user/delete")
async def delete_user(request: Request, uid: str = Form(...), admin_uid: str = Depends(require_admin)):
    # CSRF check
    if request.headers.get("X-Requested-With") != "XMLHttpRequest":
        return JSONResponse(status_code=403, content={"message": "잘못된 요청입니다."})

    db = get_db()
    if not db:
        return JSONResponse(status_code=500, content={"message": "Database error"})

    user_ref = db.collection("users").document(uid)
    # withdrawn_at starts the 1-year retention clock for phone/memo purging
    user_ref.update({"is_auth": "withdrawn", "withdrawn_at": firestore.SERVER_TIMESTAMP})

    return JSONResponse(status_code=200, content={"message": "User moved to withdrawn list."})


@router.post("/admin/api/user/update")
async def update_user_info(
    request: Request,
    uid: str = Form(...),
    nickname: str = Form(None),
    phone: str = Form(None),
    batch: str = Form(None),
    is_auth: str = Form(None),
    unnotified_date1: str = Form(""),
    unnotified_date2: str = Form(""),
    is_sick_leave: bool = Form(False),
    admin_uid: str = Depends(require_admin),
):
    # CSRF check
    if request.headers.get("X-Requested-With") != "XMLHttpRequest":
        return JSONResponse(status_code=403, content={"message": "잘못된 요청입니다."})

    # FastAPI turns an empty Form(None) field into None, which made it impossible
    # to clear the memo. Read the raw form to tell "sent as blank" from "not sent".
    form = await request.form()
    memo = str(form.get("memo", "") or "").strip() if "memo" in form else None

    if memo is not None and len(memo) > MEMO_MAX_LENGTH:
        return JSONResponse(status_code=400, content={"message": f"메모는 {MEMO_MAX_LENGTH}자 이내로 입력해주세요."})

    db = get_db()
    if not db:
        return JSONResponse(status_code=500, content={"message": "Database error"})

    update_data = {
        "unnotified_date1": store_unnotified_date(unnotified_date1),
        "unnotified_date2": store_unnotified_date(unnotified_date2),
        "is_sick_leave": is_sick_leave
    }

    # Only touch memo when the form actually sends it (approval flow does not);
    # an empty string is a valid value and clears the memo.
    if memo is not None:
        update_data["memo"] = memo

    # Same for the 운영진 flag: the approval flow doesn't send it
    if "is_staff" in form:
        update_data["is_staff"] = str(form.get("is_staff")).lower() == "true"

    if is_auth:
        update_data["is_auth"] = is_auth.strip()

    if nickname:
        update_data["nickname"] = nickname.strip()

    # Phone Validation & Formatting
    if phone:
        raw_phone = re.sub(r'[^0-9]', '', phone)
        if raw_phone.startswith('010') and len(raw_phone) == 11:
            formatted_phone = f"{raw_phone[:3]}-{raw_phone[3:7]}-{raw_phone[7:]}"
            update_data["phone"] = formatted_phone
        elif len(raw_phone) > 0:
            update_data["phone"] = phone

    # Batch Validation & Formatting (YY-MM)
    if batch:
        clean_batch = batch.strip()
        match = re.match(r'^(\d{2,4})-(\d{1,2})$', clean_batch)
        if match:
            y, m = match.groups()
            y = y[-2:]
            m = m.zfill(2)
            update_data["batch"] = f"{y}-{m}"
        else:
            digits = re.sub(r'[^0-9]', '', clean_batch)
            if len(digits) == 4:
                update_data["batch"] = f"{digits[:2]}-{digits[2:]}"
            elif len(digits) == 6:
                update_data["batch"] = f"{digits[2:4]}-{digits[4:]}"
            else:
                update_data["batch"] = clean_batch
    else:
        update_data["batch"] = ""

    if update_data:
        user_ref = db.collection("users").document(uid)
        user_ref.set(update_data, merge=True)
        return JSONResponse(status_code=200, content={"message": "Updated successfully", "data": update_data})

    return JSONResponse(status_code=200, content={"message": "No changes made"})


@router.get("/admin", response_class=HTMLResponse)
async def admin_dashboard(request: Request):
    uid = get_current_user_uid(request)
    if not uid or uid not in ADMIN_UIDS:
        return RedirectResponse("/")

    db = get_db()
    if not db:
        return HTMLResponse("Database Error", status_code=500)

    users_ref = db.collection("users").stream()
    warning_list = []
    dropout_list = []
    sick_list = []
    all_users_list = []
    pending_list = []

    now = get_current_kst_time()
    today = now.date()

    last_attendance = get_last_attendance_map(db)
    yearly_counts = get_yearly_attendance_counts(db)
    years = sorted(set(yearly_counts) | {now.year}, reverse=True)
    year_class_days = {y: count_class_days_in_year(y, now) for y in years}

    def year_rate(user_id, year):
        attended = yearly_counts.get(year, {}).get(user_id, 0)
        return min(100, int(attended / year_class_days[year] * 100))

    for user_doc in users_ref:
        user_data = user_doc.to_dict()
        user_id = user_data.get("uid")
        nickname = user_data.get("nickname", "Unknown")
        initial_nickname = user_data.get("initial_nickname", nickname)
        phone = user_data.get("phone", "")
        batch = user_data.get("batch", "")
        profile_image = user_data.get("profile_image", "")

        is_auth = member_status(user_data)

        memo = user_data.get("memo", "")

        unnotified_date1, unnotified_date2 = purge_expired_unnotified(user_doc.reference, user_data, today)
        is_sick_leave = user_data.get("is_sick_leave", False)

        unnotified_count = 0
        if unnotified_date1: unnotified_count += 1
        if unnotified_date2: unnotified_count += 1

        last_date_str = last_attendance.get(user_id, "Never")
        days_absent = -1
        if user_id in last_attendance:
            last_date = datetime.strptime(last_date_str, "%Y-%m-%d").date()
            days_absent = (today - last_date).days

        user_info = {
            "uid": user_id,
            "nickname": nickname,
            "initial_nickname": initial_nickname,
            "profile_image": profile_image,
            "days_absent": days_absent,
            "last_date": last_date_str,
            "phone": phone,
            "batch": batch,
            "unnotified_date1": unnotified_date1,
            "unnotified_date2": unnotified_date2,
            "unnotified_count": unnotified_count,
            "is_sick_leave": is_sick_leave,
            "is_auth": is_auth,
            "is_staff": bool(user_data.get("is_staff", False)),
            "memo": memo,
            "year_rate": year_rate(user_id, now.year),
        }

        if is_auth == 'pending':
            pending_list.append(user_info)
            continue

        if is_auth == 'withdrawn':
            continue

        all_users_list.append(user_info)

        if is_sick_leave:
            sick_list.append(user_info)
        else:
            # Dropout Criteria (using named constants)
            if days_absent >= DROPOUT_DAYS or unnotified_count >= 2:
                reasons = []
                if days_absent >= DROPOUT_DAYS: reasons.append("장기 결석 (3주+)")
                if unnotified_count >= 2: reasons.append(f"미통보 불참 2회 ({display_unnotified_date(unnotified_date1)}, {display_unnotified_date(unnotified_date2)})")
                user_info['reason'] = " & ".join(reasons)
                dropout_list.append(user_info)
            elif days_absent >= WARNING_DAYS:
                user_info['reason'] = "2주 이상 결석"
                warning_list.append(user_info)

    # Sorting
    dropout_list.sort(key=lambda x: x['nickname'])
    warning_list.sort(key=lambda x: x['nickname'])
    sick_list.sort(key=lambda x: x['nickname'])
    all_users_list.sort(key=lambda x: x['nickname'])
    pending_list.sort(key=lambda x: x['nickname'])

    # Group by Batch
    batch_groups = {}
    for user in all_users_list:
        b = user.get('batch') or "No Batch"
        if b not in batch_groups:
            batch_groups[b] = []
        batch_groups[b].append(user)

    def batch_sort_key(b_key):
        if b_key == "No Batch":
            return "ZZ-ZZ"
        return b_key

    batch_list = []
    sorted_keys = sorted(batch_groups.keys(), key=batch_sort_key, reverse=True)

    for key in sorted_keys:
        batch_list.append({
            "name": key,
            "users": sorted(batch_groups[key], key=lambda u: u['nickname']),
            "count": len(batch_groups[key])
        })

    context = {
        "request": request,
        "uid": uid,
        "is_admin_page": True,
        "is_admin_user": True,
        "warning_list": warning_list,
        "dropout_list": dropout_list,
        "sick_list": sick_list,
        "all_users_list": all_users_list,
        # 전체 멤버 관리 is split into 운영진 first, then everyone else as 회원
        "member_groups": [
            {"label": "운영진", "is_staff": True,
             "users": [u for u in all_users_list if u["is_staff"]]},
            {"label": "회원", "is_staff": False,
             "users": [u for u in all_users_list if not u["is_staff"]]},
        ],
        "pending_list": pending_list,
        "batch_list": batch_list,
        "total_warning": len(warning_list),
        "total_dropout": len(dropout_list),
        "total_sick": len(sick_list),
        "total_users": len(all_users_list),
        "total_pending": len(pending_list),
        "memo_map": {u["uid"]: u["memo"] for u in all_users_list + pending_list},
        "memo_max_length": MEMO_MAX_LENGTH,
        "warning_days": WARNING_DAYS,
        "current_year": now.year,
        # Past years stay viewable from the 년간 출석률 year switcher
        "years": years,
        "year_rates": {
            str(y): {u["uid"]: year_rate(u["uid"], y) for u in all_users_list}
            for y in years
        },
    }
    return templates.TemplateResponse(request, "admin/dashboard.html", context)
