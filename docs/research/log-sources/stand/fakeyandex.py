#!/usr/bin/env python3
"""Стенд для опытов задачи 1 (docs/task-log.md): HTTP-прокси + подмена TLS + поддельный API Яндекс Диска.

Только для исследования на машине разработчика, в пакет не входит. Сеть наружу не используется:
rclone ходит через HTTPS_PROXY на этот процесс, прокси принимает CONNECT к хостам Яндекса,
сам завершает TLS сертификатом тестового CA и отвечает как API. Хранилище «Диска» — обычный
каталог, поэтому итог синхронизации можно сверить с файлами.

Режимы прокси (proxy_mode): mitm | refuse (403 на CONNECT) | auth (407) | hang (не отвечает на CONNECT).
Сбои (faults) задаются правилами в конфиге, см. State.match_fault. Истина стенда пишется в truth_log (JSONL):
что реально пришло в сеть, каким статусом ответили и какой сбой применён. В истину не попадают
секреты: подпись временных адресов, заголовок Authorization и тело запроса токена не записываются.
"""
import argparse
import fnmatch
import hashlib
import http.server
import json
import os
import shutil
import socketserver
import ssl
import subprocess
import threading
import time
import urllib.parse

HOSTS = {
    "cloud-api.yandex.com": "api",
    "oauth.yandex.com": "oauth",
    "uploader1j.disk.yandex.net": "upload",
    "downloader.disk.yandex.ru": "download",
}
API_PREFIX = "/v1/disk"


def make_tls(workdir):
    """Одноразовый тестовый CA и серверный сертификат на все хосты стенда (ключи живут только в workdir)."""
    ca_key, ca_pem = os.path.join(workdir, "ca.key"), os.path.join(workdir, "ca.pem")
    key, csr, pem = (os.path.join(workdir, n) for n in ("leaf.key", "leaf.csr", "leaf.pem"))
    ext = os.path.join(workdir, "leaf.ext")
    run = lambda *a: subprocess.run(a, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    run("openssl", "req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1", "-nodes",
        "-keyout", ca_key, "-out", ca_pem, "-days", "2", "-subj", "/CN=yd-log-lab test CA",
        "-addext", "basicConstraints=critical,CA:TRUE", "-addext", "keyUsage=critical,keyCertSign,cRLSign")
    run("openssl", "req", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1", "-nodes",
        "-keyout", key, "-out", csr, "-subj", "/CN=cloud-api.yandex.com")
    with open(ext, "w") as f:
        f.write("subjectAltName=" + ",".join("DNS:" + h for h in HOSTS) + "\n")
        f.write("basicConstraints=CA:FALSE\nkeyUsage=digitalSignature\nextendedKeyUsage=serverAuth\n")
    run("openssl", "x509", "-req", "-in", csr, "-CA", ca_pem, "-CAkey", ca_key, "-CAcreateserial",
        "-out", pem, "-days", "2", "-extfile", ext)
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(pem, key)
    ctx.set_alpn_protocols(["http/1.1"])
    return ctx, ca_pem


class State:
    def __init__(self, cfg):
        self.cfg = cfg
        self.root = cfg["remote_root"]
        self.lock = threading.Lock()
        self.seq = 0
        self.tunnels = 0
        self.props_file = os.path.join(cfg["workdir"], "props.json")
        self.props = {}       # disk path -> custom_properties (переживает перезапуск стенда)
        if os.path.exists(self.props_file) and not cfg.get("drop_props"):
            self.props = json.load(open(self.props_file, encoding="utf-8"))
        self.uploads = {}     # upload id -> disk path
        self.downloads = {}   # download id -> disk path
        self.ids = 0
        self.rules = [dict(r, _seen=0, _used=0) for r in cfg.get("faults", [])]
        self.truth = open(cfg["truth_log"], "a", encoding="utf-8")

    def next_id(self):
        with self.lock:
            self.ids += 1
            return "%06d" % self.ids

    def save_props(self):
        with self.lock:
            with open(self.props_file + ".tmp", "w", encoding="utf-8") as f:
                json.dump(self.props, f, ensure_ascii=False, sort_keys=True)
            os.replace(self.props_file + ".tmp", self.props_file)

    def record(self, **ev):
        with self.lock:
            self.seq += 1
            ev = dict(n=self.seq, **ev)
            self.truth.write(json.dumps(ev, ensure_ascii=False, sort_keys=True) + "\n")
            self.truth.flush()

    def match_fault(self, host, method, op, dpath):
        """Первое подходящее правило: skip — пропустить N совпадений, times — сколько применить (-1 всегда)."""
        with self.lock:
            for r in self.rules:
                if r.get("host", "*") not in ("*", host) or r.get("method", "*") not in ("*", method):
                    continue
                if r.get("op", "*") not in ("*", op) or not fnmatch.fnmatch(disk_rel(dpath) or "", r.get("path", "*")):
                    continue
                r["_seen"] += 1
                if r["_seen"] <= r.get("skip", 0):
                    continue
                times = r.get("times", 1)
                if times != -1 and r["_used"] >= times:
                    continue
                r["_used"] += 1
                return r
        return None


def disk_rel(dpath):
    """disk:/a/b/ -> /a/b (так же пишется в истину и сравнивается с path в правилах сбоев)."""
    if dpath is None:
        return None
    rel = dpath[len("disk:"):] if dpath.startswith("disk:") else dpath
    return "/" + rel.strip("/")


def rfc3339(ts):
    return time.strftime("%Y-%m-%dT%H:%M:%S+00:00", time.gmtime(ts))


def md5_of(p):
    h = hashlib.md5()
    with open(p, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


class ApiHandler(http.server.BaseHTTPRequestHandler):
    """Запросы внутри TLS-туннеля. Хост берётся из CONNECT, а не из заголовка Host."""
    protocol_version = "HTTP/1.1"
    server_version = "nginx"
    sys_version = ""

    def __init__(self, sock, addr, server, st, host, tunnel):
        self.st, self.host, self.tunnel, self.req_no = st, host, tunnel, 0
        super().__init__(sock, addr, server)

    def log_message(self, *a):
        pass

    # --- helpers -------------------------------------------------------------
    def body(self):
        if self.headers.get("Transfer-Encoding", "").lower() == "chunked":
            out = b""
            while True:
                size = int(self.rfile.readline().strip().split(b";")[0], 16)
                if size == 0:
                    self.rfile.readline()
                    return out
                out += self.rfile.read(size)
                self.rfile.readline()
        n = int(self.headers.get("Content-Length") or 0)
        return self.rfile.read(n) if n else b""

    def send_json(self, code, obj, extra=None):
        data = json.dumps(obj, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Yandex-Cloud-Request-ID", "lab-%s-%s" % (self.tunnel, self.req_no))
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(data)
        return code

    def api_error(self, code, name, desc):
        return self.send_json(code, {"error": name, "description": desc, "message": desc})

    def local(self, dpath):
        rel = dpath[len("disk:"):] if dpath.startswith("disk:") else dpath
        rel = "/" + rel.strip("/")
        if ".." in rel.split("/"):
            raise ValueError("bad path")
        return os.path.join(self.st.root, rel.lstrip("/")), rel

    def resource(self, p, rel):
        stt = os.stat(p)
        name = os.path.basename(rel.rstrip("/")) or "disk"
        res = {"name": name, "path": "disk:" + rel, "created": rfc3339(stt.st_mtime),
               "modified": rfc3339(stt.st_mtime)}
        if os.path.isdir(p):
            res["type"] = "dir"
        else:
            res.update(type="file", size=stt.st_size, md5=md5_of(p), mime_type="application/octet-stream")
            props = self.st.props.get(rel)
            if props:
                res["custom_properties"] = props
        return res

    # --- dispatch ------------------------------------------------------------
    def handle_one_request(self):
        try:
            super().handle_one_request()
        except (ConnectionError, ssl.SSLError):
            self.close_connection = True

    def do_any(self):
        self.req_no += 1
        u = urllib.parse.urlsplit(self.path)
        q = dict(urllib.parse.parse_qsl(u.query, keep_blank_values=True))
        op, dpath = self.classify(u.path, q)
        fault = self.st.match_fault(self.host, self.command, op, dpath)
        status, note = None, None
        params = sorted(k for k in q if k not in ("path", "sign"))
        if fault:
            note = fault.get("name") or fault.get("action", "status")
            act = fault.get("action", "status")
            if act == "hang":
                # Запись — до паузы: стенд могут остановить раньше, чем пауза закончится.
                self.st.record(kind="http", tunnel=self.tunnel, host=self.host, method=self.command, op=op,
                               path=disk_rel(dpath), params=params, status="hang", fault=note)
                time.sleep(fault.get("seconds", 30))
                self.close_connection = True
                return
            elif act == "reset":
                if fault.get("after_bytes") is not None and self.command == "PUT":
                    self.rfile.read(fault["after_bytes"])
                self.connection.close()
                self.close_connection = True
                status = "reset"
            else:
                if self.command in ("PUT", "PATCH", "POST"):
                    self.body()
                status = self.send_json(fault.get("status", 500), fault.get("body", {}), fault.get("headers"))
        else:
            try:
                status = self.serve(op, u, q, dpath)
            except ValueError:
                status = self.api_error(400, "FieldValidationError", "bad path")
        self.st.record(kind="http", tunnel=self.tunnel, host=self.host, method=self.command, op=op,
                       path=disk_rel(dpath), params=params, status=status, fault=note)

    do_GET = do_PUT = do_PATCH = do_DELETE = do_POST = do_any

    def classify(self, path, q):
        if self.host == "oauth":
            return "token", None
        if self.host == "upload":
            return "upload.put", self.st.uploads.get(path.rsplit("/", 1)[-1])
        if self.host == "download":
            return "download.get", self.st.downloads.get(path.rsplit("/", 1)[-1])
        sub = path[len(API_PREFIX):] if path.startswith(API_PREFIX) else path
        dp = q.get("path")
        table = {("GET", "/resources"): "resources.list" if "limit" in q else "resources.get",
                 ("PUT", "/resources"): "mkdir", ("DELETE", "/resources"): "delete",
                 ("PATCH", "/resources"): "patch", ("GET", "/resources/upload"): "upload.href",
                 ("GET", "/resources/download"): "download.href", ("GET", "/"): "about", ("GET", ""): "about"}
        return table.get((self.command, sub), "unknown"), dp

    def serve(self, op, u, q, dpath):
        st = self.st
        if op == "token":
            self.body()  # тело содержит refresh token: не читать в истину и не записывать
            mode = st.cfg.get("token_mode", "invalid_grant")
            if mode == "ok":
                return self.send_json(200, {"access_token": st.cfg["canary"]["access2"], "token_type": "bearer",
                                            "expires_in": 31536000, "refresh_token": st.cfg["canary"]["refresh"]})
            return self.send_json(400, {"error": "invalid_grant",
                                        "error_description": "Invalid refresh token " + st.cfg["canary"]["oauth_echo"]})
        if op == "about":
            return self.send_json(200, {"total_space": 10 << 30, "used_space": 1 << 20, "trash_size": 0})
        if op == "upload.put":
            if not dpath:
                return self.api_error(404, "NotFound", "upload target expired")
            data = self.body()
            p, rel = self.local(dpath)
            with open(p, "wb") as f:
                f.write(data)
            st.props.pop(rel, None)
            st.save_props()
            self.send_response(201)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return 201
        if op == "download.get":
            if not dpath:
                return self.api_error(404, "NotFound", "download link expired")
            p, _ = self.local(dpath)
            with open(p, "rb") as f:
                data = f.read()
            self.send_response(200)
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
            return 200
        if dpath is None:
            return self.api_error(400, "FieldValidationError", "path is required")
        p, rel = self.local(dpath)
        parent = os.path.dirname(p.rstrip("/"))
        if op in ("resources.get", "resources.list"):
            if not os.path.exists(p):
                return self.api_error(404, "DiskNotFoundError", "Resource not found.")
            res = self.resource(p, rel)
            if res["type"] == "dir":
                names = sorted(os.listdir(p))
                limit = int(q.get("limit", 20))
                offset = int(q.get("offset", 0))
                items = [self.resource(os.path.join(p, n), rel.rstrip("/") + "/" + n) for n in names[offset:offset + limit]]
                res["_embedded"] = {"items": items, "limit": limit, "offset": offset, "total": len(names),
                                    "path": "disk:" + rel, "sort": ""}
            return self.send_json(200, res)
        if op == "mkdir":
            if os.path.isdir(p):
                return self.api_error(409, "DiskPathPointsToExistentDirectoryError", "Specified path points to existent directory.")
            if not os.path.isdir(parent):
                return self.api_error(409, "DiskPathDoesntExistsError", "Specified path doesn't exists.")
            os.mkdir(p)
            return self.send_json(201, {"href": "https://cloud-api.yandex.com/v1/disk/resources?path=x", "method": "GET", "templated": False})
        if op == "delete":
            if not os.path.exists(p):
                return self.api_error(404, "DiskNotFoundError", "Resource not found.")
            shutil.rmtree(p) if os.path.isdir(p) else os.remove(p)
            st.props.pop(rel, None)
            st.save_props()
            self.send_response(204)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return 204
        if op == "patch":
            body = json.loads(self.body() or b"{}")
            if not os.path.exists(p):
                return self.api_error(404, "DiskNotFoundError", "Resource not found.")
            st.props.setdefault(rel, {}).update(body.get("custom_properties", {}))
            st.save_props()
            return self.send_json(200, self.resource(p, rel))
        if op == "upload.href":
            if os.path.exists(p) and q.get("overwrite") != "true":
                return self.api_error(409, "DiskResourceAlreadyExistsError", "Resource already exists")
            if not os.path.isdir(parent):
                return self.api_error(409, "DiskPathDoesntExistsError", "Specified path doesn't exists.")
            uid = st.next_id()
            st.uploads[uid] = dpath
            href = "https://uploader1j.disk.yandex.net:443/upload-target/%s?sign=%s" % (uid, st.cfg["canary"]["sign"])
            return self.send_json(200, {"operation_id": "op" + uid, "href": href, "method": "PUT", "templated": False})
        if op == "download.href":
            if not os.path.isfile(p):
                return self.api_error(404, "DiskNotFoundError", "Resource not found.")
            did = st.next_id()
            st.downloads[did] = dpath
            href = "https://downloader.disk.yandex.ru/disk/%s?sign=%s" % (did, st.cfg["canary"]["sign"])
            return self.send_json(200, {"href": href, "method": "GET", "templated": False})
        return self.api_error(405, "MethodNotAllowed", "not emulated")


class ProxyHandler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass

    def do_CONNECT(self):
        st = self.server.st
        hostport = self.path
        hostname = hostport.rsplit(":", 1)[0]
        host = HOSTS.get(hostname, "other")
        mode = st.cfg.get("proxy_mode", "mitm")
        with st.lock:
            st.tunnels += 1
            tunnel = st.tunnels
        if host == "other":
            st.record(kind="connect", tunnel=tunnel, host=host, result="403-unknown-host")
            self.send_error(403)
            return
        if mode == "refuse":
            st.record(kind="connect", tunnel=tunnel, host=host, result="403")
            self.send_response(403, "Forbidden")
            self.send_header("Content-Length", "0")
            self.end_headers()
            self.close_connection = True
            return
        if mode == "auth":
            st.record(kind="connect", tunnel=tunnel, host=host, result="407")
            self.send_response(407, "Proxy Authentication Required")
            self.send_header("Proxy-Authenticate", 'Basic realm="lab"')
            self.send_header("Content-Length", "0")
            self.end_headers()
            self.close_connection = True
            return
        if mode == "hang":
            st.record(kind="connect", tunnel=tunnel, host=host, result="hang")
            time.sleep(st.cfg.get("hang_seconds", 30))
            self.close_connection = True
            return
        st.record(kind="connect", tunnel=tunnel, host=host, result="200")
        self.send_response(200, "Connection established")
        self.end_headers()
        self.wfile.flush()
        try:
            tls = self.server.tls.wrap_socket(self.connection, server_side=True)
        except (ssl.SSLError, OSError) as e:
            st.record(kind="tls", tunnel=tunnel, host=host, result="handshake-failed",
                      reason=type(e).__name__)
            self.close_connection = True
            return
        st.record(kind="tls", tunnel=tunnel, host=host, result="ok")
        try:
            ApiHandler(tls, self.client_address, self.server, st, host, tunnel)
        finally:
            try:
                tls.close()
            except OSError:
                pass
        self.close_connection = True


class Server(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", required=True)
    cfg = json.load(open(ap.parse_args().config, encoding="utf-8"))
    os.makedirs(cfg["remote_root"], exist_ok=True)
    tls, ca_pem = make_tls(cfg["workdir"])
    srv = Server(("127.0.0.1", 0), ProxyHandler)
    srv.st, srv.tls = State(cfg), tls
    with open(cfg["ready_file"] + ".tmp", "w") as f:
        json.dump({"port": srv.server_address[1], "ca": ca_pem}, f)
    os.replace(cfg["ready_file"] + ".tmp", cfg["ready_file"])
    try:
        srv.serve_forever(poll_interval=0.1)
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
