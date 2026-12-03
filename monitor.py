#!/usr/bin/env python3
"""
eOtinish monitor: периодически проверяет реестр (по умолчанию MY_ORG_TASK) на eotinish.gov.kz,
присылает в Telegram новые обращения, следит за сроками незакрытых и сам продлевает сессию
через /api/public/v1/refresh.

Только стандартная библиотека Python.
"""
import base64
import html
import json
import logging
import os
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, datetime, timedelta, timezone

# ---------------------------------------------------------------- config
BASE = os.environ.get("EOTINISH_BASE", "https://eotinish.gov.kz").rstrip("/")
REGISTRY_MODE = os.environ.get("REGISTRY_MODE", "MY_ORG_TASK")
PAGE_SIZE = int(os.environ.get("PAGE_SIZE", "100"))
MAX_PAGES = 20
TG_TOKEN = os.environ.get("TG_BOT_TOKEN", "")
TG_CHAT_ID = os.environ.get("TG_CHAT_ID", "").strip()
TG_API = os.environ.get("TG_API", "https://api.telegram.org").rstrip("/")
DEFAULT_INTERVAL = int(os.environ.get("CHECK_INTERVAL_MIN", "15"))
STATE_FILE = os.path.join(os.environ.get("STATE_DIR", "/data"), "state.json")
TZ = timezone(timedelta(hours=float(os.environ.get("TZ_OFFSET_HOURS", "5"))))
SHOW_APPLICANT = os.environ.get("SHOW_APPLICANT", "1") == "1"
SHOW_TEXT_CHARS = int(os.environ.get("SHOW_TEXT_CHARS", "300"))
DIGEST_HOUR = int(os.environ.get("DIGEST_HOUR", "9"))          # утренняя сводка
WARN_FROM_HOUR = int(os.environ.get("WARN_FROM_HOUR", "9"))    # предупреждения о сроках — только днём
WARN_TO_HOUR = int(os.environ.get("WARN_TO_HOUR", "22"))
DEAD_REMIND_HOUR = int(os.environ.get("DEAD_REMIND_HOUR", "18"))  # напоминание вернуть сессию
DEFAULT_REMIND = [7, 3, 1]
MAX_DETAILED = 10
MIN_INTERVAL, MAX_INTERVAL = 1, 180   # refresh живёт 4 ч — держим запас
UA = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 Safari/537.36"

# Какие статусы считаются закрытыми, пока не задан явный список командой /closed
CLOSED_RE = re.compile(r"EXECUTED|CLOSED|FINISHED|DONE|COMPLETED|ARCHIV|TERMINATED|CANCEL|REVOKED|WITHDRAWN|RETURNED_TO_APPLICANT",
                       re.I)

LOG_LEVEL = os.environ.get("LOG_LEVEL", "INFO").strip().upper()
logging.basicConfig(level=getattr(logging, LOG_LEVEL, logging.INFO), format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("eotinish")

JWT_RE = re.compile(r"eyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]*")

# ---------------------------------------------------------------- state
lock = threading.RLock()
wake = threading.Event()
state = {
    "access": None, "refresh": None,
    "seen": [], "initialized": False,
    "interval": DEFAULT_INTERVAL,
    "last_check": None, "last_ok": None, "last_error": None,
    "last_total": None, "new_total": 0, "last_new_at": None,
    "session_dead": False,
    # сроки
    "open_cache": [], "open_cache_at": None, "state_counts": {},
    "warned": {}, "remind": DEFAULT_REMIND, "closed_states": None,
    "last_digest_date": None, "last_dead_remind_date": None,
}


def load_state():
    try:
        with open(STATE_FILE, encoding="utf-8") as f:
            state.update(json.load(f))
    except FileNotFoundError:
        pass
    except Exception as e:  # noqa
        log.error("state load failed: %s", e)


def save_state():
    os.makedirs(os.path.dirname(STATE_FILE), exist_ok=True)
    tmp = STATE_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False)
    os.chmod(tmp, 0o600)
    os.replace(tmp, STATE_FILE)


# ---------------------------------------------------------------- helpers
def now_local():
    return datetime.now(TZ)


def jwt_payload(tok):
    try:
        p = tok.split(".")[1]
        p += "=" * (-len(p) % 4)
        return json.loads(base64.urlsafe_b64decode(p))
    except Exception:
        return {}


def jwt_exp(tok):
    return jwt_payload(tok).get("exp", 0) if tok else 0


def jwt_life(tok):
    p = jwt_payload(tok)
    return (p.get("exp", 0) - p.get("iat", 0)) if p else 0


def fmt_ts(ts):
    if not ts:
        return "—"
    return datetime.fromtimestamp(ts, TZ).strftime("%d.%m.%Y %H:%M")


def parse_local_date(iso):
    if not iso:
        return None
    try:
        d = datetime.fromisoformat(iso.replace("Z", "+00:00"))
        if d.tzinfo is None:
            d = d.replace(tzinfo=timezone.utc)
        return d.astimezone(TZ).date()
    except Exception:
        try:
            return date.fromisoformat(iso[:10])
        except Exception:
            return None


def fmt_date(iso):
    d = parse_local_date(iso)
    return d.strftime("%d.%m.%Y") if d else "—"


def days_left(iso):
    d = parse_local_date(iso)
    return (d - now_local().date()).days if d else None


def weekdays_between(d1, d2):
    """Число будних дней в интервале (d1, d2]."""
    n, d = 0, d1
    while d < d2:
        d += timedelta(days=1)
        if d.weekday() < 5:
            n += 1
    return n


def work_days_left(b):
    """Рабочие дни до срока, как на сайте (deadlineDays), с поправкой на будни после последней проверки."""
    wd = b.get("wdays")
    if wd is None:
        return None
    try:
        wd = int(wd)
        at = date.fromisoformat(b.get("wdays_at") or now_local().date().isoformat())
    except (TypeError, ValueError):
        return None
    return wd - weekdays_between(at, now_local().date())


def urgency(b):
    """Число для цвета и порогов: рабочие дни, если известны, иначе календарные."""
    d = days_left(b.get("deadline"))
    if d is not None and d <= 0:
        return d
    wd = work_days_left(b)
    return wd if wd is not None else d


def plural_days(n):
    n = abs(n)
    if n % 10 == 1 and n % 100 != 11:
        return f"{n} день"
    if n % 10 in (2, 3, 4) and n % 100 not in (12, 13, 14):
        return f"{n} дня"
    return f"{n} дней"


def esc(s):
    return html.escape(str(s or ""), quote=False)


def classify_tokens(found):
    """Из набора JWT выбрать access (короткий) и refresh (длинный)."""
    found = list(dict.fromkeys(found))
    if not found:
        return None, None
    if len(found) == 1:
        t = found[0]
        return (None, t) if jwt_life(t) > 3600 else (t, None)
    found.sort(key=jwt_life)
    return found[0], found[-1]


def extract_tokens(obj):
    """Ищет accessToken/refreshToken в ответе; иначе — любые JWT по времени жизни."""
    acc = ref = None

    def walk(o):
        nonlocal acc, ref
        if isinstance(o, dict):
            for k, v in o.items():
                kl = k.lower()
                if isinstance(v, str) and JWT_RE.fullmatch(v):
                    if "refresh" in kl:
                        ref = ref or v
                    elif "access" in kl or kl in ("token", "jwt", "id_token"):
                        acc = acc or v
                else:
                    walk(v)
        elif isinstance(o, list):
            for v in o:
                walk(v)

    walk(obj)
    if acc and ref:
        return acc, ref
    a2, r2 = classify_tokens(JWT_RE.findall(json.dumps(obj)))
    return acc or a2, ref or r2


# ---------------------------------------------------------------- HTTP
class HttpError(Exception):
    def __init__(self, status, body=""):
        super().__init__(f"HTTP {status}")
        self.status = status
        self.body = body


def http(method, url, data=None, headers=None, timeout=40):
    h = {"Accept": "application/json, text/plain, */*", "User-Agent": UA}
    h.update(headers or {})
    body = None
    if data is not None:
        body = json.dumps(data).encode()
        h["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=body, headers=h, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw = r.read().decode("utf-8", "replace")
            return json.loads(raw) if raw.strip() else {}
    except urllib.error.HTTPError as e:
        raise HttpError(e.code, e.read().decode("utf-8", "replace")[:300])


# ---------------------------------------------------------------- Telegram
def tg(method, **params):
    url = f"{TG_API}/bot{TG_TOKEN}/{method}"
    timeout = params.get("timeout", 0) + 15
    try:
        return http("POST", url, data=params, timeout=timeout)
    except HttpError as e:
        log.error("telegram %s: %s %s", method, e.status, e.body)
    except Exception as e:  # noqa
        log.error("telegram %s: %s", method, e)
    return {}


def send(text, chat_id=None):
    chat_id = chat_id or TG_CHAT_ID
    if not chat_id:
        log.warning("TG_CHAT_ID не задан, сообщение не отправлено: %s", text[:80])
        return
    # режем по строкам, чтобы не порвать HTML-теги
    chunk = ""
    for line in text.split("\n"):
        if len(chunk) + len(line) + 1 > 3900 and chunk:
            tg("sendMessage", chat_id=chat_id, text=chunk, parse_mode="HTML", disable_web_page_preview=True)
            chunk = ""
        chunk += line + "\n"
    if chunk.strip():
        tg("sendMessage", chat_id=chat_id, text=chunk, parse_mode="HTML", disable_web_page_preview=True)


# ---------------------------------------------------------------- eOtinish API
class SessionDead(Exception):
    pass


def do_refresh():
    """Обновляет пару токенов. SessionDead — если refresh отвергнут."""
    with lock:
        rt = state["refresh"]
    if not rt:
        raise SessionDead("нет refresh-токена")
    if jwt_exp(rt) and jwt_exp(rt) < time.time():
        raise SessionDead("refresh-токен истёк")
    url = f"{BASE}/api/public/v1/refresh"
    attempts = [
        ({"refreshToken": rt}, {}),
        ({"refreshToken": rt}, {"Authorization": f"Bearer {rt}"}),
        ({"token": rt}, {}),
    ]
    last = None
    for body, hdr in attempts:
        try:
            resp = http("POST", url, data=body, headers=hdr)
        except HttpError as e:
            last = e
            if e.status in (400, 401, 403, 404, 422):
                continue
            raise
        acc, ref = extract_tokens(resp)
        if not acc:
            last = HttpError(200, "в ответе нет access-токена")
            continue
        with lock:
            state["access"] = acc
            if ref:
                state["refresh"] = ref
            save_state()
        log.info("токены обновлены: access до %s, refresh до %s",
                 fmt_ts(jwt_exp(acc)), fmt_ts(jwt_exp(state["refresh"])))
        return
    raise SessionDead(f"refresh отклонён ({last})")


def ensure_access():
    with lock:
        acc = state["access"]
    if not acc or jwt_exp(acc) < time.time() + 90:
        do_refresh()


def api_get(url):
    for attempt in (1, 2):
        with lock:
            acc = state["access"]
        try:
            return http("GET", url, headers={"Authorization": f"Bearer {acc}",
                                             "Referer": f"{BASE}/appeal/my-org/{REGISTRY_MODE}"})
        except HttpError as e:
            if e.status == 401 and attempt == 1:
                do_refresh()
                continue
            if e.status == 401:
                raise SessionDead("API отвечает 401 даже после обновления токена")
            raise


def fetch_all():
    """Все обращения реестра (новые сверху) и общее число."""
    ensure_access()
    items, total, page = [], 0, 0
    while page < MAX_PAGES:
        q = urllib.parse.urlencode({"page": page, "size": PAGE_SIZE, "sort": "id,desc",
                                    "registryMode": REGISTRY_MODE})
        data = api_get(f"{BASE}/api/private/v1/pa/appeals/search?{q}")
        chunk = data.get("content") or []
        items += chunk
        total = data.get("totalElements", len(items))
        pages = data.get("totalPages") or 1
        page += 1
        if not chunk or page >= pages or data.get("last"):
            break
    return items, total


# ---------------------------------------------------------------- appeals
def appeal_state(x):
    return x.get("currentState") or ""


def is_closed_state(st):
    with lock:
        explicit = state["closed_states"]
    if explicit is not None:
        return st in explicit
    return bool(CLOSED_RE.search(st or ""))


def brief(x):
    a = x.get("application") or {}
    return {"id": str(x.get("id")), "sid": x.get("sid") or x.get("id"),
            "reg": x.get("regNumber") or str(x.get("id")),
            "deadline": x.get("deadline"), "state": appeal_state(x),
            "wdays": x.get("deadlineDays"), "wdays_at": now_local().date().isoformat(),
            "wstate": x.get("currentWorkingState") or "",
            "type": (a.get("type") or {}).get("nameRu") or ""}


def link(sid):
    return f'<a href="{BASE}/appeal/view/{esc(sid)}">открыть</a>'


def applicant_name(a):
    ap = (a or {}).get("applicant") or {}
    if ap.get("companyName"):
        return ap["companyName"]
    fio = " ".join(x for x in (ap.get("personSecondName"), ap.get("personFirstName"),
                               ap.get("personMiddleName")) if x)
    return fio or "—"


def deadline_icon(d):
    if d is None:
        return "⚪"
    if d < 0:
        return "⛔"
    if d < 3:
        return "🔴"
    if d <= 7:
        return "🟡"
    return "🟢"


def left_text(d, wd=None):
    if d is None:
        return "срок не указан"
    if d < 0:
        return f"просрочено на {plural_days(d)}"
    if d == 0:
        return "срок <b>сегодня</b>"
    if wd is not None:
        return f"осталось <b>{max(wd, 0)} раб. дн.</b> ({d} календ.)"
    return f"осталось <b>{plural_days(d)}</b>"


def format_appeal(x):
    a = x.get("application") or {}
    cat = (a.get("issueCategory") or {}).get("nameRu")
    typ = (a.get("type") or {}).get("nameRu")
    b = {"deadline": x.get("deadline"), "wdays": x.get("deadlineDays"),
         "wdays_at": now_local().date().isoformat()}
    d = days_left(x.get("deadline"))
    lines = [f"🆕 <b>Новое обращение</b> {esc(x.get('regNumber') or x.get('id'))}"]
    if typ:
        lines.append(f"📄 {esc(typ)}")
    lines.append(f"📅 Поступило: {fmt_date(x.get('startDate'))}")
    lines.append(f"{deadline_icon(urgency(b))} Срок: <b>{fmt_date(x.get('deadline'))}</b> — "
                 f"{left_text(d, work_days_left(b))}")
    if SHOW_APPLICANT:
        lines.append(f"👤 {esc(applicant_name(a))}")
    if cat:
        lines.append(f"📂 {esc(cat)}")
    if x.get("currentState"):
        lines.append(f"🔖 Статус: {esc(x['currentState'])}")
    desc = (x.get("description") or "").strip()
    if SHOW_TEXT_CHARS and desc:
        short = desc[:SHOW_TEXT_CHARS] + ("…" if len(desc) > SHOW_TEXT_CHARS else "")
        lines.append(f"📝 {esc(short)}")
    lines.append(f"🔗 {link(x.get('sid') or x.get('id'))}")
    return "\n".join(lines)


def open_sorted():
    with lock:
        items = list(state["open_cache"])
    return sorted(items, key=lambda b: (days_left(b["deadline"]) is None, days_left(b["deadline"]) or 0))


def stale_note():
    with lock:
        at, dead = state["open_cache_at"], state["session_dead"]
    if at and (dead or time.time() - at > 2 * 3600):
        return f"\n<i>Данные на {fmt_ts(at)}" + (" — сессия у бота сейчас не активна" if dead else "") + "</i>"
    return ""


def open_list_text(title="📋 <b>Незакрытые обращения</b>"):
    items = open_sorted()
    with lock:
        has_data = state["open_cache_at"] is not None
    if not has_data:
        return "Данных пока нет — дождитесь первой успешной проверки."
    if not items:
        return "✅ Незакрытых обращений нет." + stale_note()
    lines = [f"{title}: {len(items)}"]
    for b in items:
        d = days_left(b["deadline"])
        st = f" · {esc(b['wstate'] or b['state'])}" if (b["wstate"] or b["state"]) else ""
        lines.append(f"{deadline_icon(urgency(b))} {esc(b['reg'])} — до <b>{fmt_date(b['deadline'])}</b>, "
                     f"{left_text(d, work_days_left(b))}{st} · {link(b['sid'])}")
    return "\n".join(lines) + stale_note()


def open_summary():
    items = open_sorted()
    with lock:
        has_data = state["open_cache_at"] is not None
    if not has_data:
        return "Незакрытых: —"
    if not items:
        return "Незакрытых: 0"
    b = items[0]
    d = days_left(b["deadline"])
    near = f", ближайший срок {fmt_date(b['deadline'])}" + (f" ({left_text(d, work_days_left(b))})" if d is not None else "")
    return f"Незакрытых: {len(items)}{near}"


# ---------------------------------------------------------------- deadline warnings
def warn_bucket(d, thresholds):
    if d is None:
        return None
    if d < 0:
        return "overdue"
    if d == 0:
        return "0"
    fit = [t for t in sorted(thresholds) if d <= t]
    return f"t{fit[0]}" if fit else None


def warn_text(b, d):
    wd = work_days_left(b)
    if d < 0:
        head = f"⛔ <b>Срок истёк</b> {plural_days(d)} назад"
    elif d == 0:
        head = "🔴 <b>Срок сегодня</b>"
    elif wd is not None:
        head = f"⏰ <b>До срока {max(wd, 0)} раб. дн.</b> ({d} календ.)"
    else:
        head = f"⏰ <b>До срока {plural_days(d)}</b>"
    return (f"{head} — {esc(b['reg'])}\n"
            f"Срок: {fmt_date(b['deadline'])}" + (f" · {esc(b['type'])}" if b["type"] else "") +
            f"\n🔗 {link(b['sid'])}")


def run_deadline_warnings(force_hour_ok=False):
    hour = now_local().hour
    if not force_hour_ok and not (WARN_FROM_HOUR <= hour < WARN_TO_HOUR):
        return
    with lock:
        thresholds = list(state["remind"])
        warned = state["warned"]
        items = list(state["open_cache"])
    msgs = []
    for b in items:
        d = days_left(b["deadline"])
        key = warn_bucket(urgency(b), thresholds)
        if key and key not in warned.get(b["id"], []):
            warned.setdefault(b["id"], []).append(key)
            msgs.append(warn_text(b, d))
    if msgs:
        with lock:
            save_state()
        note = stale_note()
        for m in msgs:
            send(m + note)


def daily_tasks():
    now = now_local()
    today = now.date().isoformat()
    with lock:
        digest_due = now.hour >= DIGEST_HOUR and state["last_digest_date"] != today and state["open_cache_at"]
        dead_due = (state["session_dead"] and now.hour >= DEAD_REMIND_HOUR
                    and state["last_dead_remind_date"] != today)
    if digest_due:
        with lock:
            state["last_digest_date"] = today
            save_state()
        send(open_list_text("☀️ <b>Сводка на утро. Незакрытые обращения</b>"))
    run_deadline_warnings()
    if dead_due:
        with lock:
            state["last_dead_remind_date"] = today
            save_state()
        send("🔔 Сессия eOtinish всё ещё не у бота — новые обращения сейчас не отслеживаются.\n"
             "Когда закончите работу на сайте, нажмите закладку «Передать боту» и пришлите результат сюда. /howto")


# ---------------------------------------------------------------- check
def check(manual=False, reply_to=None):
    now = time.time()
    with lock:
        state["last_check"] = now
        dead = state["session_dead"]
    if dead and not manual:
        return
    try:
        items, total = fetch_all()
    except SessionDead as e:
        log.warning("сессия потеряна: %s", e)
        with lock:
            was_alive = not state["session_dead"]
            state["session_dead"] = True
            state["last_error"] = f"сессия: {e}"
            save_state()
        if was_alive:
            send("🔌 <b>Сессия eOtinish перехвачена</b> — скорее всего, был вход на сайт с другого устройства "
                 "или выход.\nКогда закончите работу на сайте — нажмите закладку «Передать боту» "
                 "и пришлите результат сюда. Инструкция — /howto", reply_to)
        elif manual:
            send("⚠️ Сессии нет — нужно передать токен. /howto", reply_to)
        return
    except Exception as e:  # сеть, 5xx и т.п. — временная ошибка
        log.error("ошибка проверки: %s", e)
        with lock:
            state["last_error"] = str(e)
            save_state()
        if manual:
            send(f"❌ Ошибка проверки: {esc(e)}", reply_to)
        return

    counts = {}
    for x in items:
        k = appeal_state(x) or "(пусто)"
        w = x.get("currentWorkingState") or ""
        c = counts.setdefault(k, {"n": 0, "w": {}})
        c["n"] += 1
        if w:
            c["w"][w] = c["w"].get(w, 0) + 1
    open_now = [brief(x) for x in items if not is_closed_state(appeal_state(x))]

    with lock:
        seen = set(map(str, state["seen"]))
        new = [x for x in items if str(x.get("id")) not in seen]
        first_run = not state["initialized"]
        state["seen"] = (list(map(str, state["seen"])) + [str(x.get("id")) for x in new])[-5000:]
        state["initialized"] = True
        state["session_dead"] = False
        state["last_dead_remind_date"] = None
        state["last_ok"] = now
        state["last_error"] = None
        state["last_total"] = total
        state["state_counts"] = counts
        state["open_cache"] = open_now
        state["open_cache_at"] = now
        open_ids = {b["id"] for b in open_now}
        state["warned"] = {k: v for k, v in state["warned"].items() if k in open_ids}
        # для только что пришедших и для первого запуска: текущий порог уже «показан»
        fresh = open_ids if first_run else {str(x.get("id")) for x in new}
        for b in open_now:
            if b["id"] in fresh:
                key = warn_bucket(urgency(b), state["remind"])
                if key:
                    state["warned"].setdefault(b["id"], [])
                    if key not in state["warned"][b["id"]]:
                        state["warned"][b["id"]].append(key)
        if new and not first_run:
            state["new_total"] += len(new)
            state["last_new_at"] = now
        save_state()

    log.info("проверка: всего %s, новых %s, незакрытых %s%s", total, len(new), len(open_now),
             " (первый запуск)" if first_run else "")
    if first_run:
        send(f"✅ Мониторинг запущен. Сейчас в списке {total} обращений — о новых сообщу. "
             f"Интервал: {state['interval']} мин.\n\n" + open_list_text())
        return
    if new:
        new.sort(key=lambda x: str(x.get("startDate") or ""))
        for x in new[:MAX_DETAILED]:
            send(format_appeal(x))
        if len(new) > MAX_DETAILED:
            rest = ", ".join(esc(x.get("regNumber") or x.get("id")) for x in new[MAX_DETAILED:])
            send(f"…и ещё {len(new) - MAX_DETAILED}: {rest}")
    elif manual:
        send(f"✔️ Новых нет. Всего в списке: {total}.\n{open_summary()}", reply_to)


def seconds_to_next_hour_mark():
    """Секунды до ближайшего из DIGEST_HOUR / WARN_FROM_HOUR / DEAD_REMIND_HOUR (+1 мин)."""
    now = now_local()
    best = None
    for h in {DIGEST_HOUR, WARN_FROM_HOUR, DEAD_REMIND_HOUR}:
        t = now.replace(hour=h, minute=1, second=0, microsecond=0)
        if t <= now:
            t += timedelta(days=1)
        s = (t - now).total_seconds()
        best = s if best is None else min(best, s)
    return best


def checker_loop():
    while True:
        try:
            check()
        except Exception as e:  # noqa
            log.exception("check crashed: %s", e)
        try:
            daily_tasks()
        except Exception as e:  # noqa
            log.exception("daily tasks crashed: %s", e)
        with lock:
            interval = state["interval"] * 60
        wake.wait(min(interval, seconds_to_next_hour_mark()))
        wake.clear()


# ---------------------------------------------------------------- bot texts
HELP = (
    "<b>Мониторинг eOtinish</b>\n\n"
    "/check — проверить сейчас\n"
    "/open — незакрытые обращения и сроки\n"
    "/status — состояние мониторинга и сессии\n"
    "/interval N — проверять каждые N минут (1–180)\n"
    "/remind 7 3 1 — за сколько рабочих дней предупреждать о сроке\n"
    "/token … — передать сессию боту\n"
    "/howto — как передать сессию (закладка)\n"
    "/states — какие статусы встречаются (настройка)\n"
    "/closed … — какие статусы считать закрытыми\n"
    "/help — эта справка"
)

BOOKMARKLET = (
    "javascript:(async()=>{try{const k=Object.keys(localStorage).find(k=>k.includes('-auth'));"
    "if(!k)return alert('Не вижу сессии eOtinish. Откройте eotinish.gov.kz и войдите.');"
    "const a=JSON.parse(localStorage[k]);if(!a.refreshToken)return alert('Нет токена — войдите на сайт.');"
    "const s='/token '+a.accessToken+' '+a.refreshToken;"
    "try{await navigator.clipboard.writeText(s)}catch(e){prompt('Скопируйте вручную (Ctrl+C) и вставьте боту:',s)}"
    "localStorage.removeItem(k);"
    "alert('Скопировано. Вставьте в чат бота. Сессия в этом браузере закрыта.');"
    "location.replace('about:blank')}catch(e){alert('Ошибка: '+e)}})()"
)

CONSOLE_SNIPPET = ("(()=>{const k=Object.keys(localStorage).find(k=>k.includes('-auth'));"
                   "const a=JSON.parse(localStorage[k]);copy('/token '+a.accessToken+' '+a.refreshToken);"
                   "console.log('Скопировано, вставьте боту')})()")

HOWTO = (
    "<b>Как передать сессию боту</b>\n\n"
    "У eOtinish одна сессия на пользователя: пока вы работаете на сайте, бот её не видит. "
    "Закончили работу — передайте сессию боту.\n\n"
    "<b>Один раз: создать закладку «Передать боту»</b>\n"
    "1. Нажмите на код ниже — он скопируется.\n"
    "2. В Chrome: Ctrl+Shift+O (Диспетчер закладок) → ⋮ → «Добавить закладку». "
    "Название: <i>Передать боту</i>, в поле URL вставьте скопированный код.\n"
    "3. Включите панель закладок: Ctrl+Shift+B.\n\n"
    f"<code>{html.escape(BOOKMARKLET)}</code>\n\n"
    "<b>Каждый раз, закончив работу на eotinish.gov.kz</b>\n"
    "1. <b>Не нажимайте «Выйти».</b> На любой странице сайта кликните закладку «Передать боту».\n"
    "2. Появится «Скопировано» — вставьте сюда и отправьте. Бот удалит это сообщение из чата.\n"
    "3. Закладка сама закрывает сессию в браузере (страница станет пустой), "
    "чтобы сайт не выкинул бота автовыходом.\n\n"
    "Захотите снова поработать на сайте — просто войдите. Бот сообщит, что сессию перехватили, "
    "и подождёт, пока вы её вернёте.\n\n"
    "<i>Запасной способ без закладки:</i> F12 → Console → вставить строку и Enter "
    "(если Chrome не даёт вставить — сначала введите <code>allow pasting</code>):\n"
    f"<code>{html.escape(CONSOLE_SNIPPET)}</code>"
)


def fmt_left(ts):
    if not ts:
        return "—"
    left = int(ts - time.time())
    if left <= 0:
        return f"{fmt_ts(ts)} (истёк)"
    h, m = divmod(left // 60, 60)
    return f"{fmt_ts(ts)} (ещё {h} ч {m} мин)" if h else f"{fmt_ts(ts)} (ещё {m} мин)"


def status_text():
    with lock:
        s = dict(state)
    sess = "❌ не у бота — передайте закладкой (/howto)" if s["session_dead"] or not s["refresh"] else "✅ активна"
    nxt = (s["last_check"] or time.time()) + s["interval"] * 60
    lines = [
        "<b>Статус мониторинга</b>",
        f"Сессия: {sess}",
        f"Access до: {fmt_left(jwt_exp(s['access']))}",
        f"Refresh до: {fmt_left(jwt_exp(s['refresh']))}",
        f"Интервал: {s['interval']} мин",
        f"Последняя проверка: {fmt_ts(s['last_check'])}",
        f"Последняя успешная: {fmt_ts(s['last_ok'])}",
        f"Следующая: ~{fmt_ts(nxt)}",
        f"Обращений в списке: {s['last_total'] if s['last_total'] is not None else '—'}",
        open_summary(),
        f"Новых с запуска: {s['new_total']}" + (f" (последнее {fmt_ts(s['last_new_at'])})" if s["last_new_at"] else ""),
        f"Предупреждать о сроке за: {', '.join(map(str, s['remind'])) or '—'} раб. дн., в день срока и при просрочке",
        f"Сводка: ежедневно в {DIGEST_HOUR}:00",
    ]
    if s["last_error"]:
        lines.append(f"Последняя ошибка: {esc(s['last_error'])}")
    return "\n".join(lines)


def states_text():
    with lock:
        counts = dict(state["state_counts"])
        explicit = state["closed_states"]
    if not counts:
        return "Данных пока нет — дождитесь успешной проверки."
    mode = ("заданы вручную: " + ", ".join(explicit)) if explicit is not None else "определяются автоматически"
    lines = [f"<b>Статусы в реестре</b> (закрытые {esc(mode)})"]
    for st, c in sorted(counts.items(), key=lambda kv: -kv[1]["n"]):
        mark = "✅ закрыт" if is_closed_state("" if st == "(пусто)" else st) else "📌 открыт"
        ws = ", ".join(f"{esc(k)}: {v}" for k, v in c["w"].items())
        lines.append(f"<code>{esc(st)}</code> — {c['n']} шт. · {mark}" + (f"\n    рабочие статусы: {ws}" if ws else ""))
    lines.append("\nЕсли что-то отнесено неверно: <code>/closed СТАТУС1 СТАТУС2</code> — "
                 "явно задать закрытые статусы; <code>/closed auto</code> — вернуть автоопределение.")
    return "\n".join(lines)


# ---------------------------------------------------------------- bot commands
def cmd_token(arg, chat_id, msg_id):
    tg("deleteMessage", chat_id=chat_id, message_id=msg_id)
    acc, ref = classify_tokens(JWT_RE.findall(arg))
    if not ref:
        send("❌ Не нашёл refresh-токен в сообщении. Инструкция — /howto", chat_id)
        return
    if jwt_exp(ref) < time.time():
        send("❌ Этот refresh-токен уже истёк. Войдите на сайт заново — /howto", chat_id)
        return
    with lock:
        state["refresh"] = ref
        state["access"] = acc if acc and jwt_exp(acc) > time.time() + 90 else None
        state["session_dead"] = False
        state["last_dead_remind_date"] = None
        save_state()
    send(f"🔑 Сессия принята (сообщение удалено). Refresh до {fmt_ts(jwt_exp(ref))}. Проверяю…", chat_id)
    check(manual=True, reply_to=chat_id)


def handle(msg):
    chat_id = str(msg["chat"]["id"])
    text = (msg.get("text") or "").strip()
    if not TG_CHAT_ID:
        send(f"Ваш chat_id: <code>{chat_id}</code>\nВпишите его в TG_CHAT_ID и перезапустите контейнер.", chat_id)
        return
    if chat_id != TG_CHAT_ID:
        log.warning("сообщение из чужого чата %s проигнорировано", chat_id)
        return
    if not text.startswith("/"):
        if JWT_RE.search(text):          # вставили токены без команды
            cmd_token(text, chat_id, msg["message_id"])
        else:
            send(HELP, chat_id)
        return
    cmd, _, arg = text.partition(" ")
    cmd = cmd.split("@")[0].lower()
    arg = arg.strip()
    if cmd in ("/start", "/help"):
        send(HELP, chat_id)
    elif cmd == "/howto":
        send(HOWTO, chat_id)
    elif cmd == "/status":
        send(status_text(), chat_id)
    elif cmd == "/open":
        send(open_list_text(), chat_id)
    elif cmd == "/states":
        send(states_text(), chat_id)
    elif cmd == "/check":
        send("🔄 Проверяю…", chat_id)
        threading.Thread(target=check, kwargs={"manual": True, "reply_to": chat_id}, daemon=True).start()
    elif cmd == "/interval":
        if not arg:
            send(f"Сейчас: каждые {state['interval']} мин. Изменить: /interval 10", chat_id)
            return
        try:
            n = int(arg)
            if not MIN_INTERVAL <= n <= MAX_INTERVAL:
                raise ValueError
        except ValueError:
            send(f"Укажите число минут от {MIN_INTERVAL} до {MAX_INTERVAL}, например /interval 10", chat_id)
            return
        with lock:
            state["interval"] = n
            save_state()
        wake.set()
        send(f"⏱ Интервал: каждые {n} мин.", chat_id)
    elif cmd == "/remind":
        if not arg:
            send(f"Сейчас предупреждаю за {', '.join(map(str, state['remind'])) or '—'} раб. дн., "
                 "а также в день срока и при просрочке.\nИзменить: /remind 7 3 1 · отключить пороги: /remind off",
                 chat_id)
            return
        if arg.lower() in ("off", "0", "нет"):
            vals = []
        else:
            try:
                vals = sorted({int(v) for v in re.split(r"[\s,;]+", arg) if v}, reverse=True)
                if not vals or any(v < 1 or v > 60 for v in vals):
                    raise ValueError
            except ValueError:
                send("Укажите дни через пробел (1–60), например /remind 7 3 1", chat_id)
                return
        with lock:
            state["remind"] = vals
            save_state()
        send(f"🔔 Предупреждения: за {', '.join(map(str, vals)) or '—'} раб. дн., в день срока и при просрочке.", chat_id)
    elif cmd == "/closed":
        if not arg:
            send(states_text(), chat_id)
            return
        with lock:
            state["closed_states"] = None if arg.lower() == "auto" else [s for s in re.split(r"[\s,;]+", arg) if s]
            save_state()
        send("Принято. Пересчитываю…", chat_id)
        threading.Thread(target=lambda: (check(manual=True, reply_to=chat_id), send(states_text(), chat_id)),
                         daemon=True).start()
    elif cmd == "/token":
        if not arg:
            send(HOWTO, chat_id)
        else:
            cmd_token(arg, chat_id, msg["message_id"])
    else:
        send(HELP, chat_id)


def bot_loop():
    tg("setMyCommands", commands=[
        {"command": "check", "description": "Проверить сейчас"},
        {"command": "open", "description": "Незакрытые и сроки"},
        {"command": "status", "description": "Состояние мониторинга"},
        {"command": "interval", "description": "Интервал проверки, мин"},
        {"command": "remind", "description": "За сколько раб. дней предупреждать"},
        {"command": "token", "description": "Передать сессию"},
        {"command": "howto", "description": "Как передать сессию (закладка)"},
        {"command": "states", "description": "Статусы в реестре"},
        {"command": "help", "description": "Справка"},
    ])
    offset = None
    while True:
        params = {"timeout": 50, "allowed_updates": ["message"]}
        if offset:
            params["offset"] = offset
        r = tg("getUpdates", **params)
        if not r.get("ok"):
            time.sleep(5)
            continue
        for u in r.get("result", []):
            offset = u["update_id"] + 1
            if "message" in u:
                try:
                    handle(u["message"])
                except Exception as e:  # noqa
                    log.exception("handler: %s", e)


# ---------------------------------------------------------------- main
def main():
    if not TG_TOKEN:
        raise SystemExit("Не задан TG_BOT_TOKEN")
    load_state()
    env_tokens = os.environ.get("EOTINISH_TOKENS", "")
    if env_tokens and not state["refresh"]:
        a, r = classify_tokens(JWT_RE.findall(env_tokens))
        state["access"], state["refresh"] = a, r
        save_state()
    log.info("старт: интервал %s мин, сессия %s", state["interval"], "есть" if state["refresh"] else "нет")
    threading.Thread(target=bot_loop, daemon=True).start()
    if not state["refresh"]:
        state["session_dead"] = True
        save_state()
        send("👋 Бот мониторинга eOtinish запущен, но сессии пока нет.\n"
             "Передайте её — инструкция /howto")
    checker_loop()


if __name__ == "__main__":
    main()
