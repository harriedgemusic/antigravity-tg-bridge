import type { BridgePhase, UiLanguage } from '../extension/types'

export interface Strings {
  title: string
  subtitle: string
  statusTitle: string
  authTitle: string
  authSub: string
  securityNote: string
  behaviorTitle: string
  behaviorSub: string
  syncTitle: string
  pathsTitle: string
  diagTitle: string
  start: string
  stop: string
  restart: string
  testConn: string
  showLogs: string
  openSettings: string
  save: string
  saveAndRestart: string
  clearToken: string
  generate: string
  show: string
  hide: string
  importEnv: string
  installDeps: string
  installHooks: string
  removeHooks: string
  openAccessibility: string
  refresh: string
  botToken: string
  botTokenSaved: (hint: string) => string
  botTokenHint: string
  allowedUserIds: string
  allowedUserIdsHint: string
  forumChatId: string
  forumChatIdHint: string
  hookToken: string
  hookTokenSaved: (hint: string) => string
  hookTokenHint: string
  autoStart: string
  autoSubmit: string
  mirrorEnabled: string
  showProgress: string
  sendTempMedia: string
  restoreClipboard: string
  allowUnrestrictedFs: string
  realtimeSyncEnabled: string
  hookServerEnabled: string
  focusChatShortcut: string
  submitKey: string
  projectsRoots: string
  browserDefaultDir: string
  realtimeDebounceMs: string
  pollIntervalSec: string
  pollFallbackIntervalSec: string
  topicSyncIntervalSec: string
  infoDeleteDelaySec: string
  hookServerHost: string
  hookServerPort: string
  pythonPath: string
  pythonPathHint: string
  appName: string
  ideCliPath: string
  agyCliPath: string
  dataDir: string
  storageJsonPath: string
  depsOk: string
  depsMissing: string
  accessOk: string
  accessMissing: string
  accessNA: string
  hooksInstalled: string
  hooksNotInstalled: string
  roleLeader: string
  roleFollower: string
  runtimeDir: string
  pythonLabel: string
  depsLabel: string
  accessLabel: string
  hooksLabel: string
  legacyEnvLabel: string
  legacyEnvFound: string
  legacyEnvMissing: string
  phaseLabels: Record<BridgePhase, string>
  tokenNotSet: string
  testOk: (user: string, id: string) => string
  testFail: (err: string) => string
  sidebarNoToken: string
}

const EN: Strings = {
  title: 'Antigravity Telegram Bridge',
  subtitle: 'Auto-started Telegram remote control and mirroring for Antigravity IDE',
  statusTitle: 'Bridge Status',
  authTitle: 'Telegram Authorization',
  authSub: 'Credentials are stored in macOS Keychain via VS Code SecretStorage.',
  securityNote:
    'Tokens and numeric IDs (5+ digits) are never written to settings.json, command-line arguments, or git. They are passed via subprocess environment variables and redacted from extension logs.',
  behaviorTitle: 'Behavior & IDE Control',
  behaviorSub: 'Control how messages and attachments move between Telegram and Antigravity IDE.',
  syncTitle: 'Realtime Sync & Hook Server',
  pathsTitle: 'Runtime & Executable Paths',
  diagTitle: 'Diagnostics & Setup',
  start: 'Start',
  stop: 'Stop',
  restart: 'Restart',
  testConn: 'Test Token',
  showLogs: 'Logs',
  openSettings: 'Open Settings',
  save: 'Save',
  saveAndRestart: 'Save & Restart Bot',
  clearToken: 'Clear',
  generate: 'Generate',
  show: 'Show',
  hide: 'Hide',
  importEnv: 'Import .env…',
  installDeps: 'Install / Repair Python Deps',
  installHooks: 'Install Lifecycle Hooks',
  removeHooks: 'Remove Hooks',
  openAccessibility: 'Open Accessibility Settings',
  refresh: 'Refresh',
  botToken: 'Telegram Bot Token',
  botTokenSaved: (hint) => `Saved in Keychain (${hint}) — leave empty to keep`,
  botTokenHint: 'Obtain from @BotFather (format: 123456789:ABCdef…). Leave blank to keep the saved token.',
  allowedUserIds: 'Allowed User IDs',
  allowedUserIdsHint:
    'Comma-separated numeric Telegram user IDs. Leave empty on first run, send /start to your bot to discover your ID, then add it here.',
  forumChatId: 'Forum Supergroup Chat ID (optional)',
  forumChatIdHint: 'Numeric -100… ID or a t.me/c/… link to sync each project window and chat as a forum topic.',
  hookToken: 'Hook Server Token (optional)',
  hookTokenSaved: (hint) => `Saved in Keychain (${hint}) — leave empty to keep`,
  hookTokenHint: 'Shared secret for X-Hook-Token header (min 16 chars; auto-generated when installing hooks). Hook server only binds to loopback HTTP hosts.',
  autoStart: 'Auto-start bot when Antigravity IDE launches',
  autoSubmit: 'Auto-submit after pasting text/media into IDE',
  mirrorEnabled: 'Mirror Antigravity replies to Telegram',
  showProgress: 'Show live tool/progress updates',
  sendTempMedia: 'Send generated images & media artifacts',
  restoreClipboard: 'Restore clipboard after pasting text',
  allowUnrestrictedFs: 'Allow browsing outside Projects Roots (less safe)',
  realtimeSyncEnabled: 'Enable realtime FSEvents + AXObserver sync',
  hookServerEnabled: 'Enable local lifecycle hook HTTP server',
  focusChatShortcut: 'Focus Chat Shortcut',
  submitKey: 'Submit Key',
  projectsRoots: 'Projects Roots (comma-separated)',
  browserDefaultDir: 'Folder Browser Default Directory',
  realtimeDebounceMs: 'Realtime Debounce (ms)',
  pollIntervalSec: 'Poll Interval (s, fallback mode)',
  pollFallbackIntervalSec: 'Poll Fallback Interval (s, realtime mode)',
  topicSyncIntervalSec: 'Topic Sync Interval (s)',
  infoDeleteDelaySec: 'Info Auto-Delete Delay (s)',
  hookServerHost: 'Hook Server Host',
  hookServerPort: 'Hook Server Port',
  pythonPath: 'Python Executable (optional)',
  pythonPathHint: 'Leave empty to auto-detect a managed venv or system Python 3.10+.',
  appName: 'macOS App Name',
  ideCliPath: 'Antigravity IDE CLI Path',
  agyCliPath: 'agy CLI Path',
  dataDir: 'Antigravity Data Directory',
  storageJsonPath: 'IDE storage.json Path',
  depsOk: 'Python deps OK',
  depsMissing: 'Deps missing',
  accessOk: 'Accessibility OK',
  accessMissing: 'Accessibility required',
  accessNA: 'Accessibility N/A',
  hooksInstalled: 'Hooks installed',
  hooksNotInstalled: 'Hooks off',
  roleLeader: 'Leader window',
  roleFollower: 'Follower window',
  runtimeDir: 'Runtime Directory',
  pythonLabel: 'Python',
  depsLabel: 'Packages',
  accessLabel: 'macOS Accessibility',
  hooksLabel: 'Lifecycle Hooks',
  legacyEnvLabel: 'Local .env File',
  legacyEnvFound: 'Detected (click "Import .env…" to migrate into Keychain)',
  legacyEnvMissing: 'None detected',
  phaseLabels: {
    needs_setup: 'Setup required',
    stopped: 'Stopped',
    starting: 'Starting…',
    running: 'Running',
    shared: 'Running (shared)',
    stopping: 'Stopping…',
    conflict: 'Token conflict',
    error: 'Error',
  },
  tokenNotSet: 'Bot token not set',
  testOk: (user, id) => `Connected: ${user || 'OK'}${id ? ` (id: ${id})` : ''}`,
  testFail: (err) => `Connection failed: ${err}`,
  sidebarNoToken: 'Add your @BotFather token in Settings to auto-start the bridge.',
}

const RU: Strings = {
  title: 'Antigravity Telegram Bridge',
  subtitle: 'Автозапуск и управление Antigravity IDE из Telegram',
  statusTitle: 'Статус моста',
  authTitle: 'Авторизация в Telegram',
  authSub: 'Учётные данные хранятся в macOS Keychain через VS Code SecretStorage.',
  securityNote:
    'Токены и числовые ID (от 5 цифр) никогда не записываются в settings.json, аргументы командной строки или git. Они передаются через переменные окружения дочернего процесса и маскируются в логах расширения.',
  behaviorTitle: 'Поведение и управление IDE',
  behaviorSub: 'Настройка обмена сообщениями и вложениями между Telegram и Antigravity IDE.',
  syncTitle: 'Realtime-синхронизация и Hook-сервер',
  pathsTitle: 'Пути к интерпретатору и CLI',
  diagTitle: 'Диагностика и настройка',
  start: 'Запустить',
  stop: 'Остановить',
  restart: 'Перезапустить',
  testConn: 'Проверить токен',
  showLogs: 'Логи',
  openSettings: 'Открыть настройки',
  save: 'Сохранить',
  saveAndRestart: 'Сохранить и перезапустить',
  clearToken: 'Очистить',
  generate: 'Сгенерировать',
  show: 'Показать',
  hide: 'Скрыть',
  importEnv: 'Импорт .env…',
  installDeps: 'Установить / починить зависимости',
  installHooks: 'Установить хуки',
  removeHooks: 'Удалить хуки',
  openAccessibility: 'Открыть Универсальный доступ',
  refresh: 'Обновить',
  botToken: 'Токен Telegram-бота',
  botTokenSaved: (hint) => `Сохранён в Keychain (${hint}) — оставьте пустым, чтобы не менять`,
  botTokenHint: 'Получите у @BotFather (формат: 123456789:ABCdef…). Оставьте пустым, чтобы сохранить текущий.',
  allowedUserIds: 'Разрешённые User ID',
  allowedUserIdsHint:
    'Числовые Telegram ID через запятую. При первом запуске оставьте пустым, напишите боту /start — он покажет ваш ID.',
  forumChatId: 'Chat ID форум-супергруппы (необязательно)',
  forumChatIdHint: 'ID вида -100… или ссылка t.me/c/… для синхронизации окон и чатов как топиков форума.',
  hookToken: 'Токен Hook-сервера (необязательно)',
  hookTokenSaved: (hint) => `Сохранён в Keychain (${hint}) — оставьте пустым, чтобы не менять`,
  hookTokenHint: 'Секрет для заголовка X-Hook-Token (мин. 16 символов; генерируется автоматически при установке хуков). Hook-сервер работает только по HTTP на loopback-адресах.',
  autoStart: 'Автозапуск бота при старте Antigravity IDE',
  autoSubmit: 'Автоотправка после вставки текста/файлов в IDE',
  mirrorEnabled: 'Зеркалировать ответы Antigravity в Telegram',
  showProgress: 'Показывать прогресс и вызовы инструментов',
  sendTempMedia: 'Отправлять сгенерированные изображения и артефакты',
  restoreClipboard: 'Восстанавливать буфер обмена после вставки',
  allowUnrestrictedFs: 'Разрешить обзор папок вне Projects Roots (менее безопасно)',
  realtimeSyncEnabled: 'Включить мгновенную синхронизацию FSEvents + AXObserver',
  hookServerEnabled: 'Включить локальный HTTP-сервер lifecycle-хуков',
  focusChatShortcut: 'Шорткат фокуса чата',
  submitKey: 'Клавиша отправки',
  projectsRoots: 'Корневые папки проектов (через запятую)',
  browserDefaultDir: 'Стартовая папка браузера',
  realtimeDebounceMs: 'Задержка debounce (мс)',
  pollIntervalSec: 'Интервал опроса (сек, обычный режим)',
  pollFallbackIntervalSec: 'Резервный интервал опроса (сек, realtime)',
  topicSyncIntervalSec: 'Интервал синхронизации топиков (сек)',
  infoDeleteDelaySec: 'Удаление инфо-сообщений через (сек)',
  hookServerHost: 'Хост Hook-сервера',
  hookServerPort: 'Порт Hook-сервера',
  pythonPath: 'Путь к Python (необязательно)',
  pythonPathHint: 'Оставьте пустым для автоопределения venv или системного Python 3.10+.',
  appName: 'Имя приложения macOS',
  ideCliPath: 'Путь к CLI Antigravity IDE',
  agyCliPath: 'Путь к CLI agy',
  dataDir: 'Папка данных Antigravity',
  storageJsonPath: 'Путь к storage.json IDE',
  depsOk: 'Зависимости OK',
  depsMissing: 'Нет зависимостей',
  accessOk: 'Accessibility OK',
  accessMissing: 'Нужен доступ macOS',
  accessNA: 'Accessibility н/п',
  hooksInstalled: 'Хуки активны',
  hooksNotInstalled: 'Хуки выкл.',
  roleLeader: 'Главное окно',
  roleFollower: 'Ведомое окно',
  runtimeDir: 'Папка runtime',
  pythonLabel: 'Python',
  depsLabel: 'Пакеты',
  accessLabel: 'Универсальный доступ macOS',
  hooksLabel: 'Lifecycle-хуки',
  legacyEnvLabel: 'Локальный файл .env',
  legacyEnvFound: 'Найден (нажмите «Импорт .env…» для переноса в Keychain)',
  legacyEnvMissing: 'Не найден',
  phaseLabels: {
    needs_setup: 'Нужна настройка',
    stopped: 'Остановлен',
    starting: 'Запуск…',
    running: 'Работает',
    shared: 'Работает (общее окно)',
    stopping: 'Остановка…',
    conflict: 'Конфликт токена',
    error: 'Ошибка',
  },
  tokenNotSet: 'Токен не задан',
  testOk: (user, id) => `Подключено: ${user || 'OK'}${id ? ` (id: ${id})` : ''}`,
  testFail: (err) => `Ошибка подключения: ${err}`,
  sidebarNoToken: 'Укажите токен @BotFather в настройках для автозапуска моста.',
}

export function getStrings(lang: UiLanguage): Strings {
  return lang === 'ru' ? RU : EN
}
