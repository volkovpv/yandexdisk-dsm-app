#!/usr/bin/env python3
"""Прототип безопасного сборщика событий одной попытки rclone bisync (задача 1, docs/task-log.md).

Запускается обёрткой вместо rclone (RCLONE=<этот файл>). Для подкоманд, кроме bisync, просто
передаёт управление настоящему rclone. Для bisync:
  * в режиме LAB_MODE=current только добавляет --ca-cert стенда и ничего не меняет — так
    фиксируется поведение текущей версии пакета (rclone.log, sync.state);
  * в режиме LAB_MODE=collect снимает пару --log-file/--log-format, добавляет --use-json-log
    --color NEVER, читает stderr движка и, если есть, отдельный канал событий (fd 3 расширенной
    сборки) и пишет только нормализованные события контракта v1 в LAB_EVENTS. Сырой поток не
    сохраняется даже временно: каждая строка разбирается в памяти и отбрасывается.

Это эталон логики для будущего модуля пакета, а не сам модуль: на DSM нет Python. Правила
нормализации и коды ошибок совпадают с README.md (раздел «Контракт события v1»).
"""
import json
import os
import re
import subprocess
import sys
import threading
import time

SCHEMA_VERSION = 1
MAX_LINE = 64 * 1024
ANSI = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")

HOST_ROLES = [
    (re.compile(r"^cloud-api\.yandex\.(com|ru|net)$"), "api"),
    (re.compile(r"^oauth\.yandex\.(com|ru)$"), "oauth"),
    (re.compile(r"^uploader[0-9a-z]*\.disk\.yandex\.(net|ru|com)$"), "upload"),
    (re.compile(r"^downloader[0-9a-z]*\.disk\.yandex\.(net|ru|com)$"), "download"),
]
API_ENDPOINTS = {"/v1/disk/resources": "resources", "/v1/disk/resources/upload": "resources/upload",
                 "/v1/disk/resources/download": "resources/download", "/v1/disk": "disk",
                 "/v1/disk/": "disk", "/token": "token"}
URL_RE = re.compile(r'\b(Get|Put|Post|Patch|Delete|Head) "(https?)://([^/"?:]+)(?::\d+)?([^"?]*)(?:\?[^"]*)?"')
API_ERR_RE = re.compile(r"\[(\d{3}) - ([A-Za-z]{1,64})\]")
OAUTH_ERR_RE = re.compile(r"couldn't fetch token: ([a-z_]{1,40})\b")
RETRY_RE = re.compile(r"(?:Retry|retry) (\d+)/(\d+)")
SLEEP_RE = re.compile(r"sleep to ([0-9.]+)(ms|s|µs)")
CHECK_SUM_RE = re.compile(r"^(\d+) (files missing|differences found|errors while checking|matching files)")

# Порядок важен: первое совпадение задаёт код. Только факты, без копирования текста.
ERROR_RULES = [
    ("auth.no_refresh_token", re.compile(r"unable to get RefreshToken")),
    ("auth.token_unreadable", re.compile(r"couldn't read OAuth token")),
    ("proxy.dns", re.compile(r"proxyconnect tcp: .*(no such host|server misbehaving)")),
    ("proxy.refused", re.compile(r"proxyconnect tcp: .*connection refused")),
    ("proxy.timeout", re.compile(r"proxyconnect tcp: .*(i/o timeout|deadline exceeded)")),
    ("proxy.reset", re.compile(r"proxyconnect tcp: .*(reset by peer|EOF)")),
    ("proxy.rejected", re.compile(r'"https?://[^"]+": Forbidden\b')),
    ("proxy.auth_required", re.compile(r'"https?://[^"]+": Proxy Authentication Required\b')),
    ("proxy.bad_gateway", re.compile(r'"https?://[^"]+": Bad Gateway\b')),
    ("tls.unknown_authority", re.compile(r"x509: certificate signed by unknown authority")),
    ("tls.expired_or_not_yet_valid", re.compile(r"x509: certificate has expired or is not yet valid")),
    ("tls.hostname_mismatch", re.compile(r"x509: certificate is valid for")),
    ("tls.handshake", re.compile(r"\btls: ")),
    ("dns.lookup", re.compile(r"lookup [^ ]+.*(no such host|server misbehaving)")),
    ("tcp.refused", re.compile(r"dial tcp .*connection refused")),
    ("net.timeout", re.compile(r"(i/o timeout|Client\.Timeout|context deadline exceeded|timeout awaiting response headers)")),
    ("net.reset", re.compile(r"connection reset by peer|broken pipe")),
    ("net.eof", re.compile(r"\bunexpected EOF\b|: EOF\b")),
    ("oauth.error", re.compile(r"oauth2: |couldn't fetch token")),
    ("engine.prior_listings_missing", re.compile(r"cannot find prior")),
    ("engine.resync_required", re.compile(r"Must run --resync")),
    ("engine.retryable_abort", re.compile(r"retryable without --resync")),
    ("engine.listing_failed", re.compile(r"errors while building listings")),
    ("engine.too_many_deletes", re.compile(r"too many deletes")),
    ("engine.all_changed", re.compile(r"all files were changed")),
    ("fs.permission", re.compile(r"permission denied")),
    ("fs.no_space", re.compile(r"no space left on device")),
    ("fs.is_dir_conflict", re.compile(r"is a directory|not a directory|file exists")),
    ("fs.not_found", re.compile(r"directory not found|no such file or directory|object not found")),
    ("engine.aborted", re.compile(r"(?i)bisync aborted|Bisync critical error")),
]

DELTA_RE = re.compile(r"^- (Path1|Path2)\s+(.*?)\s+- (.*)$")
SUMMARY_RE = re.compile(r"^(Path1|Path2):\s+(\d+) changes:\s+(\d+) new,\s+(\d+) modified,\s+(\d+) deleted")
SIDE = {"Path1": "nas", "Path2": "disk"}
TOWARD = {"Path1": "disk_to_nas", "Path2": "nas_to_disk"}
FS_SIDE = {"*local.Fs": "nas", "*yandex.Fs": "disk"}
OBJ_SIDE = {"*local.Object": "nas", "*yandex.Object": "disk"}
QUEUE_DIR = {"copy1to2": "nas_to_disk", "copy2to1": "disk_to_nas"}
# Известные служебные сообщения без ценности для журнала (или с абсолютными путями): только счётчик.
IGNORED_PREFIXES = ("Setting --ignore-listing-checksum", "Bisyncing with Comparison Settings", "Synching Path1 ",
                    "lock file renewed", "(Modified:", "There was nothing to transfer", "Checking potential conflicts",
                    "Finished checking the potential conflicts")


def host_role(host):
    for rx, role in HOST_ROLES:
        if rx.match(host):
            return role
    return "other"


def endpoint_of(role, path):
    if role in ("api", "oauth"):
        return API_ENDPOINTS.get(path.rstrip("/") if path not in ("/v1/disk/",) else path, "other")
    if role == "upload":
        return "upload-target/{id}"
    if role == "download":
        return "disk/{id}"
    return "other"


def classify_error(text):
    """Безопасная классификация текста ошибки: код и разрешённые факты, сам текст не возвращается."""
    out = {"error_code": "unknown"}
    for code, rx in ERROR_RULES:
        if rx.search(text):
            out["error_code"] = code
            break
    m = API_ERR_RE.search(text)
    if m:
        out["http_status"] = int(m.group(1))
        out["api_error"] = m.group(2)
        if out["error_code"] in ("unknown", "engine.aborted", "fs.not_found"):
            out["error_code"] = "api.http_%s" % m.group(1)
    m = URL_RE.search(text)
    if m:
        role = host_role(m.group(3))
        out.update(method=m.group(1).upper(), host_role=role, endpoint=endpoint_of(role, m.group(4)))
    m = OAUTH_ERR_RE.search(text)
    if m:
        # Ошибка обновления токена приходит внутри URL запроса к API: сбой был на OAuth, а не у API.
        out["error_code"] = "oauth.%s" % m.group(1)
        out["while_endpoint"] = out.pop("endpoint", None)
        out.update(host_role="oauth", endpoint="token", method="POST")
    return {k: v for k, v in out.items() if v is not None}


def rel_path(p, roots):
    for r in roots:
        if r and p.startswith(r):
            return p[len(r):].lstrip("/")
    return None


class Collector:
    """Нормализует строки одной попытки. Один писатель, номер seq растёт внутри trace_id."""

    def __init__(self, out, trace_id, attempt, mode, seq, roots, now=time.time):
        self.out, self.trace_id, self.attempt, self.mode = out, trace_id, attempt, mode
        self.seq, self.roots, self.now = seq, roots, now
        self.stage, self.target = None, None
        self.lock = threading.Lock()
        self.counts = {"lines": 0, "unclassified": 0, "dropped": 0, "nonjson": 0, "ignored": 0, "debug_dropped": 0}
        self.outcome = None
        self.last_cause = None   # seq первичной ошибки для cause_seq следствий
        self.recovery_signal = None

    def emit(self, event, level="info", time_=None, **fields):
        with self.lock:
            self.seq += 1
            if level == "error" and fields.get("error_code", "").split(".")[0] not in ("engine", "unknown", ""):
                self.last_cause = self.seq
            rec = {"schema_version": SCHEMA_VERSION, "event": event, "level": level, "category": "journal",
                   "trace_id": self.trace_id, "seq": self.seq, "time": time_ or iso(self.now()),
                   "observed_at": iso(self.now()), "component": "engine", "attempt": self.attempt,
                   "mode": self.mode, "stage": self.stage}
            rec.update({k: v for k, v in fields.items() if v is not None})
            self.out.write(json.dumps(rec, ensure_ascii=False, sort_keys=True) + "\n")
            self.out.flush()

    # --- stderr engine log ---------------------------------------------------------------
    def feed(self, line):
        self.counts["lines"] += 1
        if len(line) > MAX_LINE:
            self.counts["dropped"] += 1
            self.emit("collector.record_dropped", "warning", reason="too_long")
            return
        line = line.rstrip("\n")
        if not line.strip():
            return
        try:
            d = json.loads(line)
            if not isinstance(d, dict):
                raise ValueError
        except ValueError:
            self.counts["nonjson"] += 1
            c = classify_error(ANSI.sub("", line))
            self.emit("engine.stderr", "error" if c["error_code"] != "unknown" else "warning", **c)
            return
        self.json_record(d)

    def json_record(self, d):
        raw_level = d.get("level")
        lvl = {"error": "error", "critical": "error", "warning": "warning", "notice": "info"}.get(raw_level, "info")
        msg = ANSI.sub("", str(d.get("msg", "")))
        obj = d.get("object") if isinstance(d.get("object"), str) else None
        otype = d.get("objectType")
        sobj = obj if otype == "string" else None   # служебная метка (например, имя очереди copy1to2)
        fs_side = FS_SIDE.get(otype)
        if fs_side or otype == "string":
            obj = None   # объект — сама ФС или служебная строка, а не путь файла
        t = to_utc(d.get("time"))
        src = d.get("source") if isinstance(d.get("source"), str) and len(d.get("source")) < 80 else None
        if isinstance(d.get("stats"), dict):
            s = d["stats"]
            keep = ("bytes", "transfers", "totalTransfers", "checks", "deletes", "deletedDirs", "renames",
                    "errors", "listed", "serverSideCopies", "serverSideMoves", "fatalError", "retryError")
            st = {k: s[k] for k in keep if isinstance(s.get(k), (int, float, bool))}
            if isinstance(s.get("elapsedTime"), (int, float)):
                st["elapsed_ms"] = int(s["elapsedTime"] * 1000)
            self.emit("engine.stats", time_=t, stats=st)
            return
        # Фазы bisync и направление очереди копирования
        stage = {"Building Path1 and Path2 listings": "listing", "Path1 checking for diffs": "compare",
                 "Path2 checking for diffs": "compare", "Applying changes": "apply",
                 "Updating listings": "listings_update", "Resync updating listings": "listings_update",
                 "Copying Path2 files to Path1": "resync_copy"}.get(msg)
        if stage:
            self.stage = stage
            self.emit("engine.stage", time_=t, stage=stage)
            return
        if msg.startswith(IGNORED_PREFIXES):
            self.counts["ignored"] += 1
            return
        if msg == "No changes found":
            self.emit("engine.no_changes", time_=t)
            return
        m = re.match(r"^- WARNING\s+(.*?)\s+- (.*)$", msg)
        if m:
            self.emit("conflict.detected", "warning", time_=t, path=m.group(2),
                      conflict="both_changed" if "both paths" in m.group(1) else "other")
            return
        m = re.match(r"^The winner is: (Path[12])$", msg)
        if m:
            self.emit("conflict.winner", time_=t, path=obj, side=SIDE[m.group(1)])
            return
        m = re.match(r"^- (Path1|Path2)\s+(Renaming Path[12] copy|Not renaming Path[12] copy.*?)\s+- (.*)$", msg)
        if m:
            rp = rel_path(m.group(3), self.roots)
            self.emit("conflict.rename" if m.group(2).startswith("Renaming") else "conflict.keep", time_=t,
                      side=SIDE[m.group(1)], path_to=rp if m.group(2).startswith("Renaming") else None,
                      path=None if m.group(2).startswith("Renaming") else rp, outcome="planned")
            return
        m = CHECK_SUM_RE.match(msg)
        if m and src and src.startswith("operations/check.go"):
            self.emit("check.summary", time_=t, side=fs_side, count=int(m.group(1)), what=m.group(2).replace(" ", "_"))
            return
        if src and src.startswith("operations/check.go") and obj and lvl == "error":
            self.emit("check.difference", "warning", time_=t, path=obj, side=OBJ_SIDE.get(otype),
                      difference="missing_on_other_side" if "file not in" in msg else "differs")
            return
        if "retrying as --resilient is set" in msg:
            c = classify_error(msg)
            r = RETRY_RE.search(msg)
            self.emit("engine.retry", "warning", time_=t, direction=QUEUE_DIR.get(sobj), retry_scope="queue",
                      retry=int(r.group(1)) if r else None, retry_max=int(r.group(2)) if r else None, **c)
            return
        if msg.startswith("low level retry"):
            c = classify_error(msg)
            r = RETRY_RE.search(msg)
            self.emit("http.retry", "warning", time_=t, retry_source="engine_debug", retry_scope="request",
                      retry=int(r.group(1)) if r else None, retry_max=int(r.group(2)) if r else None, **c)
            return
        if msg.startswith(("Rate limited, increasing sleep", "Reducing sleep")):
            m = SLEEP_RE.search(msg)
            ms = None
            if m:
                ms = float(m.group(1)) * {"ms": 1, "s": 1000, "µs": 0.001}[m.group(2)]
            self.emit("http.backoff", "info", time_=t, retry_source="engine_debug",
                      sleep_ms=int(ms) if ms is not None else None, backoff="increase" if msg.startswith("Rate") else "decrease")
            return
        if msg.startswith("not deleting ") and "IO errors" in msg:
            self.emit("engine.delete_skipped", "warning", time_=t, side=fs_side,
                      object_type="dir" if "directories" in msg else "file", reason="io_errors")
            return
        if msg == "Updated modification time in destination" and obj:
            src_side = OBJ_SIDE.get(otype)
            self.emit("object.result", time_=t, object_type="file", path=obj, action="mtime_update", outcome="ok",
                      side={"nas": "disk", "disk": "nas"}.get(src_side), transferred_bytes=0)
            return
        m = re.match(r"^Failed to [a-z]+ with (\d+) errors", msg)
        if m and src and src.startswith("cmd/cmd.go"):
            # Итоговая сводка rclone повторяет последнюю ошибку: не дублируем, ссылаемся на первопричину.
            # Другие «Failed to …» из cmd.go (например, создание ФС) — сами первопричины и идут в ветку error.
            self.emit("engine.failed_summary", "info", time_=t, errors=int(m.group(1)), cause_seq=self.last_cause)
            return
        m = DELTA_RE.match(msg)
        if m:
            path_side, kind, name = m.groups()
            if kind in ("Resync is copying files to", "Do queued copies to"):
                self.target = "Path1" if name.strip() == "Path1" else "Path2"
                self.stage = "resync_copy" if kind.startswith("Resync") else "apply"
                self.emit("engine.copy_phase", time_=t, direction=TOWARD[self.target])
                return
            if kind.startswith("Queue copy to Path2") or kind.startswith("Queue copy to Path1") or kind.startswith("Queue delete"):
                rp = rel_path(name, self.roots)
                if kind.startswith("Queue delete"):
                    self.emit("op.queued", time_=t, action="delete", side=SIDE[path_side], path=rp,
                              path_known=rp is not None)
                else:
                    self.emit("op.queued", time_=t, action="copy", direction=TOWARD["Path2" if "Path2" in kind else "Path1"],
                              path=rp, path_known=rp is not None)
                return
            change = ("new" if kind.startswith("File is new") else "modified" if kind.startswith("File changed")
                      else "deleted" if kind.startswith("File was deleted") else "other")
            detail = kind.split(":", 1)[1].strip() if change == "modified" and ":" in kind else None
            safe_detail = ",".join(sorted(set(re.findall(r"\b(size|time|hash)\b", detail or "")))) or None
            self.emit("change.detected", time_=t, side=SIDE[path_side], change=change, path=name, change_detail=safe_detail)
            return
        m = SUMMARY_RE.match(msg)
        if m:
            self.emit("change.summary", time_=t, side=SIDE[m.group(1)], changes=int(m.group(2)),
                      new=int(m.group(3)), modified=int(m.group(4)), deleted=int(m.group(5)))
            return
        if msg in ("Copied (new)", "Copied (replaced existing)") and obj:
            by_type = {"*local.Object": "nas_to_disk", "*yandex.Object": "disk_to_nas"}.get(otype)
            by_phase = TOWARD.get(self.target) if self.target else None
            direction = by_type or by_phase
            self.emit("object.result", time_=t, object_type="file", path=obj,
                      action="add" if msg.endswith("(new)") else "update", outcome="ok",
                      size_bytes=d.get("size") if isinstance(d.get("size"), int) else None,
                      direction=direction, direction_source="object_type" if by_type else ("phase" if by_phase else None),
                      direction_conflict=bool(by_type and by_phase and by_type != by_phase) or None)
            return
        if msg == "Deleted" and obj:
            side = {"*local.Object": "nas", "*yandex.Object": "disk"}.get(otype)
            if side is None and self.target:
                side = SIDE[self.target]
            self.emit("object.result", time_=t, object_type="file", path=obj, action="delete", outcome="ok", side=side)
            return
        if msg == "Making directory" and sobj is not None:
            # rclone передаёт путь каталога строкой (objectType=string) и пишет это ДО вызова Mkdir.
            self.emit("dir.planned", time_=t, object_type="dir", path=sobj, action="mkdir", outcome="unconfirmed",
                      side=SIDE.get(self.target))
            return
        dpath = obj if obj is not None else sobj
        if msg.startswith("Made directory with metadata") and dpath is not None:
            self.emit("object.result", time_=t, object_type="dir", path=dpath, action="mkdir", outcome="ok",
                      side=SIDE.get(self.target))
            return
        if msg.startswith("Set directory modification time") and dpath is not None:
            self.emit("dir.mtime_set", time_=t, object_type="dir", path=dpath, side=SIDE.get(self.target))
            return
        if msg in ("Bisync successful",):
            self.outcome = "ok"
            self.emit("engine.result", time_=t, outcome="ok")
            return
        if lvl == "error":
            c = classify_error(msg)
            critical = msg.startswith("Bisync critical error") or raw_level == "critical"
            consequence = c["error_code"] in ("engine.resync_required", "engine.retryable_abort", "engine.aborted")
            if critical or consequence:
                self.outcome = "error"
            if c["error_code"] in ("engine.prior_listings_missing", "engine.resync_required"):
                self.recovery_signal = c["error_code"]
            ev = "object.error" if obj else "engine.error"
            self.emit(ev, "error", time_=t, path=obj, object_type="file" if obj and otype not in ("string",) else None,
                      side=fs_side or (OBJ_SIDE.get(otype) if obj else None), source_loc=src,
                      critical=critical or None, cause_seq=self.last_cause if consequence else None,
                      phase=self.stage, **c)
            return
        if raw_level == "debug":
            self.counts["debug_dropped"] += 1
            return
        self.counts["unclassified"] += 1
        self.emit("engine.message", lvl, time_=t, source_loc=src, classified=False)

    # --- typed channel of the extended engine (fd 3) -------------------------------------
    def feed_typed(self, line):
        try:
            d = json.loads(line)
        except ValueError:
            self.counts["dropped"] += 1
            self.emit("collector.record_dropped", "warning", reason="typed_not_json")
            return
        allowed = ("host_role", "method", "endpoint", "status", "error_code", "reused", "was_idle", "dns_ms",
                   "connect_ms", "tls_ms", "wrote_ms", "ttfb_ms", "headers_ms", "body_ms", "total_ms",
                   "bytes_in", "bytes_out", "req_id", "server_request_id", "retry", "retry_max", "sleep_ms",
                   "retry_after", "proxy", "phase_failed", "dns_skipped", "connect_skipped", "tls_skipped",
                   "closed_early")
        names = {"http": "http.request", "http.body": "http.body", "retry": "http.retry", "backoff": "http.backoff"}
        ev = d.get("ev")
        if ev not in names:
            self.counts["dropped"] += 1
            self.emit("collector.record_dropped", "warning", reason="typed_unknown_event")
            return
        f = {k: d[k] for k in allowed if k in d and isinstance(d[k], (int, float, bool, str)) and len(str(d[k])) < 100}
        if "status" in f:
            f["http_status"] = f.pop("status")
        rid = f.pop("req_id", None)
        if isinstance(rid, int) and not isinstance(rid, bool):
            f["request_id"] = "r%d" % rid   # номер вызова внутри процесса движка, уникален в пределах попытки
        lvl = "error" if f.get("error_code") and ev != "retry" else ("warning" if ev == "retry" else "info")
        self.emit(names[ev], lvl, time_=to_utc(d.get("time")), **f)


def iso(ts):
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(ts)) + ".%03dZ" % int((ts % 1) * 1000)


def to_utc(s):
    """rclone пишет локальное время с наносекундами и смещением; приводим к UTC с миллисекундами."""
    if not isinstance(s, str):
        return None
    m = re.match(r"^(\d{4})-(\d\d)-(\d\d)T(\d\d):(\d\d):(\d\d)(?:\.(\d+))?(Z|[+-]\d\d:\d\d)$", s)
    if not m:
        return None
    import calendar
    y, mo, d, h, mi, se, frac, tz = m.groups()
    ts = calendar.timegm((int(y), int(mo), int(d), int(h), int(mi), int(se), 0, 0, 0))
    if tz != "Z":
        sign = 1 if tz[0] == "+" else -1
        ts -= sign * (int(tz[1:3]) * 3600 + int(tz[4:6]) * 60)
    ms = int((frac or "0")[:3].ljust(3, "0"))
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(ts)) + ".%03dZ" % ms


def shim_main(argv):
    real = os.environ["LAB_REAL_RCLONE"]
    args = argv[1:]
    sub = next((a for a in args if not a.startswith("-") and a != os.environ.get("LAB_RCLONE_CONF")), None)
    if sub != "bisync":
        os.execv(real, [real] + args)
    extra = ["--ca-cert", os.environ["LAB_CA"]] if os.environ.get("LAB_CA") else []
    if os.environ.get("LAB_MODE", "current") == "current":
        os.execv(real, [real] + args + extra)
    # collect: убрать запись в общий файл, включить JSON на stderr
    clean, skip = [], 0
    for i, a in enumerate(args):
        if skip:
            skip -= 1
            continue
        if a in ("--log-file", "--log-format"):
            skip = 1
            continue
        clean.append(a)
    mode = "resync" if "--resync" in clean else "normal"
    state_file = os.environ["LAB_ATTEMPT_FILE"]
    st = json.load(open(state_file)) if os.path.exists(state_file) else {"attempt": 0, "seq": 0}
    st["attempt"] += 1
    canaries = [c for c in os.environ.get("LAB_CANARIES", "").split(",") if c]
    raw_hits = {c: 0 for c in canaries}
    out = open(os.environ["LAB_EVENTS"], "a", encoding="utf-8")
    roots = [os.environ.get("LAB_ROOT_LOCAL", "").rstrip("/") + "/", "yandexdisk:/", "yandexdisk:"]
    col = Collector(out, os.environ["LAB_TRACE_ID"], st["attempt"], mode, st["seq"], roots)
    cmd = [real] + clean + extra + ["--use-json-log", "--color", "NEVER"] + os.environ.get("LAB_EXTRA_ARGS", "").split()
    env = dict(os.environ)
    pass_fds = ()
    rfd = None
    if os.environ.get("LAB_TYPED") == "1":
        rfd, wfd = os.pipe()
        os.set_inheritable(wfd, True)
        env["RCLONE_YD_EVENTS_FD"] = str(wfd)
        pass_fds = (wfd,)
    t0 = time.monotonic()
    col.emit("attempt.started", engine=os.path.basename(real))
    p = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                         env=env, pass_fds=pass_fds)
    if rfd is not None:
        os.close(pass_fds[0])

    def pump(stream, fn):
        for raw in iter(stream.readline, b""):
            line = raw.decode("utf-8", "replace")
            for c in canaries:
                raw_hits[c] += line.count(c)
            fn(line)

    threads = [threading.Thread(target=pump, args=(p.stderr, col.feed)),
               threading.Thread(target=pump, args=(p.stdout, col.feed))]
    if rfd is not None:
        threads.append(threading.Thread(target=pump, args=(os.fdopen(rfd, "rb"), col.feed_typed)))
    for th in threads:
        th.start()
    rc = p.wait()
    for th in threads:
        th.join()
    col.emit("attempt.finished", "info" if rc == 0 else "error", rclone_rc=rc,
             duration_ms=int((time.monotonic() - t0) * 1000), outcome="ok" if rc == 0 else "error",
             incomplete=bool(col.counts["dropped"]) or None, counters=col.counts,
             recovery_signal=col.recovery_signal if rc != 0 else None)
    if rc != 0 and col.recovery_signal:
        # Замена поиска триггера в хвосте rclone.log: сигнал только из текущей попытки и только из
        # диагностики движка уровня ERROR. Текст — контрактные строки из CLAUDE.md, семантика обёртки не меняется.
        print("yd-collector: recovery signal: %s" % ("cannot find prior" if col.recovery_signal == "engine.prior_listings_missing"
                                                    else "Must run --resync"))
        sys.stdout.flush()
    st["seq"] = col.seq
    st.setdefault("raw_hits", {})
    for c, n in raw_hits.items():
        st["raw_hits"][c] = st["raw_hits"].get(c, 0) + n
    json.dump(st, open(state_file, "w"))
    return rc


if __name__ == "__main__":
    sys.exit(shim_main(sys.argv))
