import sys, importlib.util, os
from datetime import datetime, timedelta, timezone
os.environ.update(STATE_DIR=__import__("tempfile").mkdtemp(), TG_BOT_TOKEN="x", TG_CHAT_ID="1")
spec = importlib.util.spec_from_file_location("m", sys.argv[1]); m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m)
sent = []; m.send = lambda t, chat_id=None: sent.append(t)
TZ = m.TZ; clock = {"now": datetime(2026,12,2,8,0,tzinfo=TZ)}
m.now_local = lambda: clock["now"]
def dl(days): return (datetime(2026,12,2,0,1,tzinfo=TZ)+timedelta(days=days)).astimezone(timezone.utc).isoformat().replace("+00:00","Z")
def at(day, h): clock["now"] = datetime(2026,12,day,h,5,tzinfo=TZ)
def ok(c, n): print(("PASS " if c else "FAIL ")+n) or (c or (print(sent[-3:]), sys.exit(1)))
m.state.update(open_cache=[{"id":"A","sid":"sA","reg":"REG-A","deadline":dl(8),"state":"IN_WORK","wstate":"","type":"Заявление"},
                           {"id":"B","sid":"sB","reg":"REG-B","deadline":dl(13),"state":"IN_WORK","wstate":"","type":""}],
               open_cache_at=datetime(2026,12,2,8,0,tzinfo=TZ).timestamp(), remind=[7,3,1], warned={})
at(2,8); m.daily_tasks(); ok(not sent, "до 9:00 ничего")
at(2,9); m.daily_tasks(); ok(len(sent)==1 and "Сводка на утро" in sent[0] and "REG-A" in sent[0], "сводка в 9:00, A=8 дн. без предупреждения")
m.daily_tasks(); ok(len(sent)==1, "сводка один раз в день")
at(3,23); m.daily_tasks(); ok(not any("До срока" in s for s in sent), "ночью предупреждений нет (A=7)")
at(4,10); n=len(sent); m.daily_tasks(); w=[s for s in sent[n:] if "До срока" in s]
ok(len(w)==1 and "REG-A" in w[0] and "6 дней" in w[0], "утром 04.12: одно предупреждение A (порог 7, осталось 6)")
at(5,10); n=len(sent); m.daily_tasks(); ok(not any("До срока" in s for s in sent[n:]), "05.12: A=5 — повтора порога 7 нет")
at(7,10); n=len(sent); m.daily_tasks(); ok(any("REG-A" in s and "3 дня" in s for s in sent[n:]), "07.12: порог 3")
at(9,10); n=len(sent); m.daily_tasks(); ok(any("REG-A" in s and "1 день" in s for s in sent[n:]) and any("REG-B" in s and "6 дней" in s for s in sent[n:]), "09.12: A порог 1, B порог 7")
at(10,10); n=len(sent); m.daily_tasks(); ok(any("Срок сегодня" in s and "REG-A" in s for s in sent[n:]), "10.12: в день срока")
at(11,10); n=len(sent); m.daily_tasks(); ok(any("Срок истёк" in s and "REG-A" in s and "1 день" in s for s in sent[n:]), "11.12: просрочка")
at(12,10); n=len(sent); m.daily_tasks(); ok(not any("Срок истёк" in s for s in sent[n:]), "просрочка — один раз (дальше в сводке)")
ok(any("⛔" in s and "просрочено" in s for s in sent[n:]), "в сводке просрочка ⛔")
# dead reminder
m.state.update(session_dead=True, last_dead_remind_date=None)
at(12,17); n=len(sent); m.daily_tasks(); ok(not any("всё ещё не у бота" in s for s in sent[n:]), "до 18:00 напоминания нет")
at(12,18); n=len(sent); m.daily_tasks(); ok(sum("всё ещё не у бота" in s for s in sent[n:])==1, "18:00 напоминание")
m.daily_tasks(); ok(sum("всё ещё не у бота" in s for s in sent)==1, "напоминание раз в день")
ok("сессия у бота сейчас не активна" in m.open_list_text(), "пометка о старых данных")
print("ALL OK")
