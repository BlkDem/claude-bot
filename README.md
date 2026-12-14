# claude-bot: мост Claude Code ↔ Telegram

Без зависимостей, нужен только Python 3.10+.

```
Telegram  ⇄  relay.py (127.0.0.1:8787, REST + Bearer-токен, SQLite)  ⇄  hook.py / mcp_server.py  ⇄  Claude Code
```

## Установка

```powershell
python cli.py init <токен от @BotFather>   # проверит бота и сгенерирует relay_token
python cli.py pair                        # пришлёт код, отправь его боту: так привязывается твой chat_id
python cli.py install                     # хуки в ~/.claude/settings.json + MCP-сервер (user scope)
```

Отдельно запускать relay не нужно: его поднимает хук SessionStart или первый вызов MCP-инструмента.
Остановить его можно командой `python cli.py stop`, проверить — `python cli.py status`.

## Как пользоваться

| Где | Что делать |
|---|---|
| Telegram `/away` | Ты ушёл. Когда Claude заканчивает, итог приходит в Telegram. Твой ответ продолжает работу, кнопка «✋ Завершить» её останавливает. Запросы разрешений приходят с кнопками «Разрешить» и «Запретить». |
| Telegram `/back` или любой ввод в терминале | Режим away выключается. |
| Сообщение боту во время работы | Claude увидит его после ближайшего вызова инструмента (хук PostToolUse), бот поставит 👀. |
| `/status`, `/use <сессия>` | Показать список сессий или выбрать, куда идут сообщения без reply. |
| Инструменты Claude | `tg_notify` (сообщить), `tg_ask` (спросить и дождаться ответа), `tg_inbox` (проверить входящие). |

Куда попадает твоё сообщение: в сессию, на чьё сообщение ты ответил reply'ем; иначе в сессию из префикса `@имя текст`;
иначе в последнюю активную сессию. Имя сессии — это имя папки проекта.

## REST API (localhost, заголовок `Authorization: Bearer <relay_token>`)

- `GET /health` → `{ok, away, sessions}`
- `POST /send {session, text, buttons?}`
- `POST /ask {session, text, buttons?, timeout, include_pending?, cancel_on_back?}` → `{answer|null}`
- `POST /inbox {session, wait?}` → `{messages}`
- `POST /away {away}`

## Настройки (`config.json`)

- `stop_wait_minutes` (60): сколько Stop-хук ждёт твоего ответа.
- `permission_wait_minutes` (30): сколько ждёт решения по разрешению. Если ответа нет, появится обычный диалог в терминале.
  После изменения этих значений нужно заново выполнить `python cli.py install`.
- `proxy`: прокси для запросов к api.telegram.org, если он нужен.

## Ограничения

- Сессия должна быть запущена, а ноутбук не должен уходить в сон.
- Пока Stop-хук ждёт ответа, терминал занят. Вернувшись к ноутбуку, нажми Esc или отправь `/back`.
- Один токен бота может опрашивать только один процесс. Не используй этот же бот в официальном плагине Telegram.
