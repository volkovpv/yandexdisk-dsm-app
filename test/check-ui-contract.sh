#!/bin/sh
# test/check-ui-contract.sh — off-NAS guard that the package ships the CORRECT,
# CURRENT DSM UI.
#
# Why this exists: build.sh statically validates every SHELL script but nothing
# validated the UI itself (main.js / config / style.css). So a stale or broken
# main.js — e.g. an old cached build, a bad merge, or a half-finished rewrite —
# would sail through every gate green and only surface on the NAS. This check
# makes "the new dashboard UI is what actually goes into the .spk" mechanical and
# deterministic (sh + python3 only; no node/jsdom, see NOTE).
#
# It asserts the STRUCTURAL contract that distinguishes the shipped UI:
#   - app registration agrees across spk/INFO <-> ui/config <-> main.js;
#   - the new dashboard markers are present and the OLD tabbed-UI markers ABSENT
#     (so an accidentally re-shipped pre-2.0 main.js fails the gate);
#   - every CGI main.js calls is actually packaged as a #!/bin/sh script;
#   - the canon "tab key = CGI name" endpoints (status/log/sync_log + settings)
#     exist; style.css carries the new classes.
#
# NOTE (DSM cache): a CORRECT main.js can still look "not updated" after an in-place
# package upgrade, because the browser caches /webman/3rdparty/<pkg>/<entry>.js and
# every packaged file has mtime 1970 (heuristic freshness = years). Since 2.1.2 the
# defence is structural: build.sh ships the entry as ui/main-<version>.js (a URL the
# cache has never seen) and test/check-ui-package.sh gates the BUILT package.tgz.
# This gate proves the other half: the sources we ship are the right UI (and carry the
# cache countermeasures, see check 10). Real HTTP-cache behaviour is NAS-only.
#
# shellcheck shell=sh
set -eu
cd "$(dirname "$0")/.."

fail() { echo "FAIL(ui-contract): $*" >&2; exit 1; }

UIDIR="spk/package/ui"
MAIN="$UIDIR/main.js"
CONF="$UIDIR/config"
CSS="$UIDIR/style.css"

[ -f "$MAIN" ] || fail "нет $MAIN"
[ -f "$CONF" ] || fail "нет $CONF"
[ -f "$CSS" ]  || fail "нет $CSS"

# The DSM app-instance class is the canon UI contract; spk/INFO is its one source.
APPNAME=$(sed -n 's/^dsmappname="\(.*\)"/\1/p' spk/INFO)
[ -n "$APPNAME" ] || fail "dsmappname отсутствует в spk/INFO"

# 1) ui/config — валидный JSON и регистрирует приложение (config <-> INFO).
python3 - "$APPNAME" "$CONF" <<'PY' || fail "ui/config не регистрирует приложение (детали выше)"
import json, sys
appname, path = sys.argv[1], sys.argv[2]
try:
    d = json.load(open(path))
except Exception as e:                       # noqa: BLE001 — любой сбой парсинга = провал
    print("  ui/config не парсится как JSON: %s" % e); sys.exit(1)
if "main.js" not in d:
    print('  ui/config: нет ключа "main.js"'); sys.exit(1)
inner = d["main.js"]
if appname not in inner:
    print("  ui/config: приложение %s не зарегистрировано" % appname); sys.exit(1)
app = inner[appname]
if app.get("type") != "app":
    print('  ui/config: type=%r, ожидался "app"' % app.get("type")); sys.exit(1)
if app.get("appWindow") != appname:
    print("  ui/config: appWindow=%r != %s" % (app.get("appWindow"), appname)); sys.exit(1)
PY

# 2) main.js определяет тот же класс приложения, что зарегистрирован в config/INFO.
grep -Fq "$APPNAME" "$MAIN" || fail "main.js не определяет $APPNAME"

# 3) Это НОВЫЙ дашборд, а не старый вкладочный UI. Маркеры подобраны так, чтобы
#    случайно отгруженный pre-2.0 main.js провалил гейт (ровно инцидент 2.0.0).
grep -q 'yd-app'       "$MAIN" || fail "нет корня нового UI (yd-app) — похоже, отгружается старый/чужой main.js"
grep -q 'v-app-window' "$MAIN" || fail "нет SUI-окна v-app-window (контракт окна DSM)"
for old in top-buttons tab-caption; do
    if grep -q "$old" "$MAIN"; then
        fail "в main.js найден маркер СТАРОГО UI ($old) — отгружается устаревший интерфейс"
    fi
done

# 4) Контракт данных нового UI: настройка идёт через settings.cgi / get-config.
grep -q 'settings\.cgi' "$MAIN" || fail "main.js не обращается к settings.cgi (нет нового потока настройки)"
grep -q 'get-config'    "$MAIN" || fail "main.js не использует действие get-config (преднаполнение формы)"

# 5) Каждый ПАКЕТНЫЙ CGI, который зовёт main.js, реально лежит в пакете и является
#    sh-скриптом. ИСКЛЮЧАЕМ системные эндпоинты DSM (вид /webman/<name>.cgi, напр.
#    login.cgi — источник SynoToken для CSRF): это платформенные URL, их в пакете НЕТ и
#    быть не должно. Различаем по форме ссылки: пакетные CGI зовутся по голому имени (через
#    BASE = /webman/3rdparty/<pkg>/scripts/), системные — полным путём /webman/<name>.cgi.
SYS_CGIS=$(grep -oE '/webman/[a-z_]+\.cgi' "$MAIN" | sed 's#.*/##' | sort -u)
CGIS=$(grep -oE '[a-z_]+\.cgi' "$MAIN" | sort -u)
[ -n "$CGIS" ] || fail "main.js не ссылается ни на один CGI (подозрительно)"
for cgi in $CGIS; do
    case " $SYS_CGIS " in *" $cgi "*) continue ;; esac   # системный эндпоинт DSM — не пакетный CGI
    f="$UIDIR/scripts/$cgi"
    [ -f "$f" ] || fail "main.js зовёт $cgi, но $f отсутствует в пакете"
    head -1 "$f" | grep -q '^#!/bin/sh' || fail "$f не является #!/bin/sh-скриптом"
done

# 6) Канон «ключ вкладки = имя CGI»: status/log/sync_log + новый settings обязаны быть.
for cgi in status.cgi log.cgi sync_log.cgi settings.cgi; do
    [ -f "$UIDIR/scripts/$cgi" ] || fail "канонический CGI $cgi отсутствует"
done

# 7) style.css — новый (классы дашборда), не устаревший.
grep -q 'yd-app' "$CSS" || fail "style.css без классов нового UI (yd-app) — устаревшие стили"

# 8) settings.cgi исполняется как САМ пользователь пакета (conf/privilege: run-as: package),
#    поэтому privilege-drop через sudo не нужен и ЛОМАЕТСЯ в synoscgi (sc-yandexdisk не может
#    беспарольно sudo) — это был HTTP 500 на вкладке настроек 2.0.x. В КОДЕ settings.cgi (без
#    строк-комментариев) не должно быть вызова sudo: вся работа с конфигом идёт напрямую.
if grep -vE '^[[:space:]]*#' "$UIDIR/scripts/settings.cgi" | grep -q 'sudo'; then
    fail "settings.cgi вызывает sudo — CGI пакета исполняется как sc-yandexdisk (run-as: package); privilege-drop зависает в synoscgi (HTTP 500). Все операции с конфигом должны быть прямыми"
fi

# 9) «Папки для исключения из синхронизации»: UI зовёт три действия, и каждое
#    маршрутизируется settings.cgi; защита от случайных правок на месте — удаление пункта
#    (askDelRow/confirmDel) и итоговое подтверждение сохранения (confirmBox 'save').
#    Инвариант безопасности: запись списка (set-exclude) — РОВНО ОДИН вызов в main.js, в
#    doSave(); doSave() достижим только из save() (после confirmBox) или confirmOk().
for act in get-exclude set-exclude list-dirs; do
    grep -q "\"$act\"" "$MAIN" || fail "main.js не использует действие $act (список исключений)"
    grep -q "$act" "$UIDIR/scripts/settings.cgi" || fail "settings.cgi не маршрутизирует действие $act"
done
for marker in askDelRow confirmDel 'kind: "save"' confirmOk requestClose; do
    grep -qF "$marker" "$MAIN" || fail "main.js: нет защиты от случайных правок списка исключений (нет '$marker')"
done
n_write=$(grep -c 'settingsPost("set-exclude"' "$MAIN" || true)
[ "$n_write" = 1 ] || fail "main.js пишет список исключений из $n_write мест (ожидалось ровно 1 — doSave за подтверждением)"
awk '/async doSave\(/{f=1} f&&/settingsPost\("set-exclude"/{ok=1} /^      copySyncCmd\(/{f=0} END{exit ok?0:1}' "$MAIN" \
    || fail "запись set-exclude должна быть внутри doSave() (после итогового подтверждения)"
for cls in yd-excl-row yd-excl-confirm yd-picker-list yd-confirm-list; do
    grep -q "$cls" "$CSS" || fail "style.css без класса $cls (список исключений)"
done
grep -qE 'yd-overlay\.top' "$CSS" || fail "style.css: нет .yd-overlay.top — окна обзора/подтверждения окажутся ПОД диалогом"

# 10) Кэш main.js (виден старый UI после обновления): mtime в пакете = 1970, так что браузер может
#     не перепроверять файл годами. Защита двойная. (а) Адрес меняется с версией: build.sh кладёт
#     интерфейс как ui/main-<версия>.js (это стережёт test/check-ui-package.sh по СОБРАННОМУ
#     пакету), а main.js подключает style.css с ?v=<версия> (ensureFreshStyles). (б) Страховка: UI
#     сам замечает расхождение с установленной версией (get-config.version) и предлагает
#     принудительно перекачать файлы. Статически стережём, что обе цепочки на месте: константа
#     версии, сравнение, плашка, кнопка с cache:"reload", поле version в settings.cgi,
#     версионный адрес стилей и версионное имя в списке перекачки. (Поведение в браузере с
#     реальным HTTP-кэшем DSM оффлайн не проверяется — только на NAS.)
for marker in 'const UI_VERSION' 'uiStale()' 'this.config.version !== UI_VERSION' 'refreshUi' 'cache: "reload"' 'class="yd-stale"' 'yd-sb-ver' 'ensureFreshStyles' 'style.css?v=' 'data-yd-css' '"main-" + UI_VERSION + ".js"'; do
    grep -qF "$marker" "$MAIN" || fail "main.js: нет защиты от кэшированного старого интерфейса (нет '$marker')"
done
grep -qF 'version: cfg.version' "$MAIN" || fail "main.js не читает version из get-config"
grep -qF '"version":"%s"' "$UIDIR/scripts/settings.cgi" || fail "settings.cgi get-config не отдаёт version установленного пакета"
for cls in yd-stale yd-sb-ver; do
    grep -q "$cls" "$CSS" || fail "style.css без класса $cls (плашка «устаревший интерфейс»)"
done

echo "  ok (ui)   $APPNAME зарегистрирован; новый дашборд (yd-app), без старых вкладок; CGI: $(echo "$CGIS" | tr '\n' ' ')"
