#!/usr/bin/env python3
"""Воспроизводимые опыты задачи 1 «Проверить источники данных и согласовать контракты» (docs/task-log.md).

Запуск из корня репозитория:
    python3 docs/research/log-sources/lab.py check            # прогнать и сравнить с results/
    python3 docs/research/log-sources/lab.py update           # прогнать и переписать results/
    python3 docs/research/log-sources/lab.py check --engine stock --only s02-control-4-2-1

Что нужно: Linux x86_64, python3, openssl, flock, sh. Сеть — только чтобы один раз скачать
закреплённый rclone (если его нет в downloads/) и, для --engine ext, собрать расширенный движок
(patch/build-ext.sh). Учётная запись Яндекса и пользовательские файлы не используются: каждый
сценарий создаёт свой временный каталог, поднимает стенд stand/fakeyandex.py и удаляет всё после себя.

Результат не зависит от машины и времени запуска: в results/ попадают только нормализованные
факты (коды, счётчики, множества путей, наличие полей), без времени, PID и случайных trace-id.
"""
import argparse
import collections
import fcntl
import hashlib
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.request
import zipfile

LAB = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.abspath(os.path.join(LAB, "..", "..", ".."))
WRAPPER = os.path.join(ROOT, "spk", "package", "yandex-disk")
STAND = os.path.join(LAB, "stand", "fakeyandex.py")
SHIM = os.path.join(LAB, "collector", "ydcollect.py")
RESULTS = os.path.join(LAB, "results")
CACHE = os.environ.get("YD_LAB_CACHE", "/tmp/yd-log-lab-cache")
CANARY = {"access": "YDLABCANARY-ACCESS-6b1f", "refresh": "YDLABCANARY-REFRESH-93ad",
          "sign": "YDLABCANARY-SIGN-c27e", "oauth_echo": "YDLABCANARY-ECHO-5d40",
          "access2": "YDLABCANARY-ACCESS2-0e77"}
TIME_RE = re.compile(r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}Z$")
# Нестабильные между прогонами значения (найдено повторным прогоном `check`), в results не пишутся:
#  * stats.listed — зависит от параллельного обхода каталогов;
#  * reused/was_idle/*_skipped/closed_early — повторное использование соединения зависит от гонки;
#  * net.reset и net.eof — один и тот же обрыв клиент видит то как RST, то как EOF, поэтому в фактах
#    они сведены к классу net.closed (в самих событиях коды остаются как есть).
VOLATILE_KEYS = {"reused", "was_idle", "dns_skipped", "connect_skipped", "tls_skipped", "closed_early"}
VOLATILE_STATS = {"elapsed_ms", "listed"}


def stable_code(code):
    return "net.closed" if code in ("net.reset", "net.eof") else code


# --------------------------------------------------------------------------------------------
# Закреплённый движок: версия и суммы берутся из build.sh (единственный источник истины).
def pinned_rclone():
    text = open(os.path.join(ROOT, "build.sh"), encoding="utf-8").read()
    ver = re.search(r'^RCLONE_VERSION="(v[0-9.]+)"', text, re.M).group(1)
    block = re.search(r"amd64\)(.*?);;", text, re.S).group(1)
    zsha = re.search(r'RCLONE_ZIP_SHA256="([0-9a-f]{64})"', block).group(1)
    bsha = re.search(r'RCLONE_BIN_SHA256="([0-9a-f]{64})"', block).group(1)
    return ver, zsha, bsha


def sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def ensure_stock():
    ver, zsha, bsha = pinned_rclone()
    os.makedirs(CACHE, exist_ok=True)
    binp = os.path.join(CACHE, "rclone-%s-amd64" % ver)
    if os.path.exists(binp) and sha256(binp) == bsha:
        return binp, ver
    zname = "rclone-%s-linux-amd64.zip" % ver
    zpath = os.path.join(ROOT, "downloads", zname)
    if not (os.path.exists(zpath) and sha256(zpath) == zsha):
        zpath = os.path.join(CACHE, zname)
        if not (os.path.exists(zpath) and sha256(zpath) == zsha):
            urllib.request.urlretrieve("https://downloads.rclone.org/%s/%s" % (ver, zname), zpath)
    if sha256(zpath) != zsha:
        sys.exit("sha256 mismatch for %s" % zpath)
    with zipfile.ZipFile(zpath) as z:
        with z.open("rclone-%s-linux-amd64/rclone" % ver) as src, open(binp + ".tmp", "wb") as dst:
            shutil.copyfileobj(src, dst)
    os.chmod(binp + ".tmp", 0o755)
    if sha256(binp + ".tmp") != bsha:
        sys.exit("sha256 mismatch for extracted rclone")
    os.replace(binp + ".tmp", binp)
    return binp, ver


def ensure_ext():
    p = os.path.join(CACHE, "rclone-ext-amd64")
    summary = os.path.join(CACHE, "ext-build.json")
    patch_sha = sha256(os.path.join(LAB, "patch", "rclone-v1.74.3-ydevents.patch"))
    if not (os.path.exists(p) and os.path.exists(summary) and json.load(open(summary)).get("patch_sha256") == patch_sha):
        subprocess.run(["sh", os.path.join(LAB, "patch", "build-ext.sh")], check=True)
    return p


def build_facts(stock):
    """Сводка по движкам: официальный бинарник (как собран), штатная и расширенная сборки из исходников."""
    b = json.load(open(os.path.join(CACHE, "ext-build.json")))
    gobin = os.path.join(CACHE, b["go"], "go", "bin", "go")
    meta = subprocess.run([gobin, "version", "-m", stock], stdout=subprocess.PIPE, text=True).stdout
    keep = [l.strip() for l in meta.splitlines() if l.strip().startswith(("build\t-tags", "build\tvcs", "build\tCGO", "mod\t"))]
    b["official_amd64"] = {"bytes": os.path.getsize(stock), "sha256": sha256(stock), "go_version_m": keep}
    for k in ("rclone-src-stock-amd64", "rclone-ext-amd64"):
        b[k]["rclone_version"] = subprocess.run([os.path.join(CACHE, k), "version"], stdout=subprocess.PIPE,
                                                text=True).stdout.splitlines()[0]
    b["official_equals_source_build"] = b["official_amd64"]["sha256"] == b["rclone-src-stock-amd64"]["sha256"]
    b["ext_delta_bytes"] = {"amd64": b["rclone-ext-amd64"]["bytes"] - b["rclone-src-stock-amd64"]["bytes"],
                            "arm64": b["rclone-ext-arm64"]["bytes"] - b["rclone-src-stock-arm64"]["bytes"]}
    return b


# --------------------------------------------------------------------------------------------
class Sandbox:
    """Один сценарий = один временный каталог: стенд, папка NAS, «Диск», home и var пакета."""

    def __init__(self, engine, typed):
        self.engine, self.typed = engine, typed
        self.d = tempfile.mkdtemp(prefix="yd-lab-")
        self.local = os.path.join(self.d, "nas", "Документы")
        self.remote = os.path.join(self.d, "disk")
        self.home = os.path.join(self.d, "home")
        self.var = os.path.join(self.d, "var")
        self.conf = os.path.join(self.home, ".config", "rclone", "rclone.conf")
        for p in (self.local, self.remote, os.path.dirname(self.conf), os.path.join(self.home, ".config", "yandex-disk"), self.var):
            os.makedirs(p, exist_ok=True)
        with open(os.path.join(self.home, ".config", "yandex-disk", "config.cfg"), "w") as f:
            f.write('dir="%s"\nremote="yandexdisk:"\n' % self.local)
        self.stand = None
        self.port = None
        self.ca = None
        self.truth = os.path.join(self.d, "truth.jsonl")
        self.token("ok")

    def token(self, kind="ok"):
        tok = {"access_token": CANARY["access"], "token_type": "OAuth", "refresh_token": CANARY["refresh"],
               "expiry": "2099-01-01T00:00:00Z"}
        if kind == "expired":
            tok["expiry"] = "2001-01-01T00:00:00Z"
        if kind == "norefresh":
            tok.pop("refresh_token")
        if kind == "none":
            if os.path.exists(self.conf):
                os.remove(self.conf)
            return
        with open(self.conf, "w") as f:
            f.write("[yandexdisk]\ntype = yandex\ntoken = %s\n" % json.dumps(tok, separators=(",", ":")))
        os.chmod(self.conf, 0o600)

    def start_stand(self, proxy_mode="mitm", faults=(), token_mode="invalid_grant", hang_seconds=8, drop_props=False):
        self.stop_stand()
        cfg = {"workdir": self.d, "remote_root": self.remote, "truth_log": self.truth,
               "ready_file": os.path.join(self.d, "ready.json"), "canary": CANARY, "proxy_mode": proxy_mode,
               "faults": list(faults), "token_mode": token_mode, "hang_seconds": hang_seconds,
               "drop_props": drop_props}
        if os.path.exists(cfg["ready_file"]):
            os.remove(cfg["ready_file"])
        cpath = os.path.join(self.d, "stand.json")
        json.dump(cfg, open(cpath, "w"))
        self.stand = subprocess.Popen([sys.executable, STAND, "--config", cpath],
                                      stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        for _ in range(200):
            if os.path.exists(cfg["ready_file"]):
                break
            time.sleep(0.05)
        r = json.load(open(cfg["ready_file"]))
        self.port, self.ca = r["port"], r["ca"]

    def stop_stand(self):
        if self.stand:
            self.stand.terminate()
            self.stand.wait()
            self.stand = None

    def truth_mark(self):
        return sum(1 for _ in open(self.truth)) if os.path.exists(self.truth) else 0

    def truth_since(self, mark):
        if not os.path.exists(self.truth):
            return []
        with open(self.truth) as f:
            return [json.loads(l) for l in f.readlines()[mark:]]

    def sync(self, mode, proxy="stand", ca=True, env_extra=None, hold_lock=False):
        """Запуск настоящей обёртки пакета: `yandex-disk sync` c YD_*-оверрайдами и RCLONE=сборщик."""
        step = tempfile.mkdtemp(prefix="step-", dir=self.d)
        events = os.path.join(step, "events.jsonl")
        env = {"PATH": "/usr/local/bin:/usr/bin:/bin", "LANG": "C.UTF-8", "TZ": "UTC",
               "YD_PKG_DIR": os.path.join(self.d, "pkg"), "YD_HOME": self.home, "YD_VAR": self.var,
               "YD_RCLONE_CONF": self.conf, "RCLONE": SHIM, "LAB_REAL_RCLONE": self.engine,
               "LAB_MODE": mode, "LAB_EVENTS": events, "LAB_TRACE_ID": os.urandom(16).hex(),
               "LAB_ATTEMPT_FILE": os.path.join(step, "attempts.json"), "LAB_ROOT_LOCAL": self.local,
               "LAB_RCLONE_CONF": self.conf, "LAB_CANARIES": ",".join(CANARY.values()),
               "LAB_TYPED": "1" if self.typed else "0", "NO_PROXY": "", "no_proxy": ""}
        if ca and self.ca:
            env["LAB_CA"] = self.ca
        if proxy == "stand":
            env["HTTPS_PROXY"] = "http://127.0.0.1:%d" % self.port
        elif proxy == "dns":
            env["HTTPS_PROXY"] = "http://yd-lab-proxy.invalid:3128"   # RFC 6761: имя заведомо не разрешается
        elif proxy == "closed":
            s = socket.socket()
            s.bind(("127.0.0.1", 0))
            env["HTTPS_PROXY"] = "http://127.0.0.1:%d" % s.getsockname()[1]
            s.close()
        env.update(env_extra or {})
        lockf = None
        if hold_lock:
            lockf = open(os.path.join(self.var, "sync.lock"), "w")
            fcntl.flock(lockf, fcntl.LOCK_EX)
        mark = self.truth_mark()
        p = subprocess.run(["sh", WRAPPER, "sync"], env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                           stdin=subprocess.DEVNULL, timeout=180)
        if lockf:
            lockf.close()
        out = p.stdout.decode("utf-8", "replace")
        att = json.load(open(env["LAB_ATTEMPT_FILE"])) if os.path.exists(env["LAB_ATTEMPT_FILE"]) else {}
        evs = [json.loads(l) for l in open(events)] if os.path.exists(events) else []
        return {"rc": p.returncode, "stdout": out, "events": evs, "attempts": att, "truth": self.truth_since(mark),
                "state": self.read_state(), "rclone_log": self.read_rclone_log(), "events_file": events}

    def read_state(self):
        p = os.path.join(self.var, "sync.state")
        if not os.path.exists(p):
            return None
        f = open(p).read().strip().split("|")
        return {"status": f[0], "result": f[2] if len(f) > 2 else None,
                "counters": dict(zip(("sent", "received", "modified", "deleted"), map(int, f[3:7]))) if len(f) >= 7 else None}

    def read_rclone_log(self):
        p = os.path.join(self.var, "logs", "rclone.log")
        return open(p, encoding="utf-8", errors="replace").read() if os.path.exists(p) else ""

    def bisync_listings(self):
        d = os.path.join(self.home, ".cache", "rclone", "bisync")
        return [os.path.join(d, n) for n in os.listdir(d)] if os.path.isdir(d) else []

    def close(self):
        self.stop_stand()
        shutil.rmtree(self.d, ignore_errors=True)


def put(root, rel, data):
    p = os.path.join(root, rel)
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p, "wb") as f:
        f.write(data)


def tree(root):
    out = []
    for dp, dn, fn in os.walk(root):
        for n in dn:
            out.append("d " + os.path.relpath(os.path.join(dp, n), root))
        for n in fn:
            p = os.path.join(dp, n)
            out.append("f %s %d" % (os.path.relpath(p, root), os.path.getsize(p)))
    return sorted(out)


# --------------------------------------------------------------------------------------------
# Сценарии. setup() готовит состояние (его события не оцениваются), steps — оцениваемые запуски.
def base_tree(sb):
    put(sb.remote, "Docs/r.txt", b"remote\n")
    put(sb.local, "Отчёты/май.pdf", b"%PDF-1.4 lab\n")
    put(sb.local, "a.txt", b"alpha\n")
    put(sb.local, "x.txt", b"to be deleted\n")
    os.makedirs(os.path.join(sb.local, "empty"), exist_ok=True)


def baseline(sb, mode):
    base_tree(sb)
    sb.start_stand()
    r = sb.sync(mode)
    assert r["rc"] == 0, r["stdout"]
    return r


def mutate_421(sb):
    put(sb.local, "new/n1.txt", b"n1\n")
    put(sb.local, "new/n2.txt", b"n2\n")
    put(sb.local, "n3.txt", b"n3\n")
    put(sb.local, "a.txt", b"alpha, updated on NAS\n")
    os.remove(os.path.join(sb.local, "x.txt"))
    put(sb.remote, "r-new.txt", b"from disk\n")
    put(sb.remote, "Docs/r.txt", b"remote, updated on Disk\n")
    os.makedirs(os.path.join(sb.remote, "newdir"), exist_ok=True)


SCENARIOS = []


def scenario(name, doc, current=True):
    def deco(fn):
        SCENARIOS.append((name, doc, fn, current))
        return fn
    return deco


@scenario("s01-first-run", "Первый запуск (--resync): на NAS 3 файла и пустая папка, на Диске 1 файл в папке")
def s01(sb, mode):
    base_tree(sb)
    sb.start_stand()
    return [("first", sb.sync(mode))]


@scenario("s02-control-4-2-1", "Контрольный набор: добавлено 4 (3 NAS→Диск, 1 Диск→NAS), обновлено 2 (по одному), удалён 1 (на Диске), новая пустая папка на Диске")
def s02(sb, mode):
    baseline(sb, mode)
    mutate_421(sb)
    return [("incremental", sb.sync(mode))]


@scenario("s03-no-changes", "Повторный запуск без изменений")
def s03(sb, mode):
    baseline(sb, mode)
    return [("nochange", sb.sync(mode))]


@scenario("s04-api-5xx-retry", "Два ответа 500 на чтение списка корня, затем успех")
def s04(sb, mode):
    baseline(sb, mode)
    sb.start_stand(faults=[{"name": "list500", "host": "api", "op": "resources.list", "path": "/", "status": 500,
                            "body": {"error": "InternalServerError", "description": "lab"}, "times": 2}])
    return [("retry", sb.sync(mode))]


@scenario("s05-api-429-upload", "429 с Retry-After на получение адреса загрузки, затем успех")
def s05(sb, mode):
    baseline(sb, mode)
    put(sb.local, "up.txt", b"upload me\n")
    sb.start_stand(faults=[{"name": "href429", "host": "api", "op": "upload.href", "status": 429,
                            "headers": {"Retry-After": "1"}, "body": {"error": "TooManyRequestsError", "description": "lab"},
                            "times": 1}])
    return [("ratelimit", sb.sync(mode))]


@scenario("s06-upload-reset", "Обрыв соединения при каждой передаче одного файла, второй файл проходит; RCLONE_LOW_LEVEL_RETRIES=2")
def s06(sb, mode):
    baseline(sb, mode)
    put(sb.local, "big.bin", b"B" * 4096)
    put(sb.local, "ok.txt", b"fine\n")
    sb.start_stand(faults=[{"name": "putreset", "host": "upload", "op": "upload.put", "path": "/big.bin",
                            "action": "reset", "after_bytes": 3, "times": -1}])
    return [("reset", sb.sync(mode, env_extra={"RCLONE_LOW_LEVEL_RETRIES": "2"}))]


@scenario("s07-proxy-refuse", "Прокси отвечает 403 на CONNECT")
def s07(sb, mode):
    base_tree(sb)
    sb.start_stand(proxy_mode="refuse")
    return [("refuse", sb.sync(mode))]


@scenario("s08-proxy-closed", "Порт прокси закрыт (соединение отклонено)")
def s08(sb, mode):
    base_tree(sb)
    sb.start_stand()
    return [("closed", sb.sync(mode, proxy="closed"))]


@scenario("s09-proxy-auth", "Прокси требует авторизацию (407)")
def s09(sb, mode):
    base_tree(sb)
    sb.start_stand(proxy_mode="auth")
    return [("auth", sb.sync(mode))]


@scenario("s10-proxy-hang", "Прокси принимает соединение и молчит; RCLONE_CONTIMEOUT=2s, RCLONE_LOW_LEVEL_RETRIES=2")
def s10(sb, mode):
    base_tree(sb)
    sb.start_stand(proxy_mode="hang", hang_seconds=8)
    return [("hang", sb.sync(mode, env_extra={"RCLONE_CONTIMEOUT": "2s", "RCLONE_LOW_LEVEL_RETRIES": "2"}))]


@scenario("s11-tls-unknown-ca", "TLS: сертификат подписан неизвестным CA (без --ca-cert стенда)")
def s11(sb, mode):
    base_tree(sb)
    sb.start_stand()
    return [("tls", sb.sync(mode, ca=False))]


@scenario("s12-api-401", "API отвечает 401 UnauthorizedError на все запросы")
def s12(sb, mode):
    base_tree(sb)
    sb.start_stand(faults=[{"name": "unauth", "host": "api", "status": 401, "times": -1,
                            "body": {"error": "UnauthorizedError", "description": "Unauthorized", "message": "Не авторизован."}}])
    return [("401", sb.sync(mode))]


@scenario("s13-api-hang", "API не отвечает на чтение списка; RCLONE_TIMEOUT=2s, RCLONE_LOW_LEVEL_RETRIES=2")
def s13(sb, mode):
    base_tree(sb)
    sb.start_stand(faults=[{"name": "listhang", "host": "api", "op": "resources.list", "action": "hang",
                            "seconds": 6, "times": -1}])
    return [("timeout", sb.sync(mode, env_extra={"RCLONE_TIMEOUT": "2s", "RCLONE_LOW_LEVEL_RETRIES": "2"}))]


@scenario("s14-oauth-invalid-grant", "Access token истёк, обновление отклонено (400 invalid_grant, в описании ошибки контрольная строка)")
def s14(sb, mode):
    base_tree(sb)
    sb.token("expired")
    sb.start_stand(token_mode="invalid_grant")
    return [("oauth", sb.sync(mode))]


@scenario("s15-no-refresh-token", "В конфигурации нет refresh token — отказ до сети")
def s15(sb, mode):
    base_tree(sb)
    sb.token("norefresh")
    sb.start_stand()
    return [("norefresh", sb.sync(mode))]


@scenario("s16-not-configured", "Нет rclone.conf — обёртка отказывает до запуска движка")
def s16(sb, mode):
    base_tree(sb)
    sb.token("none")
    sb.start_stand()
    return [("notconfigured", sb.sync(mode))]


@scenario("s17-busy", "Блокировка занята другим запуском — пропуск")
def s17(sb, mode):
    base_tree(sb)
    sb.start_stand()
    return [("busy", sb.sync(mode, hold_lock=True))]


@scenario("s18-file-vs-dir", "На NAS файл, на Диске папка с тем же именем")
def s18(sb, mode):
    baseline(sb, mode)
    put(sb.local, "same", b"file on NAS\n")
    put(sb.remote, "same/inside.txt", b"dir on Disk\n")
    return [("conflict", sb.sync(mode))]


@scenario("s19-recovery", "Потеря базы bisync: обычный запуск падает, обёртка повторяет с --resync")
def s19(sb, mode):
    baseline(sb, mode)
    for p in sb.bisync_listings():
        if p.endswith(".lst"):
            os.remove(p)
    put(sb.local, "after-recovery.txt", b"r\n")
    return [("recovery", sb.sync(mode))]


@scenario("s20-incremental-proxy-refuse", "После успешной базы прокси начинает отвечать 403 — обычный (не первый) запуск")
def s20(sb, mode):
    baseline(sb, mode)
    put(sb.local, "pending.txt", b"p\n")
    sb.start_stand(proxy_mode="refuse")
    return [("refuse", sb.sync(mode))]


@scenario("s21-disk-mtime-only", "На Диске у трёх файлов изменилось только время (утрачено свойство rclone_modified), содержимое прежнее")
def s21(sb, mode):
    baseline(sb, mode)
    sb.start_stand(drop_props=True)
    return [("mtime", sb.sync(mode))]


@scenario("s22-debug-dump-audit", "Аудит -vv --dump headers: один 500 на список и один обрыв загрузки; сырой поток только считается в памяти",
          current=False)
def s22(sb, mode):
    baseline(sb, mode)
    put(sb.local, "up.txt", b"upload me\n")
    sb.start_stand(faults=[{"name": "list500", "host": "api", "op": "resources.list", "path": "/", "status": 500,
                            "body": {"error": "InternalServerError", "description": "lab"}, "times": 1},
                           {"name": "putreset", "host": "upload", "op": "upload.put", "action": "reset",
                            "after_bytes": 3, "times": 1}])
    return [("dump", sb.sync(mode, env_extra={"LAB_EXTRA_ARGS": "-vv --dump headers"}))]


@scenario("s23-oauth-refresh-ok", "Access token истёк, обновление успешно (новый access token — контрольная строка), затем обычный первый запуск")
def s23(sb, mode):
    base_tree(sb)
    sb.token("expired")
    sb.start_stand(token_mode="ok")
    return [("refresh", sb.sync(mode))]


@scenario("s24-proxy-dns", "Имя прокси не разрешается (домен .invalid)")
def s24(sb, mode):
    base_tree(sb)
    sb.start_stand()
    return [("dns", sb.sync(mode, proxy="dns"))]


@scenario("s25-local-permission", "На NAS новый файл без права чтения (chmod 000) и обычный новый файл; запуск не от root")
def s25(sb, mode):
    baseline(sb, mode)
    put(sb.local, "locked.txt", b"no read\n")
    os.chmod(os.path.join(sb.local, "locked.txt"), 0)
    put(sb.local, "free.txt", b"ok\n")
    return [("perm", sb.sync(mode))]


# --------------------------------------------------------------------------------------------
def classify_stdout(out):
    keys = []
    for rx, k in ((r"not configured yet", "wrapper.not_configured"), (r"sync already running, skip", "wrapper.skipped_busy"),
                  (r"\[auto-recover\]", "wrapper.auto_recover"), (r"yd-collector: recovery signal", "collector.recovery_signal")):
        if re.search(rx, out):
            keys.append(k)
    return keys


def log_markers(text):
    marks = ("Queue copy to Path2", "Queue copy to Path1", "Copied (replaced existing)", "Queue delete",
             "===== sync started", "===== sync skipped", "cannot find prior", "Must run --resync")
    return {m: text.count(m) for m in marks if text.count(m)}


def secrets_in(texts):
    return {k: sum(t.count(v) for t in texts) for k, v in CANARY.items() if sum(t.count(v) for t in texts)}


def truth_facts(truth):
    http = collections.Counter("%s %s %s %s" % (e["host"], e["method"], e["op"], e["status"]) for e in truth if e["kind"] == "http")
    conn = collections.Counter("%s %s" % (e["host"], e["result"]) for e in truth if e["kind"] == "connect")
    tls = collections.Counter("%s %s" % (e["host"], e["result"]) for e in truth if e["kind"] == "tls")
    # Сколько раз клиент успеет повторить зависший запрос до своего тайм-аута, зависит от скорости
    # машины, поэтому для зависаний фиксируется только факт («1+»), а не число.
    faults = collections.Counter(e["fault"] for e in truth if e.get("fault") and e.get("status") != "hang")
    faults.update({e["fault"]: 0 for e in truth if e.get("fault") and e.get("status") == "hang"})
    applied = {k: ("1+" if any(e.get("fault") == k and e.get("status") == "hang" for e in truth) else v)
               for k, v in sorted(faults.items())}
    return {"http": sorted(http), "http_requests": sum(1 for e in truth if e["kind"] == "http" and e.get("status") != "hang"),
            "connect": sorted(conn), "tls": sorted(tls), "faults_applied": applied}


def derive(evs):
    """Счётчики по правилам раздела 4.3: только подтверждённые результаты, раздельно файлы и папки."""
    c = collections.Counter()
    for e in evs:
        if e["event"] == "object.result" and e.get("object_type") == "file":
            if e["action"] in ("add", "update"):
                c["%s_%s" % (e["action"], e.get("direction") or "unknown")] += 1
            elif e["action"] == "delete":
                c["delete_%s" % (e.get("side") or "unknown")] += 1
        elif e["event"] == "object.result" and e.get("object_type") == "dir":
            c["dir_created_confirmed_%s" % (e.get("side") or "unknown")] += 1
        elif e["event"] == "dir.planned":
            c["dir_planned_unconfirmed_%s" % (e.get("side") or "unknown")] += 1
        elif e["event"] == "object.error":
            c["object_errors"] += 1
    return dict(sorted(c.items()))


def sample_of(e):
    """Образец события для таблицы полей: значения, зависящие от времени и гонок, заменены метками."""
    s = {k: v for k, v in e.items() if k not in VOLATILE_KEYS}
    s.update(time="<utc-ms>", observed_at="<utc-ms>", trace_id="<trace_id>", seq="<seq>")
    for k in list(s):
        if k.endswith("_ms"):
            s[k] = "<ms>"
    for k in ("request_id", "server_request_id", "cause_seq"):
        if k in s:
            s[k] = "<%s>" % k
    if e["event"].startswith("http."):
        s.pop("stage", None)   # фаза для событий канала движка назначается по времени прихода и гоняется
        if e.get("host_role") in ("api", "oauth"):
            # Длина JSON ответа/запроса API зависит от дробной части секунд в rclone_modified.
            for k in ("bytes_in", "bytes_out"):
                if k in s:
                    s[k] = "<bytes>"
    if "error_code" in s:
        s["error_code"] = stable_code(s["error_code"])
    if isinstance(s.get("stats"), dict):
        s["stats"] = {k: v for k, v in s["stats"].items() if k not in VOLATILE_STATS}
    return json.dumps(s, ensure_ascii=False, sort_keys=True)


def collect_facts(r):
    evs = r["events"]
    seqs = [e["seq"] for e in evs]
    objects = sorted({"%s|%s|%s|%s|%s" % (e.get("direction") or e.get("side") or "-", e.get("action"), e.get("object_type"),
                                           e.get("path"), e.get("outcome") or stable_code(e.get("error_code")))
                      for e in evs if e["event"] in ("object.result", "dir.planned", "object.error")})
    errors = sorted({"|".join(str(stable_code(e.get(k, "-")) if k == "error_code" else e.get(k, "-"))
                              for k in ("event", "error_code", "host_role", "method", "endpoint", "http_status", "api_error"))
                     for e in evs if e["level"] == "error" and e["event"] not in ("attempt.finished",)})
    attempts = [(e["mode"], e.get("rclone_rc")) for e in evs if e["event"] == "attempt.finished"]
    typed = [e for e in evs if e["event"] in ("http.request", "http.body", "http.retry")]
    timing_fields = sorted({k for e in typed for k in e if (k.endswith("_ms") or k == "server_request_id") and k not in VOLATILE_KEYS})
    http_sig = collections.Counter("%s %s %s %s" % (e.get("host_role"), e.get("method"), e.get("endpoint"),
                                                    e.get("http_status", stable_code(e.get("error_code"))))
                                   for e in evs if e["event"] == "http.request")
    retries = collections.Counter("%s %s" % (e.get("retry_source", "typed"), stable_code(e.get("error_code")) or e.get("http_status"))
                                  for e in evs if e["event"] == "http.retry")
    bad_time = [e["event"] for e in evs if not TIME_RE.match(e.get("time", "")) or not TIME_RE.match(e.get("observed_at", ""))]
    stats = [e["stats"] for e in evs if e["event"] == "engine.stats"]
    return {
        "events_by_code": dict(sorted(collections.Counter(e["event"] for e in evs).items())),
        "one_trace_id": len({e["trace_id"] for e in evs}) <= 1,
        "seq_strictly_increasing": all(b > a for a, b in zip(seqs, seqs[1:])),
        "time_format_ok": not bad_time,
        "attempts": attempts,
        "objects": objects,
        "derived_counters": derive(evs),
        "engine_stats_last": {k: v for k, v in (stats[-1] if stats else {}).items() if k not in VOLATILE_STATS},
        "errors": errors,
        "http_requests_seen": dict(sorted(http_sig.items())),
        "http_retries_seen": dict(sorted(retries.items())),
        "timing_fields": timing_fields,
        "unclassified_engine_messages": sorted({"%s %s" % (e["level"], e.get("source_loc")) for e in evs if e["event"] == "engine.message"}),
        "fields_present": sorted({k for e in evs for k in e} - VOLATILE_KEYS),
        "collector_counters": dict(sorted(sum((collections.Counter(e.get("counters", {})) for e in evs
                                                if e["event"] == "attempt.finished"), collections.Counter()).items())),
        "sample_events": {code: json.loads(min(sample_of(e) for e in evs if e["event"] == code))
                          for code in sorted({e["event"] for e in evs})},
        "secrets_saved": secrets_in([open(r["events_file"]).read()] if os.path.exists(r["events_file"]) else []),
        "secrets_seen_in_raw_stream": {name: r["attempts"].get("raw_hits", {}).get(v, 0) for name, v in sorted(CANARY.items())
                                       if r["attempts"].get("raw_hits", {}).get(v, 0)},
    }


def run_one(name, fn, engine, typed, mode):
    sb = Sandbox(engine, typed)
    try:
        steps = fn(sb, mode)
        out = []
        for label, r in steps:
            f = {"step": label, "wrapper_rc": r["rc"], "wrapper_messages": classify_stdout(r["stdout"]),
                 "sync_state": r["state"], "truth": truth_facts(r["truth"])}
            if mode == "current":
                f["rclone_log_markers"] = log_markers(r["rclone_log"])
                f["secrets_saved"] = secrets_in([r["rclone_log"], json.dumps(r["state"])])
            else:
                f["collector"] = collect_facts(r)
            out.append(f)
        out_final = {"nas_tree": tree(sb.local), "disk_tree": tree(sb.remote)}
        return {"steps": out, "final": out_final}
    finally:
        sb.close()


def summary_facts(all_res):
    """Сводные выводы README, пересчитанные из фактов сценариев (а не записанные руками)."""
    def key(r):
        s = r["collect"]["steps"][-1]
        c = s["collector"]
        return [c["objects"], r["collect"]["final"], s["wrapper_rc"], c["attempts"], c["derived_counters"]]
    out = {"scenarios": 0, "ext_equals_stock": [], "ext_differs_from_stock": [], "current_counters_wrong": {}}
    for (en, name), res in sorted(all_res.items()):
        if en != "stock":
            continue
        out["scenarios"] += 1
        ext = all_res.get(("ext", name))
        if ext:
            (out["ext_equals_stock"] if key(res) == key(ext) else out["ext_differs_from_stock"]).append(name)
        cur = res.get("current", {}).get("steps", [{}])[-1].get("sync_state")
        if cur and cur.get("counters"):
            g = res["collect"]["steps"][-1]["collector"]["derived_counters"].get
            # Та же семантика полей, что у count_run_transfers, но по подтверждённым результатам.
            exp = {"sent": g("add_nas_to_disk", 0) + g("update_nas_to_disk", 0),
                   "received": g("add_disk_to_nas", 0) + g("update_disk_to_nas", 0),
                   "modified": g("update_nas_to_disk", 0) + g("update_disk_to_nas", 0),
                   "deleted": g("delete_nas", 0) + g("delete_disk", 0)}
            if exp != cur["counters"]:
                out["current_counters_wrong"][name] = {"sync_state_2_1_3": cur["counters"], "confirmed": exp}
    out["current_counters_wrong_count"] = len(out["current_counters_wrong"])
    return out


def canary_values_found(obj):
    blob = json.dumps(obj, ensure_ascii=False)
    return [k for k, v in CANARY.items() if v in blob]


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("cmd", choices=("check", "update", "run"))
    ap.add_argument("--engine", choices=("stock", "ext", "all"), default="all")
    ap.add_argument("--only", action="append")
    a = ap.parse_args()
    engines = []
    if a.engine in ("stock", "all"):
        p, ver = ensure_stock()
        engines += [("stock", p, False, ("current", "collect"))]
    if a.engine in ("ext", "all"):
        engines += [("ext", ensure_ext(), True, ("collect",))]
    rc = 0
    if a.engine in ("ext", "all") and not a.only:
        text = json.dumps(build_facts(ensure_stock()[0]), ensure_ascii=False, indent=1, sort_keys=True) + "\n"
        path = os.path.join(RESULTS, "ext", "build.json")
        rc |= emit_result(a.cmd, path, text, "ext/build")
    all_res = {}
    for ename, epath, typed, modes in engines:
        for name, doc, fn, with_current in SCENARIOS:
            if a.only and name not in a.only:
                continue
            res = {"scenario": name, "description": doc, "engine": ename}
            for mode in modes:
                if mode == "current" and not with_current:
                    continue
                res[mode] = run_one(name, fn, epath, typed, mode)
            leaked = canary_values_found(res)
            assert not leaked, "canary in results: %s" % leaked
            all_res[(ename, name)] = res
            text = json.dumps(res, ensure_ascii=False, indent=1, sort_keys=True) + "\n"
            path = os.path.join(RESULTS, ename, name + ".json")
            rc |= emit_result(a.cmd, path, text, "%s/%s" % (ename, name))
    if a.engine == "all" and not a.only:
        text = json.dumps(summary_facts(all_res), ensure_ascii=False, indent=1, sort_keys=True) + "\n"
        rc |= emit_result(a.cmd, os.path.join(RESULTS, "summary.json"), text, "summary")
    sys.exit(rc)


def emit_result(cmd, path, text, label):
    if cmd == "update":
        os.makedirs(os.path.dirname(path), exist_ok=True)
        open(path, "w", encoding="utf-8").write(text)
        print("written", os.path.relpath(path, ROOT), flush=True)
        return 0
    if cmd == "check":
        old = open(path, encoding="utf-8").read() if os.path.exists(path) else None
        if old == text:
            print("ok      %s" % label, flush=True)
            return 0
        print("DIFFERS %s" % label)
        import difflib
        sys.stdout.writelines(difflib.unified_diff((old or "").splitlines(True), text.splitlines(True), "results", "now", n=1))
        sys.stdout.flush()
        return 1
    print(text, flush=True)
    return 0


if __name__ == "__main__":
    main()
