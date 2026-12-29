# Antigravity Telegram Bridge

**Language:** [English](#english) · [Русский](#русский)

---

<a id="english"></a>

## English

An **Antigravity IDE extension** (macOS) that turns your Telegram bot into an always-ready remote control and live mirror for Antigravity IDE — with automatic startup, a built-in Settings page, multi-window leader election, and Keychain-secured credentials.

### Highlights

- **Auto-starts with Antigravity IDE** — no need to launch `bot.py` manually. A built-in leader election mechanism ensures only **one** bot process runs even when multiple IDE windows are open.
- **Built-in Settings page** — configure your Telegram Bot Token, Allowed User IDs, Forum Supergroup Chat ID, IDE shortcuts, realtime sync, lifecycle hooks, and diagnostics directly inside the IDE (EN/RU interface).
- **Keychain-secured credentials** — authorization secrets are stored in **macOS Keychain** via `VS Code SecretStorage`, never in `settings.json`, command-line arguments, logs, or git.
- **Two-way mirroring** — Antigravity replies stream to Telegram (`MarkdownV2` with expandable blockquotes and plain-text fallback); prompts sent inside the IDE mirror as quotes. Messages from Telegram are injected into the IDE via `pbcopy` and macOS virtual key codes (layout-independent: works on English and Russian keyboards).
- **Forum topic sync** — optional Telegram forum supergroup mode assigns a persistent color/icon style to each IDE window and automatically manages topics for projects, user chats, and subagents (closing topics on archive, deleting on chat deletion).
- **Interactive controls** — inline buttons for `ask_question`, `Accept all` / `Reject all` file change cards, live `🎛 Panel` dashboard, window/project switching, model & permission mode switching, model quota stats (`agy usage --json`), and pinned live `update_steps` checklists.
- **Attachments in both directions** — forward generated images/artifacts to Telegram and paste photos, documents, audio, video, or voice notes from Telegram into the IDE prompt.
- **Realtime sync + optional hooks** — FSEvents (`watchfiles`) + native macOS `AXObserver` plus optional Antigravity lifecycle hooks (`SessionStart`, `PreInvocation`, `PostInvocation`, `PreToolUse`, `PostToolUse`, `Stop`).

### Requirements

- **macOS** with **Antigravity IDE**
- **Python 3.10+** (dependencies can be installed into an isolated extension venv with one click from the Settings page: `aiogram`, `aiohttp`, `python-dotenv`, `watchfiles`)
- **macOS Accessibility permission** for Antigravity IDE (or the terminal if running standalone):
  `System Settings → Privacy & Security → Accessibility`
- A Telegram bot token from [@BotFather](https://t.me/BotFather)

### Quick Start (Extension — Recommended)

1. **Install the extension** from a `.vsix` release (or build from source — see below):
   ```bash
   "/Applications/Antigravity IDE.app/Contents/Resources/app/bin/antigravity-ide" \
     --install-extension antigravity-tg-bridge-0.1.4.vsix
   ```
2. Reload Antigravity IDE. Click the **Telegram Bridge** icon in the Activity Bar (or click **TG: Setup** in the status bar) to open the **Settings** page.
3. Enter your **Telegram Bot Token** from `@BotFather`.
4. (Optional) Leave **Allowed User IDs** empty on first run, click **Save & Restart Bot**, and send `/start` to your bot in Telegram — it will display your numeric Telegram User ID. Paste that ID into **Allowed User IDs** and click **Save & Restart Bot** again to lock down access.
5. (Optional) If you previously used a standalone `.env`, click **Import .env…** on the Settings page to migrate your credentials into macOS Keychain.
6. (Optional) Click **Install / Repair Python Deps** if the diagnostics card reports missing packages, and grant **Accessibility** access via the **Open Accessibility Settings** button.

### Security Model

See [SECURITY.md](SECURITY.md) for full details. In summary:

- `TELEGRAM_BOT_TOKEN`, `ALLOWED_USER_IDS`, `FORUM_CHAT_ID`, and `HOOK_SERVER_TOKEN` are stored exclusively in `VS Code SecretStorage` (**macOS Keychain**).
- Secrets are injected into the child `bot.py` process via environment variables only (never `argv`), with `AG_TG_SKIP_DOTENV=1` so stale `.env` files cannot override them.
- All extension logs, Python logs, and error messages pass through secret redaction filters matching known values as well as Telegram and GitHub token patterns.
- Multi-window IPC uses a Unix domain socket inside a `0o700` per-user directory (`0o600` socket + random token in a `0o600` lock file).
- The webview uses a strict nonce-based CSP, safe DOM rendering (no `innerHTML`), and never returns saved tokens in plain text.
- `.env`, `runtime/`, `venv/`, `hook_target.json`, `*.token`, and `*.vsix` are strictly excluded by `.gitignore` and `.vscodeignore`.

### Telegram Commands

| Command | Description |
| --- | --- |
| *(any text)* | Paste and submit prompt into the targeted Antigravity IDE window/chat |
| *(photo / file / audio / video / voice)* | Paste attachment (or file path fallback) into the IDE prompt |
| `/panel` (alias `/status`) | Live IDE control dashboard |
| `/windows` | List open IDE windows, forum topic links, and default window selection |
| `/chats` | Browse chats for the current project / create or open chat topics |
| `/sync_topics` | Synchronize window and chat topics in forum mode |
| `/new_chat` | Start a new chat in the targeted window |
| `/stop` (aliases `/stopgen`, `/esc`) | Stop generation / send Escape |
| `/model` | Switch the active IDE model |
| `/mode` | Switch the permission mode (Turbo/Auto/Ask) |
| `/quota` (alias `/context`) | Model group quotas and active conversation context stats |
| `/open [path]` | Quick-open a project or browse folders (scoped to `PROJECTS_ROOTS`) |
| `/new_window` | Open a new Antigravity IDE window |
| `/files` | Re-send recent attachments |
| `/draft <text>` | Paste text into the IDE prompt without submitting |
| `/clear` | Clear tracked bot messages in the private chat |
| `/settings` | Runtime preferences |
| `/help` | Help summary |

### Development & Packaging from Source

```bash
git clone https://github.com/harriedgemusic/antigravity-tg-bridge.git
cd antigravity-tg-bridge
npm install
npm run typecheck
npm run build
npm run test:ts
npm run test:py
npm run package   # builds antigravity-tg-bridge-<version>.vsix
```

### Standalone CLI Mode (Optional)

The Python bridge still works standalone without the extension:

```bash
cp .env.example .env
# Fill in TELEGRAM_BOT_TOKEN (and ALLOWED_USER_IDS after sending /start)
python3 -m pip install -r requirements.txt
python3 bot.py
```

Optional lifecycle hooks:

```bash
python3 hooks/install_hooks.py
python3 hooks/install_hooks.py --remove
```

### License

MIT — see [LICENSE](LICENSE).

---

<a id="русский"></a>

## Русский

**Расширение для Antigravity IDE** (macOS), которое превращает вашего Telegram-бота в постоянно готовый пульт управления и зеркало Antigravity IDE — с автозапуском, встроенной страницей настроек, координацией между несколькими окнами и хранением секретов в macOS Keychain.

### Возможности

- **Автозапуск вместе с Antigravity IDE** — больше не нужно запускать `bot.py` вручную. Механизм выбора лидера (leader election) гарантирует, что работает ровно **один** процесс бота даже при нескольких открытых окнах IDE.
- **Встроенная страница настроек** — ввод токена Telegram-бота, `Allowed User IDs`, `Forum Supergroup Chat ID`, шорткатов IDE, параметров realtime-синхронизации, lifecycle-хуков и диагностика прямо внутри IDE (интерфейс EN/RU).
- **Безопасное хранение учётных данных** — секреты авторизации хранятся в **macOS Keychain** через `VS Code SecretStorage`, а не в `settings.json`, аргументах запуска, логах или git.
- **Двустороннее зеркалирование** — ответы Antigravity отправляются в Telegram (`MarkdownV2` со сворачиваемыми цитатами и fallback на plain text); промпты из IDE дублируются цитатой. Сообщения из Telegram вставляются в IDE через `pbcopy` и виртуальные key codes macOS (не зависит от русской/английской раскладки).
- **Синхронизация топиков форума** — опциональный режим супергруппы с темами назначает каждому окну постоянный цвет и иконку, ведёт отдельные топики для проектов, пользовательских чатов и субагентов (закрытие при архивации, удаление при удалении чата).
- **Интерактивное управление** — inline-кнопки для `ask_question`, карточки изменений `Accept all` / `Reject all`, живой `🎛 Пульт`, переключение окон/проектов, выбор модели и режима разрешений, квоты (`agy usage --json`) и закреплённые живые чеклисты `update_steps`.
- **Вложения в обе стороны** — отправка изображений и артефактов в Telegram и вставка фото, документов, аудио, видео и голосовых сообщений из Telegram в поле ввода IDE.
- **Realtime-синхронизация + опциональные хуки** — FSEvents (`watchfiles`) + нативный macOS `AXObserver` и опциональные Antigravity lifecycle hooks (`SessionStart`, `PreInvocation`, `PostInvocation`, `PreToolUse`, `PostToolUse`, `Stop`).

### Требования

- **macOS** и **Antigravity IDE**
- **Python 3.10+** (зависимости `aiogram`, `aiohttp`, `python-dotenv`, `watchfiles` можно установить в изолированный venv расширения одной кнопкой со страницы настроек)
- **Разрешение «Универсальный доступ» (Accessibility)** для Antigravity IDE:
  `Системные настройки → Конфиденциальность и безопасность → Универсальный доступ`
- Токен Telegram-бота от [@BotFather](https://t.me/BotFather)

### Быстрый старт (расширение — рекомендуется)

1. **Установите расширение** из `.vsix`-релиза (или соберите из исходников — см. ниже):
   ```bash
   "/Applications/Antigravity IDE.app/Contents/Resources/app/bin/antigravity-ide" \
     --install-extension antigravity-tg-bridge-0.1.4.vsix
   ```
2. Перезагрузите Antigravity IDE. Нажмите на иконку **Telegram Bridge** на боковой панели (или **TG: Setup** в строке состояния), чтобы открыть страницу **Settings**.
3. Введите **токен Telegram-бота** от `@BotFather`.
4. (Опционально) При первом запуске оставьте **Allowed User IDs** пустым, нажмите **Save & Restart Bot** и отправьте `/start` вашему боту в Telegram — он покажет ваш числовой User ID. Вставьте его в **Allowed User IDs** и снова нажмите **Save & Restart Bot**, чтобы закрыть доступ для посторонних.
5. (Опционально) Если раньше вы пользовались локальным `.env`, нажмите **Import .env…**, чтобы безопасно перенести данные в macOS Keychain.
6. (Опционально) Нажмите **Install / Repair Python Deps**, если диагностика сообщает об отсутствующих пакетах, и выдайте доступ через **Open Accessibility Settings**.

### Безопасность

Подробности приведены в [SECURITY.md](SECURITY.md). Кратко:

- `TELEGRAM_BOT_TOKEN`, `ALLOWED_USER_IDS`, `FORUM_CHAT_ID` и `HOOK_SERVER_TOKEN` хранятся исключительно в `VS Code SecretStorage` (**macOS Keychain**).
- Секреты передаются процессу `bot.py` только через переменные окружения (никогда через `argv`), с флагом `AG_TG_SKIP_DOTENV=1`, чтобы старый `.env` не мог их переопределить.
- Все логи расширения, Python-логи и тексты ошибок проходят фильтрацию с маскированием известных секретов и шаблонов токенов Telegram/GitHub.
- Межоконный IPC работает через Unix-сокет в пользовательском каталоге `0o700` (права сокета `0o600` + случайный токен в lock-файле `0o600`).
- Webview использует строгую nonce-политику CSP, безопасный DOM (без `innerHTML`) и никогда не возвращает сохранённые токены в открытом виде.
- Файлы `.env`, `runtime/`, `venv/`, `hook_target.json`, `*.token` и `*.vsix` исключены в `.gitignore` и `.vscodeignore`.

### Команды бота

| Команда | Описание |
| --- | --- |
| *(любой текст)* | Вставить и отправить промпт в целевое окно/чат Antigravity IDE |
| *(фото / файл / аудио / видео / голосовое)* | Вставить вложение (или абсолютный путь как fallback) в поле ввода IDE |
| `/panel` (алиас `/status`) | Живой пульт управления IDE |
| `/windows` | Список открытых окон IDE, ссылки на топики и окно по умолчанию |
| `/chats` | Чаты текущего проекта / создание и открытие топиков |
| `/sync_topics` | Синхронизировать топики окон и чатов в форум-режиме |
| `/new_chat` | Создать новый чат в целевом окне |
| `/stop` (алиасы `/stopgen`, `/esc`) | Остановить генерацию / отправить Escape |
| `/model` | Сменить активную модель в IDE |
| `/mode` | Сменить режим разрешений (Turbo/Auto/Ask) |
| `/quota` (алиас `/context`) | Квоты моделей и статистика контекста текущего чата |
| `/open [путь]` | Открыть проект / интерактивный браузер папок (ограничен `PROJECTS_ROOTS`) |
| `/new_window` | Открыть новое окно Antigravity IDE |
| `/files` | Повторно отправить последние вложения |
| `/draft <текст>` | Вставить текст без отправки |
| `/clear` | Очистить сообщения бота в личном чате |
| `/settings` | Настройки поведения |
| `/help` | Справка |

### Сборка и тестирование из исходников

```bash
git clone https://github.com/harriedgemusic/antigravity-tg-bridge.git
cd antigravity-tg-bridge
npm install
npm run typecheck
npm run build
npm run test:ts
npm run test:py
npm run package   # создаёт antigravity-tg-bridge-<version>.vsix
```

### Автономный CLI-режим (опционально)

Python-мост продолжает работать и без расширения:

```bash
cp .env.example .env
# Укажите TELEGRAM_BOT_TOKEN (и ALLOWED_USER_IDS после /start)
python3 -m pip install -r requirements.txt
python3 bot.py
```

Опциональные lifecycle hooks:

```bash
python3 hooks/install_hooks.py
python3 hooks/install_hooks.py --remove
```

### Лицензия

MIT — см. [LICENSE](LICENSE).
