import asyncio
from datetime import datetime, time, timedelta
import hashlib
import os
import time as time_mod
from zoneinfo import ZoneInfo

from aiohttp import web
from edupage_api import Edupage
from edupage_api.exceptions import BadCredentialsException, CaptchaException

TIMEZONE_NAME = os.getenv("TIMEZONE", "Europe/Prague")
API_TOKEN = os.getenv("API_TOKEN", "")
PORT = int(os.getenv("PORT", "10000"))
CACHE_TTL_SEC = 180

CACHE = {}
CACHE_LOCK = asyncio.Lock()


def get_tz() -> ZoneInfo:
    try:
        return ZoneInfo(TIMEZONE_NAME)
    except Exception:
        return ZoneInfo("Europe/Prague")


def _extract_time_obj(val, tz: ZoneInfo) -> time | None:
    if val is None:
        return None
    if isinstance(val, datetime):
        if val.tzinfo is not None:
            return val.astimezone(tz).time()
        return val.time()
    if isinstance(val, time):
        return val
    s = str(val).strip()
    if " " in s:
        s = s.split(" ")[-1]
    if "T" in s:
        s = s.split("T")[-1]
    parts = s.split(":")
    if len(parts) >= 2:
        try:
            h = int(parts[0])
            m = int(parts[1])
            sec = int(parts[2].split(".")[0]) if len(parts) >= 3 else 0
            return time(hour=h, minute=m, second=sec)
        except ValueError:
            return None
    return None


def _fmt_hm(t: time | None) -> str:
    if t is None:
        return ""
    return f"{t.hour:02d}:{t.minute:02d}"


def _lesson_to_dict(lesson, tz: ZoneInfo) -> dict:
    subj_obj = getattr(lesson, "subject", None)
    subject = (
        getattr(subj_obj, "name", None)
        or getattr(lesson, "subject_name", None)
        or (str(subj_obj) if subj_obj is not None else "")
    )

    room_obj = getattr(lesson, "room", None)
    if isinstance(room_obj, (list, tuple)):
        room = ", ".join(str(getattr(r, "name", r)) for r in room_obj if r)
    else:
        room = (
            getattr(room_obj, "name", None)
            or getattr(lesson, "room_name", None)
            or (str(room_obj) if room_obj is not None else "")
        )

    teacher_obj = getattr(lesson, "teacher", None)
    if isinstance(teacher_obj, (list, tuple)):
        teacher = ", ".join(str(getattr(tr, "name", tr)) for tr in teacher_obj if tr)
    else:
        teacher = (
            getattr(teacher_obj, "name", None)
            or getattr(lesson, "teacher_name", None)
            or (str(teacher_obj) if teacher_obj is not None else "")
        )

    start_t = _extract_time_obj(getattr(lesson, "start_time", None) or getattr(lesson, "start", None), tz)
    end_t = _extract_time_obj(getattr(lesson, "end_time", None) or getattr(lesson, "end", None), tz)

    return {
        "subject": str(subject).strip(),
        "room": str(room).strip(),
        "teacher": str(teacher).strip(),
        "start": _fmt_hm(start_t),
        "end": _fmt_hm(end_t),
    }


def _fetch_timetable_for_date(edupage: Edupage, target_date, tz: ZoneInfo):
    timetable = None
    try:
        timetable = edupage.get_my_timetable(target_date)
    except Exception:
        timetable = None

    if not timetable:
        try:
            from edupage_api import EduDate
            ed_date = EduDate(target_date.year, target_date.month, target_date.day)
            timetable = edupage.get_timetable(ed_date)
        except Exception:
            timetable = None

    if not timetable:
        return []

    items = []
    for lesson in timetable:
        subj = getattr(lesson, "subject", None)
        if subj is None:
            continue
        start_t = _extract_time_obj(getattr(lesson, "start_time", None) or getattr(lesson, "start", None), tz)
        end_t = _extract_time_obj(getattr(lesson, "end_time", None) or getattr(lesson, "end", None), tz)
        if start_t is None and end_t is None:
            continue
        items.append((start_t or time(0, 0), end_t or time(23, 59), lesson))

    items.sort(key=lambda x: (x[0], x[1]))
    return items


def _fetch_edupage_lessons_sync(subdomain: str, username: str, password: str) -> dict:
    tz = get_tz()
    now_dt = datetime.now(tz)
    now_t = now_dt.time()
    today_date = now_dt.date()

    edupage = Edupage()
    if subdomain:
        edupage.login(username, password, subdomain)
    else:
        edupage.login(username, password)

    today_items = _fetch_timetable_for_date(edupage, today_date, tz)

    current_lesson = None
    next_lesson = None

    for start_t, end_t, lesson in today_items:
        if start_t <= now_t < end_t and current_lesson is None:
            current_lesson = lesson
        elif start_t > now_t and next_lesson is None:
            next_lesson = lesson
            break

    # Если сегодня уроков больше нет (или сейчас не учебное время), ищем первый урок на завтра и ближайших днях
    if not current_lesson and not next_lesson:
        for offset in range(1, 5):
            next_date = today_date + timedelta(days=offset)
            future_items = _fetch_timetable_for_date(edupage, next_date, tz)
            if future_items:
                first_lesson = future_items[0][2]
                lesson_dict = _lesson_to_dict(first_lesson, tz)
                lesson_dict["isTomorrow"] = True
                lesson_dict["dayOffset"] = offset
                lesson_dict["date"] = next_date.isoformat()
                return {
                    "currentLesson": None,
                    "nextLesson": lesson_dict,
                }

    return {
        "currentLesson": _lesson_to_dict(current_lesson, tz) if current_lesson else None,
        "nextLesson": _lesson_to_dict(next_lesson, tz) if next_lesson else None,
    }


def _is_authorized(request: web.Request) -> bool:
    if not API_TOKEN:
        return True
    token_q = request.query.get("token", "")
    auth_h = request.headers.get("Authorization", "")
    bearer = auth_h.removeprefix("Bearer ").strip() if auth_h.startswith("Bearer ") else ""
    return token_q == API_TOKEN or bearer == API_TOKEN


async def handle_health(request: web.Request) -> web.Response:
    return web.json_response({"status": "ok", "timezone": TIMEZONE_NAME})


async def handle_edupage_next(request: web.Request) -> web.Response:
    if not _is_authorized(request):
        return web.json_response({"error": "Unauthorized"}, status=401)

    subdomain = (request.query.get("subdomain") or "").strip()
    username = (request.query.get("username") or "").strip()
    password = request.query.get("password") or ""

    if request.can_read_body:
        try:
            body = await request.json()
            if isinstance(body, dict):
                subdomain = str(body.get("subdomain") or subdomain).strip()
                username = str(body.get("username") or username).strip()
                password = str(body.get("password") or password)
        except Exception:
            pass

    if not username or not password:
        return web.json_response({"error": "Missing Edupage credentials"}, status=400)

    cache_key = hashlib.sha256(f"{subdomain}:{username}:{password}".encode("utf-8")).hexdigest()
    now_ts = time_mod.time()

    async with CACHE_LOCK:
        cached = CACHE.get(cache_key)
        if cached and (now_ts - cached["ts"]) < CACHE_TTL_SEC:
            return web.json_response(cached["data"])

    try:
        data = await asyncio.to_thread(_fetch_edupage_lessons_sync, subdomain, username, password)
    except BadCredentialsException:
        return web.json_response({"error": "Invalid Edupage login or password"}, status=401)
    except CaptchaException:
        return web.json_response({"error": "Edupage captcha required"}, status=429)
    except Exception as exc:
        return web.json_response({"error": f"Edupage error: {exc}"}, status=500)

    async with CACHE_LOCK:
        CACHE[cache_key] = {"ts": now_ts, "data": data}

    return web.json_response(data)


def create_app() -> web.Application:
    app = web.Application()
    app.router.add_get("/", handle_health)
    app.router.add_get("/health", handle_health)
    app.router.add_get("/edupage-next", handle_edupage_next)
    app.router.add_post("/edupage-next", handle_edupage_next)
    return app


if __name__ == "__main__":
    web.run_app(create_app(), host="0.0.0.0", port=PORT)
