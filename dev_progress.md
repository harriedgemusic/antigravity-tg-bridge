# Журнал разработки: Antigravity IDE ↔ Telegram Bridge (`dev_progress.md`)

> Дата обновления: **2026-12-28**
> Репозиторий: `https://github.com/harriedgemusic/antigravity-tg-bridge`
> Секреты и `ALLOWED_USER_IDS` хранятся только в macOS Keychain (`SecretStorage`) или локальном `.env` (никогда не дублируются в документации).

---

## 1. Обзор выполненных этапов

В рамках текущей сессии разработки реализованы 6 этапов:

1. **Единое цветовое и иконочное оформление чатов по окнам IDE** (`styles.py` + интеграция в `state.py`, `bot.py`, `handlers.py`).
2. **Отдельный топик форума на каждый новый пользовательский чат и чат субагента** с раздельным жизненным циклом: **удаление** для субагентов и **закрытие / повторное открытие** для пользовательских чатов.
3. **Мгновенная синхронизация** (`realtime_sync.py` / FSEvents + `MacWindowMonitor` + Antigravity Lifecycle Hooks).
4. **Перевод всех сообщений на `MarkdownV2`** с безопасным экранированием, сворачиваемыми блоками и fallback на plain text.
5. **Закрепляемые живые чеклисты `update_steps`** с обновлением на месте и сохранением в `runtime/state.json`.
6. **Команда `/new_chat` (и кнопка `✨ Новый чат`)** с немедленным созданием pending-топика в стиле окна, отправкой постоянной ссылки для перехода и последующим «усыновлением» реальным `conversation_id`.

---

## 2. Этап 1: Цвета и иконки по окнам IDE

### Причина и ограничения Telegram Bot API
- `createForumTopic` поддерживает установку одного из 6 официальных RGB-цветов `icon_color` (`0x6FB9F0`, `0x8EEE98`, `0xCB86DB`, `0xFFD67E`, `0xFB6F5F`, `0xFF93B2`) и `icon_custom_emoji_id` из официального набора `getForumTopicIconStickers()` (доступен ботам без Premium, 112 стикеров).
- `editForumTopic` **не позволяет** менять `icon_color` у уже созданного топика (только при создании), но позволяет менять `name` и `icon_custom_emoji_id`.
- Решение: каждому окну назначается постоянная пара **цвет + кастомная иконка** из `getForumTopicIconStickers()`. Для новых топиков выставляются и `icon_color`, и `icon_custom_emoji_id`, и цветовой маркер в названии; существующие топики обновляются на месте без потери истории через `edit_forum_topic` (общая иконка + цветовой маркер).

### Новый модуль [styles.py](styles.py)
- `WindowStyle` (`style_id`, `name`, `color_emoji`, `icon_emoji`, `icon_color`, `default_custom_emoji_id`).
- Палитра `WINDOW_STYLES` из 12 стилей, все 12 `custom_emoji_id` сверены с живым ответом Telegram `get_forum_topic_icon_stickers()`:
  - Основные 6 (по 1 на каждый официальный цвет Telegram): `blue_gem` (`🔵 💎`), `green_lab` (`🟢 🧪`), `violet_crystal` (`🟣 🔮`), `yellow_bolt` (`🟡 ⚡`), `red_fire` (`🔴 🔥`), `rose_palette` (`🩷 🎨`).
  - Дополнительные 6 (для 7–12+ окон): `blue_laptop` (`🔵 💻`), `green_books` (`🟢 📚`), `violet_game` (`🟣 🎮`), `yellow_bulb` (`🟡 💡`), `red_flag` (`🔴 🏁`), `rose_music` (`🩷 🎵`).
- `pick_style_for_window()` — сохраняет существующую привязку; для новых окон выбирает наименее используемый цвет и стиль (с приоритетом первых 6 основных иконок) и детерминированным tie-breaker через `zlib.crc32`.
- Форматтеры:
  - `window_key_for(window)` (`project_path` или `title:<title>`)
  - `normalize_emoji()` / `resolve_custom_emoji_ids()`
  - `format_window_badge()` (для меню/заголовков/DM)
  - `format_window_topic_name()` → `<цвет> <project_name>` (или `<цвет> 🪟 <title>`)
  - `format_chat_topic_name()` → `<цвет> 💬 <chat_title>`
  - `format_subagent_topic_name()` → `<цвет> 🤖 <role> · <window_label>`

### Изменения в модулях
- **[state.py](state.py)**:
  - Персистентное поле `window_styles: dict[str, str]` (`window_key -> style_id`).
  - Методы `get_window_style`, `ensure_window_style`, `resolve_window_key_for_conv` (учитывает `chat_topics`, `conv_window_map` и подъём по цепочке `parent_conv_id` для вложенных субагентов с защитой от циклов).
- **[bot.py](bot.py)**:
  - Загрузка живой карты стикеров `get_forum_topic_icon_stickers()` при старте (`_ensure_topic_icons_loaded`).
  - `_create_forum_topic_styled()` — retry при `TelegramRetryAfter` и fallback без `icon_custom_emoji_id`, если Telegram отклоняет эмодзи.
  - `_sync_topic_style()` — обновляет метаданные и вызывает `edit_forum_topic` только при реальном расхождении имени/иконки; кэш `_topic_style_edit_skip` предотвращает спам при ошибках API и сбрасывается при повторном открытии топика.
  - При удалении окна без открытой папки стиль удаляется из `window_styles`; для окон с папкой стиль сохраняется навсегда.
  - Применено к живым существующим топикам (проверено в форум-супергруппе):
    - основной проект с уникальным цветом/иконкой (`rose_palette`, иконка `🎨`, `0xFF93B2`)
    - второе окно с отдельным стилем (`blue_gem`, иконка `💎`, `0x6FB9F0`, успешно обновлено даже в закрытом состоянии)
- **[handlers.py](handlers.py)**:
  - Оформление окон цветом и иконкой добавлено в `_panel_text_and_kb`, `_windows_text_and_kb`, `_quota_and_context_text_and_kb`, `send_last_ide_messages`, `cb_switch_win` и `_current_window_badge` (DM).
  - В `/chats` диалоги помечаются цветным кружком окна (и `💬` для чатов со своим топиком).

---

## 3. Этап 2: Отдельные топики для новых чатов и раздельный lifecycle

### Принятые решения (подтверждено пользователем)
1. **Что считать закрытием пользовательского чата в IDE** (в Antigravity IDE нет вкладок с крестиком — в окне активен один чат, в сайдбаре есть `Archive conversation`):
   - переключение на другой чат или нажатие «Новый чат» (только если чат **не генерирует**);
   - архивация/удаление чата;
   - закрытие окна IDE.
   - При возврате пользователя к чату (или новом событии/генерации) закрытый топик **автоматически открывается снова**.
2. **Существующие чаты**, уже привязанные к топику окна (`conv_window_map`), остаются в топике окна. Отдельные топики создаются для всех **новых** чатов (пользовательских и субагентов).

### Реализация
- **[watcher.py](watcher.py)**:
  - Добавлен dataclass `ConversationMeta` и read-only чтение `~/.gemini/antigravity/conversation_summaries.db` (`get_conversation_meta`, `get_conversations_meta_map`).
  - Доступны точные `title`, `workspace_path` (из `workspace_uris`), `status` / `not_fully_idle` (`is_running`), `non_top_level`, `parent_conversation_id`, `spawner_conversation_id`, `agent_name`, `killed`, `step_count`.
- **[ide_controller.py](ide_controller.py)**:
  - `read_workspace_last_conversations_sync()` / `read_workspace_last_conversations()` — read-only сканирование `workspaceStorage/*/workspace.json` + `state.vscdb` (`google.google-antigravity.lastConversationId`, выбор самого свежего `mtime` на путь папки). Работает даже для свёрнутых окон и других Spaces.
  - `switch_to_conversation()` — переключение активного чата в окне IDE по клику на `AXLink` в сайдбаре (с восстановлением предыдущего приложения при работе в фоне).
- **[state.py](state.py)**:
  - Добавлено персистентное поле `chat_topics: dict[str, dict[str, Any]]` (`thread_id`, `window_key`, `title`, `topic_name`, `closed`, `seen_in_db`, `created_at`, `style_id`, `icon_color`, `color_emoji`, `icon_emoji`, `icon_custom_emoji_id`).
  - Добавлен `find_chat_topic_by_thread()`.
  - `recent_tg_inputs`, `record_tg_forwarded()`, `consume_if_tg_forwarded()` теперь учитывают `thread_id`: промпт, отправленный из топика окна (например, после `/new_chat`) и создавший новый топик чата, не подавляется в новом топике; сообщения, отправленные прямо в топик чата, не эхо-дублируются.
- **[bot.py](bot.py)**:
  - `_create_chat_topic_locked()` — создаёт новый топик чата с тем же `icon_color`, `icon_custom_emoji_id` и `color_emoji`, что и окно (`<цвет> 💬 <название>`), и отправляет ссылку в родительский топик окна.
  - `_create_subagent_topic_locked()` — единый helper для создания топиков субагентов (вызывается и из `_handle_subagent_started`, и из DB-guard в `_resolve_forum_dest`, если `meta.non_top_level == True`).
  - `_resolve_forum_dest()` — порядок: `subagent_topics` → `chat_topics` (с авто-переоткрытием закрытого топика) → `conv_window_map` (legacy) → проверка `meta.non_top_level` (субагент) → создание нового `chat_topics`.
  - `_sync_chat_topics_locked()` — вызывается в `sync_window_topics()` (1 вызов `list_windows()` на тик):
    - обновляет название топика по авто-заголовку из `conversation_summaries.db` (включая `style=None`);
    - закрывает пользовательские топики (`close_forum_topic`) с 2-тиковым debounce при «Новый чат», переключении (только когда `not is_running`), архивации/удалении (`seen_in_db` защищает новые чаты до записи в БД) или закрытии окна (исправлен баг лишнего 3-го тика: при закрытии окна чат закрывается синхронно на том же 2-м тике без лишнего уведомления в закрывающийся топик окна);
    - переоткрывает закрытые топики при возврате к чату или возобновлении генерации.
  - `_handle_subagent_finished()` — по-прежнему **удаляет** (`delete_forum_topic`) топик субагента после завершения работы агента.
  - `_send_to_forum()` — пересоздаёт топик, если он был удалён вручную в Telegram (`kind in {"window", "chat"}`).
  - `on_watch_event("user_message")` — вызывает `_resolve_forum_dest` до `consume_if_tg_forwarded(..., thread_id=thread_id)`.
- **[handlers.py](handlers.py)**:
  - `_resolve_chat_topic_for_message()` и расширенный `_resolve_target_for_message()` маршрутизируют текст, вложения и inline-кнопки из топика чата в нужное окно (и блокируют отправку, если окно проекта закрыто).
  - `_ensure_chat_topic_active()` — перед вставкой текста/файла из топика чата проверяет `lastConversationId`; если в окне открыт другой чат, переключает через `switch_to_conversation()` либо предупреждает пользователя вместо отправки в чужой чат.
  - `cmd_new_chat` использует окно текущего топика.
  - `record_tg_forwarded` передаёт `thread_id=message.message_thread_id`.

---

## 4. Структура файлов проекта

| Файл | Назначение |
| --- | --- |
| `styles.py` | Палитра 12 стилей окон, выбор без коллизий, форматтеры имён топиков и бейджей. |
| `state.py` | Персистентное состояние `runtime/state.json` (`window_topics`, `window_styles`, `chat_topics`, `pending_chat_topics`, `subagent_topics`, `conv_window_map`, `checklist_messages`, оффсеты, настройки). |
| `watcher.py` | Чтение `transcript.jsonl` / `transcript_full.jsonl`, артефактов, событий `update_steps` и read-only метаданных `conversation_summaries.db`. |
| `realtime_sync.py` | FSEvents-наблюдатель (`watchfiles`) за `brain/`, `conversation_summaries.db`, `annotations/`, `presence/`, `storage.json`, `workspaceStorage/` и нативный `MacWindowMonitor` (`AXObserver`). |
| `ide_controller.py` | Управление Antigravity IDE через Accessibility/JXA/CGEvent, чтение `workspaceStorage/*/state.vscdb`, переключение чатов через сайдбар. |
| `bot.py` | Основной цикл, форумная маршрутизация, жизненный цикл топиков окон, пользовательских чатов, pending-топиков `/new_chat` и субагентов, живые чеклисты. |
| `handlers.py` | Команды, inline-пульт, `/new_chat` со ссылкой на созданный топик, пересылка текста/файлов в окно или конкретный чат, кнопки `ask_question` / `Accept all`. |
| `hook_server.py` | Локальный HTTP-сервер (`127.0.0.1:8765/hook`) для Antigravity lifecycle hooks. |
| `hooks/hook_forwarder.py` | Форвардер hook-событий из stdin в `/hook` (fail-open). |
| `hooks/install_hooks.py` | Установка/удаление хуков в `~/.gemini/config/hooks.json`. |
| `config.py` | Загрузка `.env` и параметров конфигурации. |
| `formatting.py` | Конвертер Markdown → `MarkdownV2`, экранирование, сворачиваемые цитаты, разбиение текстов, форматирование чеклистов `update_steps`, парсинг заголовков. |

---

## 5. Результаты проверки

- `python3 -m py_compile` по всем `.py` файлам — без ошибок.
- Проверка всех 12 стилей против живого API Telegram `get_forum_topic_icon_stickers()` — **12/12 совпали**.
- Проверка read-only доступа к реальным `conversation_summaries.db` и `workspaceStorage/*/state.vscdb` (20 проектов) — успешно.
- Полный прогон симуляционных тестов (`styles.py`, `state.py`, `bot.py`, `handlers.py`):
  - уникальные цвета/иконки для первых 6 и 12 окон;
  - сохранение/восстановление `window_styles` и `chat_topics`;
  - сохранение legacy-чатов в топике окна;
  - создание топика для нового чата в стиле окна и ссылка в топике окна;
  - корректная работа `thread_id`-фильтра цитат;
  - переименование по авто-заголовку из БД;
  - DB-guard для субагентов, наследование стиля (включая вложенных субагентов) и удаление при завершении;
  - fallback при отклонении `icon_custom_emoji_id` и отсутствие повторного спама `edit_forum_topic`;
  - защита от закрытия работающего чата;
  - закрытие при «Новый чат», переключении, архивации и одновременном закрытии окна;
  - авто-переоткрытие при возврате к чату;
  - переключение чата в `handlers.py` и предупреждение, если чат не найден.
- Бот на момент завершения этапов 1–2 был запущен и проверен в фоне (ошибок нет). Актуальный статус запуска — в конце документа.

---

## 6. Этап 3: Мгновенная синхронизация (выполнено)

Реализована двумя параллельными субагентами и интегрирована в `bot.py`:

- **[realtime_sync.py](realtime_sync.py)** (`watchfiles 1.2.0` / macOS FSEvents + `MacWindowMonitor`):
  - отслеживание `brain/` (`transcript.jsonl`, `transcript_full.jsonl`, новые папки чатов, артефакты) с фильтрацией шума (`chunks/`, `scratch/`, `.DS_Store`, `*-shm`, `.lock` и т.п.);
  - отслеживание `conversation_summaries.db` / `-wal`, `annotations/*.pbtxt`, `presence/*.lock`, `globalStorage/storage.json` и `workspaceStorage/<id>/{state.vscdb,state.vscdb-wal,workspace.json}` (авто-подключение поздно созданных папок);
  - trailing-edge debounce `40ms` (bounded max-wait `160ms`);
  - нативный macOS `MacWindowMonitor` (`NSWorkspace` + `AXObserver` через `ctypes` к `ApplicationServices`) с авто-переподключением при перезапуске IDE и безопасным fallback при отсутствии Accessibility.
- **Antigravity Lifecycle Hooks** — [hook_forwarder.py](hooks/hook_forwarder.py), [install_hooks.py](hooks/install_hooks.py), `~/.gemini/config/hooks.json`:
  - установлены все 6 документированных событий (`SessionStart`, `PreInvocation`, `PostInvocation`, `Stop`, `PreToolUse`, `PostToolUse`) с matcher `ask_question|write_file|edit_file|invoke_subagent|manage_subagents|send_message`;
  - fail-open stdlib-форвардер с таймаутом `0.5s`, поддержкой `HOOK_SERVER_TOKEN` и `forwardedAt`.
- **Event-driven pipeline** — [config.py](config.py), [watcher.py](watcher.py), [hook_server.py](hook_server.py), [handlers.py](handlers.py), [bot.py](bot.py):
  - `REALTIME_SYNC_ENABLED=true`, `REALTIME_DEBOUNCE_MS=40`, `POLL_FALLBACK_INTERVAL_SEC=5.0`, `TOPIC_SYNC_INTERVAL_SEC=15.0`;
  - `TranscriptWatcher.trigger_poll()` с trailing-edge re-poll (до 5 проходов подряд, wake/stop ~`0.1ms`);
  - `bot.py` подключён к `RealtimeSync`, `HookServer` (неблокирующее пробуждение по всем 6 событиям) и `_topic_sync_event` (мгновенное пробуждение + быстрый `1.0s` повтор при ожидании 2-тикового debounce закрытия).
  - `handlers.py` мгновенно триггерит опрос/синхронизацию после отправки текста, файлов, `/new_chat`, `/new_window`, `/open`, ответов на `ask_question` и `Accept all` / `Reject all`.
- **Замеры и статус**: FSEvents задержки `55–78ms`, `hook_forwarder.py` `44.7ms` (fail-open `80.4ms`), живой `AXObserver` подключён к `Antigravity IDE` (`pid=5852`, `windows=1`), бот работает.

---

## 7. Этап 4: Перевод всех сообщений на MarkdownV2 (выполнено)

- **[formatting.py](formatting.py)**:
  - добавлены `escape_mdv2`, `escape_mdv2_code`, `escape_mdv2_url`, `utf16_len`, `mdv2_bold`, `mdv2_italic`, `mdv2_code`, `mdv2_pre`, `mdv2_link` (с фильтрацией `file://` → `` `label` ``), `mdv2_blockquote`, `mdv2_expandable_blockquote` (`**>...||`), `mdv2_to_plain_fallback`;
  - реализованы `markdown_to_mdv2()` и `split_markdown_to_mdv2()` (конвертация заголовков, `**жирного**`, `*курсива*`, `~~зачёркнутого~~`, инлайн-кода, fenced code blocks с закрытием/переоткрытием при разбиении, таблиц в monospace `pre`, списков, цитат, ссылок; сохранение `snake_case` и Python dunders вроде `__init__` литерально; учёт лимита 4096 UTF-16).
- **[watcher.py](watcher.py)**: `_format_step_card_mdv2` (заменил `_format_step_card_html`) — карточки шагов в топиках со сворачиваемыми блоками `**>...||`.
- **[bot.py](bot.py)**: `_format_assistant_chunks` конвертирует ответы `<= 50` строк через `split_markdown_to_mdv2`, ответы `> 50` строк заворачивает в `mdv2_expandable_blockquote`; все интро, уведомления о топиках/чатах/субагентах, цитаты, прогресс, вопросы и карточки изменений отправляются в `MarkdownV2`; в `_send_msg_safe` и `_edit_msg_safe` добавлен fallback на plain text при `can't parse entities`.
- **[handlers.py](handlers.py)**: все карточки, меню, команды, уведомления `send_temp_info`, `send_tracked_message`, `_edit_mdv2` и `_reply_mdv2` переведены на `MarkdownV2` с fallback при ошибке парсинга; остатков `parse_mode="HTML"` / `escape_html` в `bot.py`, `handlers.py` и `watcher.py` не осталось.
- **Проверка**: строгий MarkdownV2-валидатор прошёл на сложных примерах (таблицы, длинный код, незакрытый fence, `file://`, `https://` со скобками, `__init__`, `snake_case`, ответы `> 50` строк, step cards, все меню и карточки).

---

## 8. Этап 5: Закрепляемые живые чеклисты `update_steps` (выполнено)

- **[formatting.py](formatting.py)**: добавлены `parse_update_steps_arg`, `checklist_all_terminal` и `format_checklist_mdv2` (MarkdownV2-оформление со счётчиком `done/total` и статусами: `✅ ~done~`, `🔄 *in_progress*`, `○ pending`, `⏭ ~skipped~`, `❌ *failed*`, заголовок меняется на `План выполнен` / `План завершён` / `План пропущен`, защита по лимиту 3900 UTF-16).
- **[state.py](state.py)**: добавлено персистентное поле `checklist_messages` (ключ `f"{chat_id}:{conv_id}"`, с ограничением 200 записей по `updated_at`), переживающее перезапуск бота.
- **[watcher.py](watcher.py)**:
  - обработка `update_steps` (включая догрузку `transcript_full.jsonl` при `truncated_fields`) и отправка `WatchEvent(kind="checklist")` независимо от флага `show_progress`;
  - отметка `turn_closed=True` при новом `USER_INPUT`;
  - отображение прогресса `📋 update_steps (done/total)` в `_format_tool_call_line`.
- **[bot.py](bot.py)**:
  - `_pin_msg_safe`, `_unpin_msg_safe`, `_should_replace_checklist` и `_upsert_checklist_message`: отправка отдельного сообщения вне цепочки удаляемых `step_card`, тихое закрепление (`disable_notification=True`) в топике форума или DM, обновление на месте без дубликатов;
  - при новом ходе после завершённого (или брошенного без пересечений) списка старый закреп снимается, отправляется и закрепляется новый;
  - очистка `checklist_messages` при удалении топика субагента;
  - пересоздание и повторный закреп, если сообщение удалили вручную.
- **[hooks/install_hooks.py](hooks/install_hooks.py)**: `update_steps` добавлен в `TOOL_MATCHER`, хук переустановлен в `~/.gemini/config/hooks.json`.
- **Проверка**: `py_compile`, строгий MarkdownV2-валидатор на **526 реальных** вызовах `update_steps` из локальных транскриптов и 16 сценариев жизненного цикла прошли успешно. Права бота в форум-чате подтверждены (`administrator`, `can_pin_messages: True`).

---

## 9. Этап 6: Команда `/new_chat` с созданием топика и ссылкой (выполнено)

Реализовано поведение `/new_chat`, кнопки `✨ Новый чат` на клавиатуре и inline-кнопки `ide:newchat` в пульте: создаётся новый чат для открытого целевого окна, сразу открывается топик в стиле окна и отправляется **постоянное сообщение со ссылкой для перехода** (и inline-кнопкой) в исходный топик или чат.

- **[state.py](state.py)**:
  - Добавлено персистентное поле `pending_chat_topics` (`window_key -> entry`), чтобы топик нового чата существовал до первого сообщения (IDE присваивает `conversation_id` только после отправки первого промпта).
  - При загрузке `state.json` очищается временный флаг `sending`; добавлен метод `find_pending_chat_topic_by_thread()`.
- **[bot.py](bot.py)**:
  - Добавлен `create_new_chat_for_target(...)`: выбирает открытое окно (с приоритетом по `target_wkey`, устойчиво к смене заголовка), защищает от сброса только что отправляемого чата (`sending` / `has_sent_message` < 15 сек), нажимает `New Conversation` в IDE, создаёт топик `<цвет> 💬 Новый чат` в стиле окна либо переиспользует существующий пустой pending-топик (с проверкой через `reopen_forum_topic` и пересозданием при ручном удалении в Telegram).
  - Добавлен `_adopt_pending_chat_topic_locked()` (вызывается в `_resolve_forum_dest()`): при первом сообщении из Telegram или IDE «усыновляет» pending-топик под реальный `conversation_id` без создания дубликата и сохраняет подавление эхо-цитаты по `thread_id`. Субагенты (`meta.non_top_level`) pending-топик не перехватывают.
  - В `_match_window_for_conv_locked()` добавлен параметр `allow_folderless_guess=False` для этапа сопоставления с pending-топиком, чтобы до записи в БД новый чат не уходил по ошибке в окно без папки.
  - В `sync_window_topics()` пустой pending-топик закрывается при закрытии окна с папкой и удаляется при удалении окна без папки (и остаётся открытым, пока окно активно).
- **[handlers.py](handlers.py)**:
  - `BotHandlers` принимает `on_new_chat`; добавлены `_resolve_target_window_key_for_message()`, `_resolve_pending_chat_topic_for_message()`, `_ensure_pending_chat_active()`, `_send_new_chat_link()` и `_execute_new_chat()`.
  - Сообщение со ссылкой отправляется постоянно (не через `send_temp_info`), содержит MarkdownV2-ссылку `перейти в топик` и inline URL-кнопку `💬 Перейти в новый чат` (если команда вызвана из самого пустого pending-топика — отвечает «Вы уже в новом чате для …» со ссылкой).
  - Учтены вызов из General (`origin_thread_id == 1` не передаётся в `message_thread_id` при fallback), из топика субагента и из закрытого окна (`window_topics` также проверяет `closed`).
  - Перед первым сообщением (текст или вложение) из pending-топика `_ensure_pending_chat_active()` при необходимости повторно нажимает `New Conversation`; после `has_sent_message=True` сброс не выполняется.
  - Обе точки входа (`cmd_new_chat` и `ide:newchat`) используют единый `_execute_new_chat()`.
- **Проверка**:
  - `python3 -m py_compile` по всем `.py` файлам — без ошибок.
  - 16/16 симуляционных сценариев пройдены (вызов из топика чата, окна, General, DM, субагента, закрытого окна и самого pending-топика; переиспользование/пересоздание удалённого топика; валидация `MarkdownV2`; защита от сброса при быстрой отправке второго сообщения; защита от перехвата субагентом; усыновление до flush БД при открытом окне без папки; reload `state.json`; закрытие/удаление окон).
  - Живой клик `/new_chat` в реальном окне IDE пока **не выполнялся** (чтобы не сбрасывать активную переписку) — осталось проверить вручную из Telegram.

---

## 10. Этап 7: Git-репозиторий и исправление ошибок/уязвимостей по итогам код-ревью (выполнено)

- **Git**: инициализирован локальный репозиторий (`main`, базовый коммит `2ea7a3b`), секреты `.env` и `runtime/` исключены через `.gitignore`.
- **Зависимости и конфигурация** ([requirements.txt](requirements.txt), [config.py](config.py), [hook_server.py](hook_server.py), [state.py](state.py)):
  - добавлен `watchfiles>=1.0.0`, безопасные парсеры чисел/ID, опция `allow_unrestricted_fs=False`;
  - `HookServer` отказывается слушать non-loopback без `HOOK_SERVER_TOKEN`;
  - `BridgeState`: `RLock`, `mkstemp` + `fsync`, бэкап битого `state.json`, `O(1)` lookup `sent_step_keys`, `set_bounded_token()`, сохранение пользовательского `send_temp_media` между перезапусками.
- **Форматирование** ([formatting.py](formatting.py)): устранён бесконечный цикл и превышение `max_utf16` в `split_markdown_to_mdv2()`, исправлены fallback `format_checklist_mdv2()`, inline triple-backticks, пустые code-блоки, сохранение отступов, UTF-16 `split_text()`, `mdv2_to_plain_fallback()`, таблицы и `sanitize_filename()`.
- **Watcher** ([watcher.py](watcher.py)): containment-проверка `media` URI и симлинков, `advance_existing` при выключении/включении `mirror_enabled`, атомарный rollback буферов `process_entry()`, восстановление на битых JSONL-строках, отложенный `transcript_full.jsonl` + кэш оффсетов, SQLite `as_uri()` + чанкинг `IN (...)`, чтение `archived:true` из `annotations/*.pbtxt`, UTF-16 лимит `_format_step_card_mdv2()`, строгое разбиение по `b"\n"`, дедупликация вложений, вынесение синхронного I/O в `asyncio.to_thread`.
- **IDE & Realtime Sync** ([ide_controller.py](ide_controller.py), [realtime_sync.py](realtime_sync.py)): разделитель `--` и UTF-8 в `_run_osascript()`, строгий фокус `isSameElement` (без слепого `Cmd+V`/fallback), строгий `resolve_target_window()`, `try/finally` буфер обмена с `changeCount`, удаление ненадёжного `pressCenterClick()`, интерактивные роли для Accept/Reject, containment ФС, `list_windows_checked()`, унификация `findRunningApp()`; в `realtime_sync.py` — polling `runningApplications` + `_ax_lock`, `CFRetain` и `CFRunLoopRunInMode`, защита `start()`/`stop()` от гонок и потокобезопасная отмена таймеров, очистка мёртвых `CFRef`.
- **Бот и хендлеры** ([bot.py](bot.py), [handlers.py](handlers.py)):
  - `bot.py`: cooldown на `TelegramRetryAfter` для forum-методов, защита `_topic_lock`, защита от дублей топиков при `topic gone`, учёт `meta.archived`, retry загрузки иконок при временном сбое, `asyncio.to_thread` для `get_conversation_title` и сохранения состояния;
  - `handlers.py`: проверка `chat.id` (закрыта утечка в сторонние группы), owner-token/in-flight защита от TOCTOU (`cb_qopt`, `cb_qsub`, `cb_file_changes`, `pending_chat_topics`), отложенный `q.answered = True` до успеха вставки, проверка активного диалога и `notice` в коллбэках, уникальные имена вложений и очистка секретов из ошибок скачивания, `CommandObject.args` + `ignore_case=True`, `_normalize_thread_id()`, UTF-16 нарезка, whitelist `acc`/`rej`, стабильные `win:` токены, фильтрация `/new_chat` в промптах.
- **Тесты**: добавлен [tests/test_security_and_regression.py](tests/test_security_and_regression.py) (`14/14` unittest проходят за `0.06s`), `py_compile` по всем `.py` файлам и синтаксис 14 JXA-блоков пройдены.

---

## 11. Текущий статус и открытые проверки

- **Процесс бота**: переведён на управление из расширения Antigravity IDE (автозапуск, Keychain, Settings UI).
- **Осталось проверить вживую**:
  - `/new_chat` в реальном топике, переход по ссылке и усыновление топика после первого сообщения;
  - отображение, закрепление и обновление чеклиста `update_steps`;
  - вставку текста/вложений в активное окно IDE с новой строгой проверкой фокуса `AXTextArea`.
