#!/bin/sh
# check-ui-package.sh [package.tgz] — gate on the BUILT package.tgz (not on the sources).
#
# Why: DSM requests the UI entry as /webman/3rdparty/YandexDisk/<entry>.js. With a fixed
# name (main.js) the URL never changed across upgrades and every packaged file has mtime 1970
# (reproducible build), so browsers kept serving the OLD main.js from their heuristic HTTP
# cache after an upgrade — the new UI (exclusion folders) never appeared. build.sh therefore
# ships the entry as ui/main-<version>.js and rewrites ui/config to point at it; this gate
# proves the built archive really is wired that way:
#   - ui/main-<spk/INFO version>.js exists and is byte-identical to the source main.js;
#   - there is NO other ui/main*.js (in particular no plain ui/main.js);
#   - ui/config is valid JSON whose ONLY entry key is that file and which registers the app;
#   - UI_VERSION inside the packaged file equals the package version.
set -eu
cd "$(dirname "$0")/.."

fail() { echo "FAIL (ui-package): $*" >&2; exit 1; }

TGZ="${1:-spk/package.tgz}"
[ -f "$TGZ" ] || fail "нет $TGZ (сначала сборка: bash build.sh)"

VER=$(sed -n 's/^version="\(.*\)"/\1/p' spk/INFO | head -1)
[ -n "$VER" ] || fail "version отсутствует в spk/INFO"
APPNAME=$(sed -n 's/^dsmappname="\(.*\)"/\1/p' spk/INFO | head -1)
[ -n "$APPNAME" ] || fail "dsmappname отсутствует в spk/INFO"
JS="main-$VER.js"

LIST=$(tar -tzf "$TGZ") || fail "$TGZ не читается как tar.gz"

printf '%s\n' "$LIST" | grep -qx "./ui/$JS" \
    || fail "в $TGZ нет ui/$JS — интерфейс отгружается под неверным именем (кэш браузера снова станет проблемой)"

# Ровно один файл main*.js в ui/ — и это версионный. Обычный ui/main.js недопустим:
# DSM/браузер мог бы взять его вместо версионного.
JS_COUNT=$(printf '%s\n' "$LIST" | grep -cE '^\./ui/main[^/]*\.js$' || true)
[ "$JS_COUNT" = 1 ] || fail "в ui/ должен быть ровно один main*.js (версионный), найдено: $JS_COUNT"
if printf '%s\n' "$LIST" | grep -qx './ui/main.js'; then
    fail "в $TGZ остался ui/main.js без версии в имени"
fi

# Содержимое — ровно текущий исходник (переименование не должно менять байты).
tar -xzOf "$TGZ" "./ui/$JS" | cmp -s - spk/package/ui/main.js \
    || fail "ui/$JS в $TGZ не совпадает с spk/package/ui/main.js"

# ui/config: единственный ключ — версионный файл, приложение зарегистрировано.
tar -xzOf "$TGZ" ./ui/config | python3 -c '
import json, sys
js, appname = sys.argv[1], sys.argv[2]
try:
    d = json.load(sys.stdin)
except Exception as e:                       # noqa: BLE001 — любой сбой парсинга = провал
    print("  ui/config в пакете не парсится как JSON: %s" % e); sys.exit(1)
if list(d.keys()) != [js]:
    print("  ui/config: ключи %r, ожидался ровно [%r]" % (list(d.keys()), js)); sys.exit(1)
app = d[js].get(appname)
if not isinstance(app, dict) or app.get("type") != "app" or app.get("appWindow") != appname:
    print("  ui/config: приложение %s не зарегистрировано как type=app/appWindow" % appname); sys.exit(1)
' "$JS" "$APPNAME" || fail "ui/config в $TGZ не ведёт на ui/$JS (детали выше)"

# UI_VERSION в отгружаемом файле = версия пакета (ложная плашка «устарел» невозможна).
tar -xzOf "$TGZ" "./ui/$JS" | grep -q "const UI_VERSION = \"$VER\";" \
    || fail "UI_VERSION в ui/$JS не равна $VER"

echo "  ok (ui-pkg) $TGZ: ui/$JS (= main.js), ui/config -> $JS, единственный main*.js"
