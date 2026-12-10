import os
import time
from datetime import datetime
from zoneinfo import ZoneInfo
from aiohttp import web
from edupage_api import Edupage
from edupage_api.exceptions import BadCredentialsException, CaptchaException

DEFAULT_SUBDOMAIN = os.getenv("EDUPAGE_SUBDOMAIN", "zskopernikova")
DEFAULT_USERNAME = os.getenv("EDUPAGE_USERNAME", "")
DEFAULT_PASSWORD = os.getenv("EDUPAGE_PASSWORD", "")
API_TOKEN = os.getenv("API_TOKEN", "")
TIMEZONE = os.getenv("TIMEZONE", "Europe/Prague")
CACHE_TTL_SEC = 600  # кэш на 10 минут

# Кэш хранится отдельно под каждого пользователя/школу
cache_store = {}


def parse_time(time_str: str, tz: ZoneInfo) -> datetime:
    now = datetime.now(tz)
    hour, minute = map(int, time_str.split(":"))
    return now.replace(hour=hour, minute=minute, second=0, microsecond=0)


def fetch_from_edupage(subdomain: str, username: str, password: str):
    tz = ZoneInfo(TIMEZONE)
    now = datetime.now(tz)
    today = now.date()

    edupage = Edupage()
    edupage.login(username, password, subdomain)

    timetable = edupage.get_my_timetable(today)
    lessons = timetable.lessons if timetable and timetable.lessons else []

    formatted_lessons = []
    for lesson in lessons:
        if not lesson.start_time or not lesson.end_time:
            continue
        start_str = lesson.start_time.strftime("%H:%M")
        end_str = lesson.end_time.strftime("%H:%M")
        subject_name = lesson.subject.name if lesson.subject else "Урок"
        rooms = ", ".join([r.name for r in lesson.classrooms]) if lesson.classrooms else ""
        teachers = ", ".join([t.name for t in lesson.teachers]) if lesson.teachers else ""

        formatted_lessons.append({
            "subject": subject_name,
            "room": rooms,
            "teacher": teachers,
            "start": start_str,
            "end": end_str,
            "start_dt": parse_time(start_str, tz),
            "end_dt": parse_time(end_str, tz),
        })

    formatted_lessons.sort(key=lambda x: x["start_dt"])

    current_lesson = None
    next_lesson = None

    for item in formatted_lessons:
        if item["start_dt"] <= now <= item["end_dt"]:
            current_lesson = item
        elif item["start_dt"] > now and next_lesson is None:
            next_lesson = item

    def clean(item):
        if not item:
            return None
        return {
            "subject": item["subject"],
            "room": item["room"],
            "teacher": item["teacher"],
            "start": item["start"],
            "end": item["end"],
        }

    return {
        "currentLesson": clean(current_lesson),
        "nextLesson": clean(next_lesson),
    }


async def handle_next_lesson(request: web.Request):
    token = request.query.get("token", "")
    if API_TOKEN and token != API_TOKEN:
        return web.json_response({"error": "Unauthorized"}, status=401)

    subdomain = DEFAULT_SUBDOMAIN
    username = DEFAULT_USERNAME
    password = DEFAULT_PASSWORD

    if request.method == "POST":
        try:
            body = await request.json()
            if isinstance(body, dict):
                subdomain = (body.get("subdomain") or subdomain).strip()
                username = (body.get("username") or username).strip()
                password = body.get("password") or password
        except Exception:
            pass

    if not username or not password:
        return web.json_response({"error": "Missing Edupage credentials"}, status=400)

    cache_key = f"{subdomain}:{username}"
    now_ts = time.time()
    entry = cache_store.get(cache_key)

    if entry and (now_ts - entry["timestamp"]) < CACHE_TTL_SEC:
        return web.json_response(entry["data"])

    try:
        data = fetch_from_edupage(subdomain, username, password)
        cache_store[cache_key] = {"timestamp": now_ts, "data": data}
        return web.json_response(data)
    except CaptchaException:
        return web.json_response({"error": "Edupage requested CAPTCHA"}, status=403)
    except BadCredentialsException:
        return web.json_response({"error": "Invalid Edupage login/password"}, status=401)
    except Exception as e:
        return web.json_response({"error": str(e)}, status=500)


async def health(request: web.Request):
    return web.Response(text="OK")


app = web.Application()
app.router.add_get("/edupage-next", handle_next_lesson)
app.router.add_post("/edupage-next", handle_next_lesson)
app.router.add_get("/", health)

if __name__ == "__main__":
    port = int(os.getenv("PORT", "8000"))
    web.run_app(app, host="0.0.0.0", port=port)
