#!/bin/sh
# common.sh — shared paths and helpers for the Yandex Disk (ARM) package.
#
# SOURCED (not executed) by the yandex-disk wrapper, start-stop-status and
# yandex-logger so the package paths, the config.cfg parser and the log helpers
# live in ONE place instead of being copy-pasted across scripts. All paths honour
# YD_* env overrides (used by the off-NAS tests and manual runs).
#
# shellcheck shell=sh
# shellcheck disable=SC2034  # these vars are consumed by the scripts that source this lib

PKG_DIR="${YD_PKG_DIR:-/var/packages/YandexDisk}"
HOME_DIR="${YD_HOME:-$PKG_DIR/home}"
VAR_DIR="${YD_VAR:-$PKG_DIR/var}"
CONF_DIR="$HOME_DIR/.config/yandex-disk"
CONFIG_FILE="$CONF_DIR/config.cfg"
RCLONE_CONF="${YD_RCLONE_CONF:-$HOME_DIR/.config/rclone/rclone.conf}"
STATE_FILE="$VAR_DIR/sync.state"
LOG_DIR="$VAR_DIR/logs"
RCLONE_LOG="$LOG_DIR/rclone.log"               # real rclone bisync output (diagnosis)
HISTORY_LOG="$LOG_DIR/status_history.log"      # status history shown in the UI "История" tab
RESYNC_MARK="$VAR_DIR/.bisync_resynced"
RCLONE_VER_CACHE="$VAR_DIR/rclone.version"     # cached `rclone version` (avoid per-status spawn)
SYNC_LOCK="$VAR_DIR/sync.lock"
EXCLUDE_FILE="$CONF_DIR/exclude.list"        # folders excluded from sync (relative to dir), one per line
EXCLUDE_APPLIED="$VAR_DIR/exclude.applied"    # exclusion signature of the last (re)baseline
SYNC_ABORT="$VAR_DIR/sync.abort"              # flag: set-exclude asked the RUNNING sync to stop
EXCLUDE_MAX="${YD_EXCLUDE_MAX:-200}"           # sanity cap on the number of excluded folders
NL=$(printf '\nx'); NL="${NL%x}"                # a literal newline (for IFS / joins)

# Rotate a log to "<log>.1" once it grows past this size (one backup; ~2x cap).
LOG_MAX_BYTES="${YD_LOG_MAX_BYTES:-1048576}"

_now() { date "+%d.%m.%Y - %H:%M:%S"; }

# Read a key from config.cfg (tolerates inline "# comments" and surrounding spaces).
cfg() {
    [ -f "$CONFIG_FILE" ] || return 0
    grep -Ei "^[[:space:]]*$1[[:space:]]*=" "$CONFIG_FILE" 2>/dev/null | head -1 \
        | cut -d'=' -f2- \
        | sed -e 's/[[:space:]]\{1,\}#.*$//' -e 's/^[[:space:]]*//' -e 's/[[:space:]]*$//' \
        | tr -d '"'
}

# Rotate $1 to "$1.1" once it exceeds LOG_MAX_BYTES. Keeps a single backup so the
# (future) rclone.log and the status history can't grow without bound on the 1 GB DS124.
rotate_log() {
    [ -f "$1" ] || return 0
    _sz=$(wc -c < "$1" 2>/dev/null | tr -d ' ')
    case "$_sz" in ''|*[!0-9]*) return 0 ;; esac
    [ "$_sz" -gt "$LOG_MAX_BYTES" ] && mv -f "$1" "$1.1" 2>/dev/null
    return 0
}

# One-line human summary of sync.state. Single source of truth for the wrapper's
# `status` output and the logger's history, so the format isn't duplicated.
sync_state_line() {
    if [ -f "$STATE_FILE" ]; then
        _st=$(cut -d'|' -f1 "$STATE_FILE" 2>/dev/null)
        _ts=$(cut -d'|' -f2 "$STATE_FILE" 2>/dev/null)
        _rs=$(cut -d'|' -f3 "$STATE_FILE" 2>/dev/null)
        _sent=$(cut -d'|' -f4 "$STATE_FILE" 2>/dev/null)
        _recv=$(cut -d'|' -f5 "$STATE_FILE" 2>/dev/null)
        _mod=$(cut -d'|' -f6 "$STATE_FILE" 2>/dev/null)
        _del=$(cut -d'|' -f7 "$STATE_FILE" 2>/dev/null)
        printf 'Последняя синхронизация: %s (%s/%s)' "${_ts:--}" "${_st:-?}" "${_rs:--}"
        # Old 3-field state files have no counts -> print only the first line
        # (full backward compatibility).
        if [ -n "$_sent$_recv$_mod$_del" ]; then
            printf '\n  Файлы — NAS → Yandex Disk (отправлено): %s; Yandex Disk → NAS (получено): %s; изменено: %s; удалено: %s' \
                "${_sent:-0}" "${_recv:-0}" "${_mod:-0}" "${_del:-0}"
        fi
    else
        printf 'Последняя синхронизация: ещё не выполнялась'
    fi
}

# --- UI config helpers (Phase 1: set-folder/set-token/get-config/check-folder) ---
# The four wrapper subcommands that let the DSM UI configure the package WITHOUT SSH
# delegate ALL validation and writing here, so the rules and the atomic writer live in
# ONE place (canon: shared logic only in common.sh). Secret-safe by construction:
# nothing below ever echoes a token value.

# validate_dir <dir> — SYNTACTIC check of a local sync folder (existence/writability is
# check-folder's job, NOT this). Rejects values that config.cfg's cfg() parser can't
# round-trip and that would silently corrupt the stored path: a non-absolute path, an
# embedded newline, a double quote (cfg() does `tr -d '"'`) or whitespace+'#' (cfg()
# strips an inline comment). Spaces and non-ASCII (Cyrillic folder names) are allowed.
validate_dir() {
    _d="${1:-}"
    case "$_d" in
        /*) ;;
        *) return 1 ;;
    esac
    [ "$(printf '%s' "$_d" | wc -l | tr -d ' ')" -eq 0 ] || return 1
    case "$(printf '%s' "$_d" | tr '\t' ' ')" in
        *'"'* | *' #'*) return 1 ;;
    esac
    return 0
}

# validate_remote <remote> — rclone remote spec: NAME: or NAME:/subpath, NAME being
# rclone's remote-name charset [A-Za-z0-9_-]. Default is 'yandexdisk:' (canon name).
# Returns grep's status (0 = valid). A subpath must be slash-prefixed (plan §3.4).
validate_remote() {
    printf '%s' "${1:-}" | LC_ALL=C grep -qE '^[A-Za-z0-9_-]+:(/.*)?$'
}

# validate_token <json> — structural check that the value is an rclone OAuth token JSON:
# brace-wrapped and carrying a non-empty "access_token". Not a full JSON parser (no
# jq/python is guaranteed on the NAS), but enough to reject non-token pastes. The value
# is matched via a pipe (stdin), never placed in any argv, and never echoed.
validate_token() {
    case "${1:-}" in
        '{'*'}') ;;
        *) return 1 ;;
    esac
    printf '%s' "$1" | LC_ALL=C grep -qE '"access_token"[[:space:]]*:[[:space:]]*"[^"]+"'
}

# is_token_configured — true iff rclone.conf carries the 'yandexdisk' remote section
# (exactly what set-token writes). Lets get-config report "connected" to the UI WITHOUT
# ever reading the secret value (plan §3.5).
is_token_configured() {
    [ -f "$RCLONE_CONF" ] && grep -q '^\[yandexdisk\]' "$RCLONE_CONF" 2>/dev/null
}

# pkg_version — the INSTALLED package version (spk/INFO `version="X.Y.Z"`, which DSM keeps at
# $PKG_DIR/INFO), or empty when INFO is absent/unreadable. get-config hands it to the UI so a
# cached, older main.js can notice it is stale (the resource URL does not change on upgrade;
# the shipped files carry a 1970 mtime, so browsers may never revalidate them).
pkg_version() {
    sed -n 's/^version="\(.*\)"[[:space:]]*$/\1/p' "$PKG_DIR/INFO" 2>/dev/null | head -n 1
}

# write_cfg_atomic <dst> <mode> — replace <dst> with stdin, ATOMICALLY (temp in the same
# dir + mv) at <mode>. The temp is created under `umask 077` so a secret (rclone.conf,
# 0600) is never world-readable for even a moment, and stderr is silenced so a failed
# write can't leak a path/error to the UI. Returns non-zero if the content can't be
# written (e.g. the parent dir can't be created).
write_cfg_atomic() {
    _wd=$(dirname "$1")
    mkdir -p "$_wd" 2>/dev/null
    _wtmp="$_wd/.yd-write.$$"
    ( umask 077; cat > "$_wtmp" ) 2>/dev/null || { rm -f "$_wtmp" 2>/dev/null; return 1; }
    chmod "$2" "$_wtmp" 2>/dev/null
    mv -f "$_wtmp" "$1"
}

# --- Sync exclusions (folders the user EXCLUDES from sync) -------------------
# The list lives in its own file, $EXCLUDE_FILE (one path per line, stored RELATIVE to the
# sync folder = config.cfg's dir). It is NOT a config.cfg key: `set-folder` rewrites
# config.cfg wholesale and would drop it, and cfg() only parses one scalar per key. Every
# entry is validated/normalized HERE (single source of truth); neither the CGI nor the UI
# ever builds an rclone filter. A folder that is listed stops syncing (and, if it was
# synced before, stops being synced) — its files stay untouched on both sides.

# rel_path_under <syncdir> <path> — print <path> as a normalized path RELATIVE to
# <syncdir>. Accepts an absolute path under <syncdir> or an already-relative one; collapses
# "//", "./" and a trailing "/". rc 1 (nothing printed) for an unknown/"/" syncdir, a
# newline or CR, a ".." component, or an absolute path OUTSIDE <syncdir>. The sync folder
# itself yields "" with rc 0 (list-dirs wants the root; set-exclude rejects it).
rel_path_under() {
    _rd="${1:-}"; _rd="${_rd%/}"; _rp="${2:-}"
    [ -n "$_rd" ] || return 1
    [ "$(printf '%s' "$_rp" | wc -l | tr -d ' ')" -eq 0 ] || return 1
    case "$_rp" in *"$(printf '\r')"*) return 1 ;; esac
    case "$_rp" in
        "$_rd") _rp="" ;;
        "$_rd"/*) _rp="${_rp#"$_rd"/}" ;;
        /*) return 1 ;;
    esac
    _rn=""; _oifs=$IFS; IFS=/; set -f
    for _c in $_rp; do
        case "$_c" in
            ''|.) continue ;;
            ..) IFS=$_oifs; set +f; return 1 ;;
        esac
        _rn="${_rn:+$_rn/}$_c"
    done
    IFS=$_oifs; set +f
    printf '%s' "$_rn"
}

# glob_escape <text> — backslash-escape rclone filter metacharacters (* ? [ ] { } \) so a
# folder such as "Photos [2020]" is matched literally by --exclude (verified on rclone).
glob_escape() { printf '%s' "${1:-}" | sed -e 's/[][\*?{}]/\\&/g'; }

# exclude_normalize_stdin <syncdir> — read candidate entries from stdin, one per line
# (absolute under <syncdir>, or relative), and print the validated, normalized,
# de-duplicated RELATIVE list. Blank lines are skipped. rc 1 + a message on stderr for the
# first bad entry, for the sync folder itself, or for more than EXCLUDE_MAX entries. The
# caller writes ONLY on rc 0 => a half-valid list can never reach exclude.list.
exclude_normalize_stdin() {
    _acc=""
    while IFS= read -r _l || [ -n "$_l" ]; do
        [ -n "$_l" ] || continue
        _r=$(rel_path_under "${1:-}" "$_l") \
            || { echo "Error: not a valid folder inside the sync folder: $_l" >&2; return 1; }
        [ -n "$_r" ] \
            || { echo "Error: the sync folder itself cannot be excluded" >&2; return 1; }
        _acc="${_acc:+$_acc$NL}$_r"
    done
    [ -n "$_acc" ] || return 0
    _acc=$(printf '%s\n' "$_acc" | awk '!seen[$0]++')
    [ "$(printf '%s\n' "$_acc" | wc -l | tr -d ' ')" -le "$EXCLUDE_MAX" ] \
        || { echo "Error: too many excluded folders (max $EXCLUDE_MAX)" >&2; return 1; }
    printf '%s\n' "$_acc"
}

# exclude_flag_lines <syncdir> — the saved exclusions as rclone argv, ONE TOKEN PER LINE:
# `--exclude` / `/<escaped relative path>/**` pairs. The wrapper splits them with
# IFS=newline (set -f), so spaces/metacharacters in a folder name stay inside ONE argv
# word. Invalid hand-edited lines are skipped (an unmatchable "../x" excludes nothing).
exclude_flag_lines() {
    [ -f "$EXCLUDE_FILE" ] || return 0
    cat "$EXCLUDE_FILE" 2>/dev/null | while IFS= read -r _xl || [ -n "$_xl" ]; do
        _xr=$(rel_path_under "${1:-}" "$_xl") || continue
        [ -n "$_xr" ] || continue
        printf '%s\n%s\n' '--exclude' "/$(glob_escape "$_xr")/**"
    done
}

# exclude_signature <syncdir> — order-independent fingerprint of the EFFECTIVE exclusions
# (the patterns only, sorted). run_bisync compares it with $EXCLUDE_APPLIED to know when
# the list changed and the next run must re-baseline with --resync.
exclude_signature() {
    exclude_flag_lines "${1:-}" | grep -vx -e '--exclude' | LC_ALL=C sort -u
}

# --- Stopping a RUNNING sync when the exclusion list changes ----------------
# `rclone bisync` reads its filters ONCE, at start. A run that is already going keeps
# uploading a folder that was excluded (and re-creates one the user just deleted on the
# Disk) until it ends - for a big library that is hours. So set-exclude asks the running
# sync to stop; the next run sees the changed list and re-baselines with --resync.

# sync_rclone_pids — PIDs (one per line) of THIS package's running `rclone bisync`: the
# processes whose argv carries the exact words `bisync` and `--log-file <RCLONE_LOG>`
# (our log path is unique to the wrapper). Position-independent on purpose: the argv is
# `rclone bisync ...` on the NAS but `qemu rclone bisync ...` or `sh fake-rclone bisync ...`
# elsewhere. Whole-word match only (arguments split on NL), never a substring.
sync_rclone_pids() {
    for _sp in /proc/[0-9]*; do
        _sa="$NL$(tr '\0' '\n' 2>/dev/null < "$_sp/cmdline")$NL"   # 2>/dev/null FIRST: a process that exited meanwhile must not print
        case "$_sa" in *"${NL}bisync${NL}"*) ;; *) continue ;; esac
        case "$_sa" in *"${NL}--log-file${NL}${RCLONE_LOG}${NL}"*) printf '%s\n' "${_sp#/proc/}" ;; esac
    done
}

# stop_running_sync — rc 0: a sync is running; it was flagged (SYNC_ABORT, so the wrapper
# reports the interrupted run as a stop, not a failure) and sent ONE SIGTERM. rclone then
# wraps up (finishes the current transfers, at most ~30 s), releases its bisync lock and
# exits. Never signal twice / SIGKILL: an un-graceful exit leaves a bisync lock that blocks
# every run for 15 minutes. rc 1: nothing is running (and no flag is left behind).
stop_running_sync() {
    _sr=$(sync_rclone_pids)
    [ -n "$_sr" ] || return 1
    mkdir -p "$VAR_DIR" 2>/dev/null
    { true > "$SYNC_ABORT"; } 2>/dev/null
    for _sp in $_sr; do kill -TERM "$_sp" 2>/dev/null; done
    return 0
}
