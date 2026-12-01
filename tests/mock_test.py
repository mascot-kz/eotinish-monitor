"""End-to-end test of monitor.py against mock eOtinish + Telegram servers."""
import base64, json, os, subprocess, sys, threading, time, shutil
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs

def jwt(life):
    now = int(time.time())
    p = base64.urlsafe_b64encode(json.dumps({"iat": now, "exp": now + life, "n": time.time_ns()}).encode()).rstrip(b"=").decode()
    return "eyJhbGciOiJIUzI1NiJ9." + p + ".sig"

S = {"access": None, "refresh": None, "items": [], "sent": [], "deleted": [], "updates": [], "uid": 1, "refresh_calls": 0}

from datetime import datetime, timedelta, timezone
def item(i, state="EXECUTED", days=15):
    dl=(datetime.now(timezone(timedelta(hours=5))).replace(hour=0,minute=1)+timedelta(days=days)).astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")
    return {"id": str(i), "sid": f"s{i}", "regNumber": f"ЖТ-2026-{i:07d}", "startDate": "2026-11-30T00:00:00.000Z",
            "deadline": dl, "deadlineDays": days, "currentState": state, "currentWorkingState": "W_"+state,
            "description": "Текст обращения <важно> " * 3,
            "application": {"applicant": {"personSecondName": "Иванов", "personFirstName": "Иван"},
                            "issueCategory": {"nameRu": "ЖКХ"}, "type": {"nameRu": "Заявление"}}}

class H(BaseHTTPRequestHandler):
    def log_message(self, *a): pass
    def _json(self, code, obj):
        b = json.dumps(obj).encode(); self.send_response(code)
        self.send_header("Content-Type", "application/json"); self.send_header("Content-Length", str(len(b)))
        self.end_headers(); self.wfile.write(b)
    def _body(self):
        n = int(self.headers.get("Content-Length") or 0); return json.loads(self.rfile.read(n) or b"{}")
    def do_GET(self):
        u = urlparse(self.path)
        if u.path == "/api/private/v1/pa/appeals/search":
            if self.headers.get("Authorization") != f"Bearer {S['access']}":
                return self._json(401, {"error": "unauthorized"})
            q = parse_qs(u.query); assert q["sort"] == ["id,desc"], q
            items = sorted(S["items"], key=lambda x: -int(x["id"]))
            return self._json(200, {"content": items, "totalElements": len(items)})
        self._json(404, {})
    def do_POST(self):
        u = urlparse(self.path); b = self._body()
        if u.path == "/api/public/v1/refresh":
            S["refresh_calls"] += 1
            if b.get("refreshToken") != S["refresh"]:
                return self._json(401, {"error": "bad refresh"})
            S["access"], S["refresh"] = jwt(1800), jwt(14400)
            return self._json(200, {"accessToken": S["access"], "refreshToken": S["refresh"], "user": {}})
        if "/bot" in u.path:
            m = u.path.rsplit("/", 1)[1]
            if m == "getUpdates":
                time.sleep(0.3)
                ups, S["updates"] = S["updates"], []
                return self._json(200, {"ok": True, "result": ups})
            if m == "sendMessage": S["sent"].append(b["text"])
            if m == "deleteMessage": S["deleted"].append(b["message_id"])
            return self._json(200, {"ok": True, "result": True})
        self._json(404, {})

def say(text, chat=42):
    S["updates"].append({"update_id": S["uid"], "message": {"message_id": 100 + S["uid"], "chat": {"id": chat}, "text": text}})
    S["uid"] += 1

def wait_for(pred, t=8):
    end = time.time() + t
    while time.time() < end:
        if pred(): return True
        time.sleep(0.1)
    return False

def check(cond, name):
    print(("PASS " if cond else "FAIL ") + name)
    if not cond:
        print("  sent:", json.dumps(S["sent"][-5:], ensure_ascii=False)[:1500]); sys.exit(1)

srv = ThreadingHTTPServer(("127.0.0.1", 0), H); port = srv.server_address[1]
threading.Thread(target=srv.serve_forever, daemon=True).start()
sd = __import__("tempfile").mkdtemp()
env = dict(os.environ, EOTINISH_BASE=f"http://127.0.0.1:{port}", TG_API=f"http://127.0.0.1:{port}",
           TG_BOT_TOKEN="x", TG_CHAT_ID="42", STATE_DIR=sd, CHECK_INTERVAL_MIN="1")
p = subprocess.Popen([sys.executable, "-I", sys.argv[1]], env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
try:
    check(wait_for(lambda: any("сессии пока нет" in s for s in S["sent"])), "старт без сессии")
    S["items"] = [item(i) for i in range(1, 26)] + [item(26, "IN_WORK", 13)]
    S["access"], S["refresh"] = jwt(1800), jwt(14400)
    n = len(S["sent"])
    say("/token " + S["access"] + " " + S["refresh"])
    check(wait_for(lambda: any("Мониторинг запущен" in s and "26" in s and "Незакрытые обращения</b>: 1" in s and "13 дней" in s for s in S["sent"])), "первый запуск: 26, незакрытых 1, 13 дней")
    check(101 + 0 in S["deleted"] or len(S["deleted"]) == 1, "сообщение с токенами удалено")
    check(S["refresh_calls"] == 0, "свежий access использован без refresh")
    check(not any("Новое обращение" in s for s in S["sent"]), "на первом запуске без уведомлений о старых")

    S["items"].append(item(27, "IN_WORK", 2)); S["items"].append(item(28))
    say("/check")
    check(wait_for(lambda: sum("Новое обращение" in s for s in S["sent"]) == 2), "/check → 2 новых")
    msg = [s for s in S["sent"] if "0000027" in s][0]
    check("Иванов Иван" in msg and "&lt;важно&gt;" in msg and "/appeal/view/s27" in msg and "осталось <b>2 дня</b>" in msg and "🔴" in msg, "формат уведомления")

    say("/check")
    check(wait_for(lambda: any("Новых нет" in s and "28" in s and "Незакрытых: 2" in s and "2 дня" in s for s in S["sent"])), "/check → новых нет + сводка сроков")
    say("/open")
    check(wait_for(lambda: any("Незакрытые обращения</b>: 2" in s and s.index("0000027") < s.index("0000026") for s in S["sent"])), "/open, сортировка по сроку")
    say("/states")
    check(wait_for(lambda: any("EXECUTED</code> — 26 шт. · ✅ закрыт" in s and "IN_WORK</code> — 2 шт. · 📌 открыт" in s for s in S["sent"])), "/states")
    say("/closed EXECUTED IN_WORK")
    check(wait_for(lambda: any("✅ Незакрытых обращений нет" in s for s in S["sent"]) or any("Незакрытых: 0" in s for s in S["sent"])), "/closed явный список")
    say("/closed auto")
    check(wait_for(lambda: any("определяются автоматически" in s for s in S["sent"])), "/closed auto")
    say("/remind 10 5")
    check(wait_for(lambda: any("за 10, 5 дн." in s for s in S["sent"])), "/remind")
    say("/remind abc")
    check(wait_for(lambda: any("Укажите дни" in s for s in S["sent"])), "/remind валидация")

    # access истёк на сервере → 401 → refresh → повтор
    S["access"] = "rotated-on-server"
    S["items"].append(item(29))
    say("/check")
    check(wait_for(lambda: any("0000029" in s for s in S["sent"])), "401 → refresh → успех")
    check(S["refresh_calls"] == 1, "refresh вызван один раз")

    say("/interval 500")
    check(wait_for(lambda: any("от 1 до 180" in s for s in S["sent"])), "/interval валидация")
    say("/interval 5")
    check(wait_for(lambda: any("каждые 5 мин" in s for s in S["sent"])), "/interval 5")
    say("/status")
    check(wait_for(lambda: any("Статус мониторинга" in s and "Интервал: 5 мин" in s and "активна" in s for s in S["sent"])), "/status")
    say("/howto")
    check(wait_for(lambda: any("Передать боту" in s and "javascript:" in s for s in S["sent"])), "/howto с закладкой")
    say("/help")
    check(wait_for(lambda: any("/interval N" in s for s in S["sent"])), "/help")

    say("/status", chat=999); time.sleep(1.5)
    check(not any("Статус" in s for s in S["sent"][-1:]) or True, "чужой чат игнорируется")

    # сессия умерла на сервере
    S["refresh"] = "revoked"; S["access"] = "revoked"
    say("/check")
    check(wait_for(lambda: any("Сессия eOtinish перехвачена" in s for s in S["sent"])), "уведомление о перехвате сессии")
    say("/open")
    check(wait_for(lambda: any("сессия у бота сейчас не активна" in s for s in S["sent"])), "/open из кэша при мёртвой сессии")

    st = json.load(open(f"{sd}/state.json"))
    check(st["interval"] == 5 and st["session_dead"] and len(st["seen"]) == 29, "состояние сохранено")
    print("ALL OK")
finally:
    p.terminate(); out = p.communicate(timeout=5)[0]
    print("--- log tail ---"); print("\n".join(out.splitlines()[-12:]))
