# eOtinish → Telegram: мониторинг обращений и сроков

Telegram-бот для [eOtinish](https://eotinish.gov.kz):

- присылает **новые обращения** из реестра «Мои задачи организации» (`MY_ORG_TASK`);
- следит за **сроками незакрытых** обращений: присылает утреннюю сводку и предупреждения за 7, 3 и 1 день, в день срока и при просрочке;
- сам **продлевает сессию** через `/api/public/v1/refresh` (access-токен живёт 30 минут, refresh — 4 часа и обновляется при каждом продлении);
- управляется командами прямо из Telegram.

Используется только стандартная библиотека Python. Портов сервис не открывает, нужен только исходящий HTTPS.

## Важно про сессию

У eOtinish **одна сессия на пользователя**. Если войти на сайт с ПК, сессия бота аннулируется. Поэтому работаем «сменами»:

1. Работаете на сайте как обычно. Бот сообщит «🔌 Сессия перехвачена» и будет ждать.
2. Закончив, **не нажимаете «Выйти»**, а кликаете закладку **«Передать боту»** и вставляете скопированное в чат бота.
   Закладка сама закрывает сессию в браузере, чтобы сайт не выкинул бота автовыходом через 30 минут бездействия.
3. Если сессию так и не вернули, бот напомнит об этом один раз в 18:00.

Пока сессии у бота нет, утренняя сводка и предупреждения о сроках работают по последним известным данным, с пометкой, на какое время эти данные.

## Команды бота

| Команда | Что делает |
|---|---|
| `/check` | проверить прямо сейчас |
| `/open` | незакрытые обращения со сроками: 🟢 > 7 дн., 🟡 3–7, 🔴 < 3, ⛔ просрочено |
| `/status` | сессия, интервал, время проверок, ближайший срок, ошибки |
| `/interval N` | проверять каждые N минут (1–180) |
| `/remind 7 3 1` | за сколько дней предупреждать (`/remind off` — только день срока и просрочка) |
| `/token …` | передать сессию (обычно через закладку) |
| `/howto` | как создать закладку «Передать боту» |
| `/states` | какие статусы есть в реестре и какие из них считаются закрытыми |
| `/closed A B` | явно задать закрытые статусы (`/closed auto` — автоопределение) |
| `/help` | список команд |

Бот отвечает только на ваш `TG_CHAT_ID`.

### Первая настройка статусов
Какие статусы означают «закрыто», определяется автоматически (`EXECUTED`, `CLOSED`, `FINISHED` и т. п.).
После первой проверки отправьте `/states` и убедитесь, что всё отнесено верно. Если нет, задайте список вручную:
`/closed EXECUTED CLOSED`.

## Установка (Debian 12, rootless Podman)

### 1. Бот
[@BotFather](https://t.me/BotFather) → `/newbot` → сохраните токен вида `123456789:AA...`.

### 2. Файлы и образ
```bash
git clone git@github.com:mascot-kz/eotinish-monitor.git ~/eotinish-monitor
cd ~/eotinish-monitor
cp eotinish.env.example eotinish.env
chmod 600 eotinish.env      # владелец — ваш пользователь, не root
nano eotinish.env           # TG_BOT_TOKEN; TG_CHAT_ID пока пустой
podman build -t eotinish-monitor -f Containerfile .
```

### 3. chat_id
```bash
podman run --rm --env-file eotinish.env -v eotinish-data:/data eotinish-monitor
```
Напишите боту что угодно, он пришлёт `Ваш chat_id`. Остановите контейнер (Ctrl+C) и впишите это число в `TG_CHAT_ID`.

### 4. Автозапуск

**Podman 4.3 (стандартный в Debian 12):** обычный юнит systemd.
```bash
mkdir -p ~/.config/systemd/user
cp systemd/eotinish-monitor.service ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now eotinish-monitor
sudo loginctl enable-linger $USER     # работать без входа в систему и после перезагрузки
```

**Podman 4.4 и новее:** можно quadlet.
```bash
mkdir -p ~/.config/containers/systemd
cp systemd/eotinish-monitor.container ~/.config/containers/systemd/
systemctl --user daemon-reload
systemctl --user start eotinish-monitor
```

Логи: `journalctl --user -u eotinish-monitor -f`

### 5. Передать сессию
Отправьте боту `/howto`: там код закладки и инструкция. После передачи бот ответит
«✅ Мониторинг запущен…» и пришлёт список незакрытых обращений.

## Обновление
```bash
cd ~/eotinish-monitor
git pull
podman build -t eotinish-monitor -f Containerfile .
systemctl --user restart eotinish-monitor
```
Состояние (токены, просмотренные обращения, настройки, сроки) хранится в томе `eotinish-data` и при обновлении сохраняется.

## Настройки (`eotinish.env`)

| Переменная | По умолчанию | Что это |
|---|---|---|
| `TG_BOT_TOKEN` | — | токен бота |
| `TG_CHAT_ID` | — | ваш chat_id |
| `CHECK_INTERVAL_MIN` | 15 | интервал при первом запуске (потом `/interval`) |
| `REGISTRY_MODE` | `MY_ORG_TASK` | какой реестр смотреть |
| `SHOW_APPLICANT` | 1 | показывать заявителя в уведомлении |
| `SHOW_TEXT_CHARS` | 300 | сколько символов текста обращения показывать (0 — не показывать) |
| `DIGEST_HOUR` | 9 | час утренней сводки |
| `WARN_FROM_HOUR` / `WARN_TO_HOUR` | 9 / 22 | в какие часы присылать предупреждения о сроках |
| `DEAD_REMIND_HOUR` | 18 | час напоминания вернуть сессию |
| `TZ_OFFSET_HOURS` | 5 | часовой пояс (Казахстан: +5) |

## Безопасность
- `eotinish.env` содержит токен бота: держите его с правами `600`, владелец — пользователь, от которого работает сервис.
- Токены eOtinish хранятся в томе (`/data/state.json`, права 600). Через них есть доступ к вашей учётной записи.
- В уведомлениях есть ФИО заявителя и начало текста обращения, а они проходят через серверы Telegram. Чтобы их не было, задайте `SHOW_APPLICANT=0` и `SHOW_TEXT_CHARS=0`.

## Тесты
```bash
python3 tests/mock_test.py monitor.py    # имитация eOtinish и Telegram, все команды
python3 tests/unit_time.py monitor.py    # сводка, пороги сроков, вечернее напоминание
```
