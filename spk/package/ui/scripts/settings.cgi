#!/bin/sh
# settings.cgi — тонкий CGI вкладки «Настройки» (ключ settings = имя CGI, контракт канона).
#
# Назначение (план §4, spec §4): дать DSM-интерфейсу настраивать пакет БЕЗ SSH. CGI —
# только парсер HTTP: разбирает метод/действие/тело и ДЕЛЕГИРУЕТ всё в обёртку
# yandex-disk. Вся логика/валидация/запись живёт там и в common.sh (единый источник
# истины канона), CGI не дублирует ни путей, ни парсера.
#
# Действия (action= в QUERY_STRING):
#   GET  get-config              -> JSON {dir,remote,clean_thumbs,interval,token_configured,version}
#   POST set-folder  (тело)      -> запись config.cfg; тело = 3 строки dir\nremote\nclean_thumbs
#   POST set-token   (тело)      -> запись rclone.conf; тело = JSON-токен ВЕРБАТИМ -> stdin
#   POST check-folder(тело)      -> JSON {exists,writable,owner}; тело = путь одной строкой
#   GET  get-exclude             -> JSON {exclude:[...],max}; папки-исключения (отн. папки синхронизации)
#   POST set-exclude (тело)      -> запись списка исключений; тело = по папке в строке (пусто = очистить)
#   POST list-dirs   (тело)      -> JSON {cwd,dirs:[...]}; подпапки <тело> ВНУТРИ папки синхронизации
#   POST sync                    -> запустить yandex-disk sync (детали — в журнале rclone)
#
# Привилегии (ИСПРАВЛЕНО 2026-06-20 по diag.cgi): 3rdparty-CGI исполняется как САМ
# пользователь пакета sc-yandexdisk (conf/privilege: run-as: package; diag: euid=256139,
# обе папки конфигов writable, файлы создаются sc-yandexdisk:synocommunity). Спайк Phase 0
# (2026-06-14) ошибочно дал «root» — отсюда исходное (неверное) «sudo -u sc-yandexdisk».
# Но sc-yandexdisk беспарольно sudo НЕ может: в контексте synoscgi sudo ждёт пароль и
# ЗАВИСАЕТ -> весь дашборд падал на загрузке с HTTP 500 (get-config). Раз CGI уже = нужный
# пользователь, privilege-drop НЕ нужен: ВСЕ операции (чтение/запись config.cfg и rclone.conf,
# sync) идут НАПРЯМУЮ через yd(). Файлы сразу sc-yandexdisk-овые (rclone.conf 0600 читается
# периодическим sync), без root и без chown. Никакого sudo — гейт check-ui-contract.sh это
# стережёт, тест T44 проверяет чтение И запись при «отравленном» sudo на PATH.
#
# Безопасность (§6, §7): токен приходит ТОЛЬКО телом POST и стримится в stdin set-token
# (read_body | yd set-token), НИКОГДА не в argv/QUERY_STRING/переменную/лог. Мутации
# (POST) требуют DSM SynoToken (CSRF) — здесь проверяется НАЛИЧИЕ; валидность сессии
# обеспечивает webman за DSM-логином (NAS-проверка, §9). Инъекция в root-CGI =
# компрометация root, поэтому ввод не интерпретируется оболочкой: action ограничен
# [A-Za-z-], dir/remote уходят в обёртку как argv (она их валидирует §3.4),
# проценто-декодирование НЕ применяется (тело — сырые байты, UTF-8/пробелы в пути целы;
# dash printf %b не умеет \xHH, так что «стандартный» urldecode непортируем).

set -u

# --- Расположение обёртки (self-relative, как common.sh у самой обёртки) ------
# Установлено: target/ui/scripts/settings.cgi -> обёртка target/yandex-disk. YD_BIN
# переопределяется в тестах/нестандартной установке; иначе вычисляется от $0.
# pwd -P ОБЯЗАТЕЛЕН (физический путь): DSM монтирует UI как симлинк
# /usr/syno/synoman/webman/3rdparty/YandexDisk -> /var/packages/YandexDisk/target/ui,
# и $0 приходит через него. С логическим pwd симлинк не разворачивается, и
# "scripts/../.." уводит в .../webman/3rdparty (а не в target) => YD_BIN указывает на
# несуществующий файл => обёртка не вызывается => HTTP 500. -P разворачивает симлинк.
SELF_DIR=$(cd "$(dirname "$0")" 2>/dev/null && pwd -P 2>/dev/null || echo /var/packages/YandexDisk/target/ui/scripts)
PKG_TARGET=$(cd "$SELF_DIR/../.." 2>/dev/null && pwd -P 2>/dev/null || echo /var/packages/YandexDisk/target)
YD_BIN="${YD_BIN:-$PKG_TARGET/yandex-disk}"
# Подстраховка: если self-relative резолв всё же промахнулся — известные пути установки
# (usr-local-linker symlink, затем канонический target). Тесты задают YD_BIN явно.
[ -x "$YD_BIN" ] || YD_BIN=/usr/local/bin/yandex-disk
[ -x "$YD_BIN" ] || YD_BIN=/var/packages/YandexDisk/target/yandex-disk

# yd <subcommand> [args...] — вызвать обёртку НАПРЯМУЮ. CGI уже исполняется как
# sc-yandexdisk (run-as: package; подтверждено diag.cgi), поэтому privilege-drop НЕ нужен:
# и чтения (get-config/check-folder), и записи (set-folder/set-token), и sync идут как сам
# пользователь пакета — файлы сразу sc-yandexdisk-овые. stdin проксируется как есть (нужно
# set-token). НИКАКОГО sudo: именно он (sc-yandexdisk не может беспарольно sudo) и зависал
# в synoscgi, обрушивая дашборд в HTTP 500.
yd() { "$YD_BIN" "$@"; }

# --- HTTP-ответ --------------------------------------------------------------
# Заголовки в стиле существующих CGI (LF; webman принимает). Успех (200) — без
# Status-строки (как у status.cgi/log.cgi); ошибка несёт Status с кодом.
head_ok()  { echo "Content-Type: application/json; charset=utf-8"; echo ""; }
head_err() { echo "Status: $1"; echo "Content-Type: application/json; charset=utf-8"; echo ""; }

# Экранирование значения для JSON-строки. Значения из обёртки уже без '"' (cfg() их
# срезает) и без перевода строки (validate_dir это гарантирует на записи), но защищаемся
# от любых: переводы строк/CR -> пробелы (одна строка JSON), затем '\' и '"' -> экранируем.
jesc() { printf '%s' "${1:-}" | tr '\n\r\t' '   ' | sed -e 's/\\/\\\\/g' -e 's/"/\\"/g'; }

# stdin: сырые строки по одной -> JSON-массив строк. Табы -> пробел, прочие управляющие
# символы (в именах папок их быть не должно, но JSON.parse на них упадёт) выбрасываются;
# '\' и '"' экранируются. Пустой ввод -> [].
json_str_array() {
    tr '\t' ' ' | tr -d '\000-\010\013-\037' | sed -e 's/\\/\\\\/g' -e 's/"/\\"/g' \
        | awk 'BEGIN{printf "["} {printf "%s\"%s\"", (NR>1 ? "," : ""), $0} END{printf "]"}'
}

json_error() {  # $1=status-строка (напр. "400 Bad Request"), $2=сообщение
    head_err "$1"
    printf '{"ok":false,"error":"%s"}\n' "$(jesc "$2")"
}

json_ok_msg() {  # $1=сообщение
    head_ok
    printf '{"ok":true,"message":"%s"}\n' "$(jesc "$1")"
}

# Прочитать ровно CONTENT_LENGTH байт тела POST. По байту: pipe/сокет может вернуть
# короткое чтение, а тела крошечные (путь / 3 строки / JSON-токен). Возвращает пусто,
# если длины нет/0. Для set-token читается в pipe (секрет НЕ оседает в переменной).
read_body() {
    _len="${CONTENT_LENGTH:-0}"
    case "$_len" in ''|*[!0-9]*) _len=0 ;; esac
    [ "$_len" -gt 0 ] || return 0
    dd bs=1 count="$_len" 2>/dev/null
}

# CSRF (§6/§7): мутации обязаны нести DSM SynoToken — его шлёт аутентифицированный UI
# (заголовок X-SYNO-TOKEN => HTTP_X_SYNO_TOKEN, либо параметр SynoToken=), а кросс-сайт
# его прочитать не может. Проверяем НАЛИЧИЕ; валидность сессии — webman (NAS, §9).
require_csrf() {
    [ -n "${HTTP_X_SYNO_TOKEN:-}" ] && return 0
    case "${QUERY_STRING:-}" in *SynoToken=?*) return 0 ;; esac
    return 1
}

# --- Реализация действий -----------------------------------------------------
# Преднаполнение формы: текущий конфиг как JSON. token_configured — булев флаг (БЕЗ
# значения токена). interval пока всегда пуст (Опция B вне MVP) — поле задела под §3.3.
# version — версия УСТАНОВЛЕННОГО пакета (INFO): по ней UI замечает, что браузер показывает
# устаревший main.js из кэша (пусто, если INFO нечитаем — тогда UI не сравнивает).
do_get_config() {
    _out=$(yd get-config 2>/dev/null) \
        || { json_error "500 Internal Server Error" "get-config failed"; return; }
    _dir=$(printf '%s\n' "$_out" | sed -n 's/^dir=//p')
    _remote=$(printf '%s\n' "$_out" | sed -n 's/^remote=//p')
    _ct=$(printf '%s\n' "$_out" | sed -n 's/^clean_thumbs=//p')
    _interval=$(printf '%s\n' "$_out" | sed -n 's/^interval=//p')
    _ver=$(printf '%s\n' "$_out" | sed -n 's/^version=//p')
    _tokbool=false
    [ "$(printf '%s\n' "$_out" | sed -n 's/^token_configured=//p')" = 1 ] && _tokbool=true
    head_ok
    printf '{"dir":"%s","remote":"%s","clean_thumbs":"%s","interval":"%s","token_configured":%s,"version":"%s"}\n' \
        "$(jesc "$_dir")" "$(jesc "$_remote")" "$(jesc "$_ct")" "$(jesc "$_interval")" "$_tokbool" "$(jesc "$_ver")"
}

# Живая проверка папки: существует / доступна на запись sc-yandexdisk / владелец.
# Тело = путь одной строкой (сырые байты — UTF-8/пробелы целы, без urldecode).
do_check_folder() {
    _dir=$(read_body | sed -n '1p')
    _out=$(yd check-folder "$_dir" 2>/dev/null) \
        || { json_error "400 Bad Request" "check-folder failed"; return; }
    _ex=false;  [ "$(printf '%s\n' "$_out" | sed -n 's/^exists=//p')"   = 1 ] && _ex=true
    _wr=false;  [ "$(printf '%s\n' "$_out" | sed -n 's/^writable=//p')" = 1 ] && _wr=true
    _own=$(printf '%s\n' "$_out" | sed -n 's/^owner=//p')
    head_ok
    printf '{"exists":%s,"writable":%s,"owner":"%s"}\n' "$_ex" "$_wr" "$(jesc "$_own")"
}

# Папки-исключения: чтение списка. Пути — ОТНОСИТЕЛЬНО папки синхронизации (так их хранит
# обёртка); max — предел числа записей (для UI).
do_get_exclude() {
    _out=$(yd get-exclude 2>/dev/null) \
        || { json_error "500 Internal Server Error" "get-exclude failed"; return; }
    _max=$(printf '%s\n' "$_out" | sed -n 's/^max=//p')
    case "$_max" in ''|*[!0-9]*) _max=0 ;; esac
    _arr=$(printf '%s\n' "$_out" | sed -n 's/^exclude=//p' | json_str_array)
    head_ok
    printf '{"exclude":%s,"max":%s}\n' "$_arr" "$_max"
}

# Запись списка исключений. Тело = по папке в строке (абсолютный путь внутри папки
# синхронизации или относительный); весь список валидирует обёртка (всё-или-ничего), CGI
# ничего не интерпретирует. Пустое тело очищает список.
do_set_exclude() {
    _out=$(read_body | yd set-exclude 2>&1); _rc=$?
    case "$_rc" in
        0) json_ok_msg "$_out" ;;
        2) json_error "400 Bad Request" "$_out" ;;
        *) json_error "500 Internal Server Error" "$_out" ;;
    esac
}

# Обзор папок для выбора исключения: подпапки <тело> (пусто = сама папка синхронизации).
# Выше папки синхронизации не выйти — это проверяет обёртка (физический путь, симлинки).
do_list_dirs() {
    _path=$(read_body | sed -n '1p')
    _out=$(yd list-dirs "$_path" 2>&1); _rc=$?
    case "$_rc" in
        0) ;;
        2) json_error "400 Bad Request" "$_out"; return ;;
        *) json_error "500 Internal Server Error" "$_out"; return ;;
    esac
    _cwd=$(printf '%s\n' "$_out" | sed -n 's/^cwd=//p')
    _dirs=$(printf '%s\n' "$_out" | sed -n 's/^sub=//p' | json_str_array)
    head_ok
    printf '{"cwd":"%s","dirs":%s}\n' "$(jesc "$_cwd")" "$_dirs"
}

# Запись config.cfg. Тело = 3 строки: dir, remote, clean_thumbs (любая может быть пустой
# — обёртка подставит дефолты remote=yandexdisk:/clean_thumbs=0 и провалидирует §3.4).
do_set_folder() {
    _body=$(read_body)
    _dir=$(printf '%s\n' "$_body" | sed -n '1p')
    _remote=$(printf '%s\n' "$_body" | sed -n '2p')
    _ct=$(printf '%s\n' "$_body" | sed -n '3p')
    _out=$(yd set-folder "$_dir" "$_remote" "$_ct" 2>&1); _rc=$?
    case "$_rc" in
        0) json_ok_msg "$_out" ;;
        2) json_error "400 Bad Request" "$_out" ;;
        *) json_error "500 Internal Server Error" "$_out" ;;
    esac
}

# Запись rclone.conf. Секрет стримится прямо в stdin set-token и НЕ оседает в переменной;
# в _out — только подтверждение/ошибка обёртки (она ГАРАНТИРОВАННО не печатает токен —
# инвариант CLAUDE.md, тесты T35/T36), поэтому surface этого вывода безопасен.
do_set_token() {
    _out=$(read_body | yd set-token 2>&1); _rc=$?
    case "$_rc" in
        0) json_ok_msg "$_out" ;;
        2) json_error "400 Bad Request" "$_out" ;;
        *) json_error "500 Internal Server Error" "$_out" ;;
    esac
}

# «Синхронизировать сейчас». Запускает тот же sync, что и Планировщик задач, но ОТВЯЗАННЫМ
# от HTTP-запроса процессом и отвечает СРАЗУ — НЕ дожидаясь конца bisync. Почему: полный
# bisync к Яндекс Диску (особенно первый --resync) легко дольше таймаута веб-стека DSM.
# Синхронный вызов (yd sync; ждём итог) отдавал не-JSON (страница таймаута) -> UI показывал
# «Некорректный ответ сервера», а synoscgi мог убить процесс-группу CGI по таймауту, оборвав
# сам прогон. Detach (setsid -> nohup -> подоболочка) с закрытым stdin и всем выводом в
# /dev/null: процесс НЕ держит pipe stdout CGI (иначе webman ждал бы EOF и таймаут вернулся
# бы) и переживает закрытие запроса — ровно как запуск из Планировщика задач. Зовём "$YD_BIN"
# напрямую (не функцию yd(): setsid/nohup исполняют внешнюю команду, не шелл-функцию). Итог UI
# узнаёт опросом status.cgi (sync.state обновляется в конце прогона); подробности — в rclone.log.
do_sync() {
    if command -v setsid >/dev/null 2>&1; then
        setsid "$YD_BIN" sync >/dev/null 2>&1 </dev/null &
    elif command -v nohup >/dev/null 2>&1; then
        nohup "$YD_BIN" sync >/dev/null 2>&1 </dev/null &
    else
        ( "$YD_BIN" sync >/dev/null 2>&1 </dev/null & ) &
    fi
    json_ok_msg "Синхронизация запущена"
}

# --- Роутинг -----------------------------------------------------------------
method="${REQUEST_METHOD:-GET}"
action=""
case "${QUERY_STRING:-}" in
    *action=*) action=$(printf '%s' "$QUERY_STRING" | sed -n 's/.*action=\([A-Za-z-]*\).*/\1/p') ;;
esac

case "$action" in
    get-config)
        [ "$method" = GET ] || { json_error "405 Method Not Allowed" "use GET"; exit 0; }
        do_get_config
        ;;
    get-exclude)
        [ "$method" = GET ] || { json_error "405 Method Not Allowed" "use GET"; exit 0; }
        do_get_exclude
        ;;
    check-folder|set-folder|set-token|set-exclude|list-dirs|sync)
        [ "$method" = POST ] || { json_error "405 Method Not Allowed" "use POST"; exit 0; }
        require_csrf || { json_error "403 Forbidden" "missing SynoToken (CSRF)"; exit 0; }
        case "$action" in
            check-folder) do_check_folder ;;
            set-folder)   do_set_folder ;;
            set-token)    do_set_token ;;
            set-exclude)  do_set_exclude ;;
            list-dirs)    do_list_dirs ;;
            sync)         do_sync ;;
        esac
        ;;
    *)
        json_error "400 Bad Request" "unknown or missing action"
        ;;
esac
exit 0
