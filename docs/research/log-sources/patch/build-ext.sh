#!/bin/sh
# build-ext.sh — прототип расширенного движка для опытов задачи 1 (docs/task-log.md).
#
# rclone v1.74.3 (фиксированный коммит) + rclone-v1.74.3-ydevents.patch, Go 1.26.4 (той же версией
# собран официальный бинарник), флаги как в bin/cross-compile.go rclone: CGO_ENABLED=0, -trimpath,
# -ldflags "-s -X fs.Version=…". Собирает для сравнения и штатный вариант из тех же исходников.
# Результат — только в кэше ($YD_LAB_CACHE, по умолчанию /tmp/yd-log-lab-cache); в пакет и в git
# бинарники не попадают. Сводка размеров и SHA-256 пишется в $YD_LAB_CACHE/ext-build.json.
#
# Требуется: sh, curl, tar, git, sha256sum, сеть при первом запуске (Go, исходники, модули).
set -eu

CACHE="${YD_LAB_CACHE:-/tmp/yd-log-lab-cache}"
HERE=$(cd "$(dirname "$0")" && pwd)
PATCH="$HERE/rclone-v1.74.3-ydevents.patch"
GO_VER="go1.26.4"
GO_SHA="1153d3d50e0ac764b447adfe05c2bcf08e889d42a02e0fe0259bd47f6733ad7f"
RCLONE_TAG="v1.74.3"
RCLONE_COMMIT="37e4117f48bdef0fa1ba27f6467d7a891b0b55ba"

mkdir -p "$CACHE"
cd "$CACHE"

# --- Go toolchain (проверка SHA-256 архива) -------------------------------------------------
if [ ! -x "$CACHE/$GO_VER/go/bin/go" ]; then
    curl -sSfL -o "$GO_VER.linux-amd64.tar.gz" "https://go.dev/dl/$GO_VER.linux-amd64.tar.gz"
    echo "$GO_SHA  $GO_VER.linux-amd64.tar.gz" | sha256sum -c -
    rm -rf "$GO_VER" && mkdir "$GO_VER" && tar -C "$GO_VER" -xzf "$GO_VER.linux-amd64.tar.gz"
fi
export GOROOT="$CACHE/$GO_VER/go" GOPATH="$CACHE/gopath" GOMODCACHE="$CACHE/gopath/pkg/mod" \
       GOCACHE="$CACHE/gocache" GOTOOLCHAIN=local GOFLAGS=-mod=readonly CGO_ENABLED=0
GO="$GOROOT/bin/go"

# --- Исходники rclone: тег должен указывать на ожидаемый коммит ------------------------------
if [ ! -d rclone-src/.git ]; then
    git -c advice.detachedHead=false clone -q --depth 1 --branch "$RCLONE_TAG" https://github.com/rclone/rclone.git rclone-src
fi
[ "$(git -C rclone-src rev-parse HEAD)" = "$RCLONE_COMMIT" ] \
    || { echo "rclone-src HEAD is not $RCLONE_COMMIT" >&2; exit 1; }

# Чистые копии дерева: штатное и с патчем (рабочее дерево rclone-src не меняется).
rm -rf build-stock build-ext
mkdir build-stock build-ext
git -C rclone-src archive "$RCLONE_COMMIT" | tar -x -C build-stock
git -C rclone-src archive "$RCLONE_COMMIT" | tar -x -C build-ext
(cd build-ext && git apply --whitespace=nowarn "$PATCH")
(cd build-stock && "$GO" mod download)   # go.sum фиксирует все зависимости

build() { # <src> <goarch> <version> <out>
    (cd "$1" && GOOS=linux GOARCH="$2" "$GO" build -trimpath -buildvcs=false \
        -ldflags "-s -X github.com/rclone/rclone/fs.Version=$3" -o "$4" .)
}
build build-stock amd64 "$RCLONE_TAG" "$CACHE/rclone-src-stock-amd64"
build build-ext amd64 "$RCLONE_TAG-ydevents" "$CACHE/rclone-ext-amd64"
build build-stock arm64 "$RCLONE_TAG" "$CACHE/rclone-src-stock-arm64"
build build-ext arm64 "$RCLONE_TAG-ydevents" "$CACHE/rclone-ext-arm64"
# Оценка «веса» будущего модуля журнала (JSON, CSV, flock, fsync, часовые пояса) без логики.
for a in amd64 arm64; do
    (cd "$HERE/module-probe" && GOOS=linux GOARCH="$a" "$GO" build -trimpath -buildvcs=false \
        -ldflags "-s -w" -o "$CACHE/module-probe-$a" .)
done
# Воспроизводимость: повторная сборка с пустым кэшем компиляции даёт тот же файл.
GOCACHE="$CACHE/gocache-2" build build-ext arm64 "$RCLONE_TAG-ydevents" "$CACHE/rclone-ext-arm64.rebuild"

sz() { wc -c < "$1" | tr -d ' '; }
sh256() { sha256sum "$1" | cut -d' ' -f1; }
{
    printf '{\n'
    printf '  "go": "%s",\n  "rclone_commit": "%s",\n  "patch_sha256": "%s",\n' "$GO_VER" "$RCLONE_COMMIT" "$(sh256 "$PATCH")"
    printf '  "patch_lines_added": %s,\n' "$(grep -c '^+[^+]' "$PATCH")"
    for b in rclone-src-stock-amd64 rclone-ext-amd64 rclone-src-stock-arm64 rclone-ext-arm64 module-probe-amd64 module-probe-arm64; do
        printf '  "%s": {"bytes": %s, "sha256": "%s"},\n' "$b" "$(sz "$CACHE/$b")" "$(sh256 "$CACHE/$b")"
    done
    if [ "$(sh256 "$CACHE/rclone-ext-arm64")" = "$(sh256 "$CACHE/rclone-ext-arm64.rebuild")" ]; then
        printf '  "rebuild_identical": true\n'
    else
        printf '  "rebuild_identical": false\n'
    fi
    printf '}\n'
} > "$CACHE/ext-build.json"
rm -f "$CACHE/rclone-ext-arm64.rebuild"
cat "$CACHE/ext-build.json"
