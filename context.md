# Antigravity IDE ↔ Telegram Bridge (`context.md`)

> Контекст проекта для продолжения разработки в новом окне / новом чате Antigravity IDE.
> Репозиторий: `https://github.com/harriedgemusic/antigravity-tg-bridge`
> Секреты (`TELEGRAM_BOT_TOKEN`, `ALLOWED_USER_IDS`, `FORUM_CHAT_ID`, `HOOK_SERVER_TOKEN`) хранятся в macOS Keychain через VS Code `SecretStorage` (в расширении) или в локальном `.env` (права `600`, в `.gitignore`, только для автономного CLI-режима).

## 1. Назначение

Telegram-бот для удалённого управления **Antigravity IDE** на macOS:

- Двустороннее зеркалирование чата:
  - Ответы Antigravity → Telegram (обычные сообщения, разбиение длинных текстов по 3900 символов).
  - Сообщения пользователя, отправленные **внутри IDE** → Telegram как цитата (`<blockquote>...</blockquote>`, с экранированием HTML и разбиением по 3400 символов). Сообщения, пришедшие из Telegram, помещаются в 90-секундный in-memory буфер (`recent_tg_inputs`), чтобы не возвращались дубликатом-цитатой.
  - Сообщения пользователя из Telegram → окно IDE через `pbcopy` + виртуальные macOS `key code` (`Cmd+L` → `Cmd+V` → `Ctrl+Enter`; работает на русской и английской раскладке).
- Вложения:
  - Из Antigravity → Telegram (`media` из `transcript.jsonl`, локальные ссылки в ответах и новые/обновлённые артефакты в `brain/<conv_id>/`).
  - Из Telegram → поле ввода IDE (скачиваются в `runtime/inbox/`, для картинок в `NSPasteboard` через JXA пишутся `NSImage` + `NSURL`, для файлов `NSURL`; fallback — вставка абсолютного пути).
- Интерактивные вопросы `ask_question` → Telegram inline-кнопки (одиночный/множественный выбор + «Отправить выбор» + «Свой ответ»). Поддержана парсинг-особенность реальных транскриптов: `args.questions` может быть JSON-строкой.
- Карточки изменений `N Files With Changes` → отдельное сообщение со списком изменённых файлов и `+added -removed` + кнопки `Reject all` / `✅ Accept all`. Нажатие вызывает клик реальной кнопки в Antigravity IDE через macOS Accessibility (`AXManualAccessibility=true`, глубина обхода до `80`, `AXPress` с fallback на родителя и `CGEvent` клик по центру).
- Окна и проекты:
  - Показ активного окна, заголовка и пути проекта (сопоставление по `storage.json` и `PROJECTS_ROOTS`).
  - Переключение между окнами (`AXRaise`): **очищает историю чата в Telegram** (`delete_messages` батчами по 100 с fallback на `delete_message`) и **отправляет последние 5 сообщений** из соответствующего диалога IDE (пользовательские — цитатой `<blockquote>`).
  - Новое окно (`antigravity-ide -n`), открытие папки/проекта (недавние проекты, интерактивный браузер папок, `/open /путь`).
- Информационные сообщения (`send_temp_info`):
  - Все служебные уведомления (`✅ отправлено...`, `📎 ... вставлено...`, `🎯 Активное окно...`, `⏹ ...`, `✅ Открываю...` и т.п.) автоматически удаляются через `INFO_DELETE_DELAY_SEC=1.0` секунды. Ошибки (`❌`), ответы, цитаты, вопросы, карточки изменений, вложения и меню не удаляются.
- Квоты моделей и размер контекста окна:
  - Кнопка `📈 Квоты` (`/quota`, `/context`): токенная статистика текущего окна из `transcript.jsonl` + живые лимиты аккаунта (5-часовой и недельный по группам моделей) через официальный CLI `agy usage --json`.
- Единый UX/UI пульта управления:
  - Компактная нижняя клавиатура 3×3:
    `[🎛 Пульт] [🪟 Окна] [✨ Новый чат]` / `[💬 Чаты] [🧠 Модель] [⚡ Режим]` / `[📈 Квоты] [📂 Папка] [⚙️ Ещё]`.
  - Живой дашборд `🎛 Пульт` читает состояние активного окна IDE **без перехвата фокуса** (название чата, текущая модель, режим разрешений, контекст/квота из `pulse AGY`, статус `Готов` / `Генерирует…` / `Есть правки`) и предоставляет кнопки: `Новый чат`, `Стоп / Esc`, `Reject all` / `Accept all` (при наличии правок), `Undo` (с подтверждением), `Fork`, `Review`, `Модель`, `Режим`, `Окна`, `Папка`, `Квоты`, `Ещё`, `Обновить пульт`.
  - Переключатели `🧠 Модель` и `⚡ Режим` открывают соответствующий `AXPopUpButton` в IDE, читают живые пункты меню и кликают выбранный вариант.
  - Зарегистрировано нативное меню команд Telegram (`set_my_commands`).

## 2. Структура проекта

| Файл | Назначение |
| --- | --- |
| `bot.py` | Точка входа: запускает `aiogram` polling, `TranscriptWatcher`, `HookServer`, регистрирует меню команд и рассылает события (`user_message`, `assistant_message`, `question`, `file_changes`, `attachment`). |
| `config.py` | Загрузка `.env`, dataclass `Config`, валидация токена. |
| `state.py` | Персистентное состояние `runtime/state.json`: оффсеты транскриптов, отправленные шаги/артефакты, целевое окно, выбранный чат, `chat_message_ids` (для очистки чата), `pending_questions`, `pending_changes`, настройки (`auto_submit`, `mirror_enabled`, `send_temp_media`, `focus_shortcut`, `submit_key`), in-memory буферы токенов меню и `recent_tg_inputs`. |
| `ide_controller.py` | Управление Antigravity IDE через `osascript` (AppleScript + JXA/ObjC `ApplicationServices`, `AppKit`) и CLI `antigravity-ide`. Работает без зависимости от раскладки клавиатуры (виртуальные key codes: `9`=V, `37`=L, `36`=Return, `53`=Escape). |
| `watcher.py` | Опрос `~/.gemini/antigravity/brain/*/.system_generated/logs/transcript.jsonl` (с догрузкой `transcript_full.jsonl` при `truncated_fields`), сбор правок файлов `edit_file`/`write_file`, парсинг `ask_question`, `media`, артефактов, сопоставление проектов с top-level чатами (`find_conversation_for_project`), `get_last_messages(conv_id, 5)`, `get_conversation_context_stats(conv_id)`. |
| `handlers.py` | Все команды Telegram, reply-клавиатура 3×3, inline-пульт, меню окон/папок/чатов/моделей/режимов/настроек, `send_temp_info` (1 сек), `clear_chat_history`, пересылка текста и вложений, обработчики `Accept all`/`Reject all` и `ask_question`. |
| `formatting.py` | Безопасное HTML-экранирование, `split_text`, `extract_user_request_text`, `extract_user_request_title`, санитизация имён файлов. |
| `hook_server.py` | Лёгкий локальный HTTP-сервер `aiohttp` на `127.0.0.1:8765/hook` для опциональных Antigravity lifecycle hooks. |
| `hooks/hook_forwarder.py` | Скрипт-форвардер hook-событий (stdin JSON → POST `/hook`, всегда отвечает `{}` и fail-open). |
| `hooks/install_hooks.py` | Безопасная установка/удаление хука в `~/.gemini/config/hooks.json` (`--remove`). **По умолчанию не установлен.** |
| `.env` / `.env.example` | Конфигурация (токен бота, `ALLOWED_USER_IDS`, `IDE_FOCUS_CHAT_SHORTCUT=cmd+l`, `IDE_SUBMIT_KEY=ctrl+enter`, `INFO_DELETE_DELAY_SEC=1.0`, пути CLI и проектов). |

## 3. Важные технические нюансы

1. **Раскладка клавиатуры macOS:** на машине используется русская локаль, поэтому `keystroke` не используется — только `key code` (`Cmd+V` = `key code 9 using command down`, `Cmd+L` = `key code 37 using command down`, `Ctrl+Enter` = `key code 36 using control down`, `Esc` = `key code 53`).
2. **Electron Accessibility:** перед обходом AX-дерева ставится `AXManualAccessibility = true` на процесс `Antigravity IDE`. Кнопки чата находятся на глубине 40–45+, поэтому лимит обхода установлен в `depth > 80`, `visited > 25000`.
3. **Разрешения macOS:** приложению терминала / IDE, из которого запущен `bot.py`, требуется **Универсальный доступ (Accessibility)** (`AXIsProcessTrusted() == true`).
4. **Ограничение Telegram Bot API:** бот может удалять сообщения (в том числе при очистке истории при переключении окон) только если они отслежены в `chat_message_ids` и младше 48 часов.
5. **Токен и секреты:** реальный токен и `ALLOWED_USER_IDS` находятся только в `.env` (исключён из git через `.gitignore`). Никогда не дублировать токен в `context.md`, `README.md` или логах.
6. **Зависимости:** Python 3.11, `aiogram==3.4.1`, `aiohttp`, `python-dotenv` (установлены глобально в `/Library/Frameworks/Python.framework/Versions/3.11/bin/python3`).

## 4. Запуск и проверка

```bash
python3 -u bot.py
```

Опционально подключить мгновенные Antigravity lifecycle hooks:
```bash
python3 hooks/install_hooks.py
```

Проверка синтаксиса:
```bash
python3 -m py_compile config.py state.py formatting.py ide_controller.py watcher.py hook_server.py handlers.py bot.py hooks/hook_forwarder.py hooks/install_hooks.py
```

## 5. Текущий статус (2026-12-26)

- Бот упакован в расширение Antigravity IDE с автозапуском, страницей настроек и хранением секретов в Keychain.
- Проверены: `getMe`, `py_compile`, живая отправка из Telegram в IDE через `Ctrl+Enter`, дублирование ответов в бот, парсер `ask_question` и `file_changes`, сопоставление проектов, вывод `agy usage --json`, рендер `🎛 Пульт` и `📈 Квоты`.
- После перезапуска с новой клавиатурой 3×3 пользователю достаточно один раз отправить `/start` в боте.
