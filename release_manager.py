#!/usr/bin/env python3
"""Loopback release console. The operator's SSH identity stays on this computer."""
import argparse
import base64
from contextlib import contextmanager
import http.server
from http.cookies import SimpleCookie
import json
from pathlib import Path
import re
import secrets
import subprocess
import tempfile
import threading
import time
import urllib.error
from urllib.parse import urlsplit

import github_gate as gate

ROOT = Path(__file__).resolve().parent
CONFIG = ROOT / "projects.local.json"
SHA = re.compile(r"[0-9a-f]{40}")
RELEASE = re.compile(r"[0-9a-f]{12}")
STAGE = re.compile(r"/var/tmp/verra-release\.[A-Za-z0-9]{8}")
MOVES = {"stage", "advance", "pause", "publish", "promote", "rollback"}
REQUIRED_JOBS = {"test", "test (/verravoile)"}


def command(args, **options):
    return subprocess.run(args, check=True, timeout=900, **options)


def capture(args, **options):
    return command(args, stdout=subprocess.PIPE, text=True, **options).stdout.strip()


def ssh(project, remote, **options):
    return command(["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", project["ssh"], remote], **options)


def verify_ci(project, sha, token=None):
    base = "/repos/" + project["repository"] + "/actions"
    result = gate.api(base + "/workflows/ci.yml/runs?event=push&branch=" + project["ref"] + "&head_sha=" + sha, token)
    runs = result["workflow_runs"]
    if not runs or runs[0]["head_sha"] != sha or runs[0]["conclusion"] != "success":
        raise ValueError("此 main 提交尚未通过 GitHub CI")
    jobs = gate.api(base + "/runs/" + str(runs[0]["id"]) + "/jobs", token)["jobs"]
    passed = {job["name"] for job in jobs if job["conclusion"] == "success"}
    if not REQUIRED_JOBS <= passed:
        raise ValueError("默认路径与 /verravoile 必须同时通过 CI")
    return runs[0]["html_url"]


def remote(project, action, argument=""):
    argv = ["sudo", "-n", "/usr/bin/python3", "-", action, *argument.split()]
    options = {"input": (ROOT / "production.py").read_text(), "text": True,
               "stdout": subprocess.PIPE, "stderr": subprocess.PIPE}
    try:
        result = (command(argv, **options) if project.get("transport") == "local"
                  else ssh(project, " ".join(argv), **options))
    except subprocess.CalledProcessError as error:
        tail = (error.stderr or "").splitlines()
        raise ValueError(tail[-1][:300] if tail else "服务器发布操作失败") from error
    return json.loads(result.stdout)


@contextmanager
def source_archive(project, git, sha):
    if project.get("transport") == "local":
        directory = capture(["mktemp", "-d", "/var/tmp/verra-release.XXXXXXXX"])
    else:
        directory = capture(["ssh", "-o", "BatchMode=yes", project["ssh"],
                             "mktemp -d /var/tmp/verra-release.XXXXXXXX"])
    if not STAGE.fullmatch(directory):
        raise ValueError("服务器暂存目录格式无效")
    try:
        if project.get("transport") == "local":
            with (Path(directory) / "source.tar.gz").open("wb") as stream:
                command(git + ["archive", "--format=tar.gz", sha], stdout=stream)
        else:
            with tempfile.TemporaryDirectory() as temporary:
                asset = Path(temporary) / "source.tar.gz"
                with asset.open("wb") as stream:
                    command(git + ["archive", "--format=tar.gz", sha], stdout=stream)
                command(["scp", "-q", "-o", "BatchMode=yes", str(asset),
                         project["ssh"] + ":" + directory + "/source.tar.gz"])
        yield directory
    finally:
        if project.get("transport") == "local":
            (Path(directory) / "source.tar.gz").unlink(missing_ok=True)
            try:
                Path(directory).rmdir()
            except OSError:
                pass
        else:
            ssh(project, "rm -f -- " + directory + "/source.tar.gz; rmdir -- " + directory + " 2>/dev/null || true",
                stdout=subprocess.DEVNULL)


def stage(project, review, operator, token):
    sha = review["merge_sha"]
    repo = (ROOT / project["checkout"]).resolve()
    expected = {prefix + project["repository"] + ".git" for prefix in ("git@github.com:", "https://github.com/")}
    git = ["git", "-C", str(repo)]
    if capture(git + ["remote", "get-url", "origin"]) not in expected:
        raise ValueError("本地项目 origin 与发布配置不一致")
    command(git + ["fetch", "origin", project["ref"]], stdout=subprocess.DEVNULL)
    ref = capture(git + ["rev-parse", "origin/" + project["ref"]])
    if sha != ref:
        raise ValueError("新候选版本必须是当前 origin/main。旧版本请使用回滚。")
    verify_ci(project, sha, token)
    state = remote(project, "status")
    if state["stable"] == sha[:12]:
        raise ValueError("该版本已在线上")
    with source_archive(project, git, sha) as directory:
        metadata = {"pr": review["number"], "branch": review["branch"], "reviewHead": review["head"],
                    "reviewers": review["reviewers"], "operator": operator}
        encoded = base64.urlsafe_b64encode(json.dumps(metadata).encode()).decode().rstrip("=")
        return remote(project, "stage", " ".join((sha, directory, encoded)))


def execute(project, action, argument, token):
    operator = gate.require_admin(project, token)
    if action == "stage":
        if not re.fullmatch(r"[1-9][0-9]{0,9}", argument):
            raise ValueError("请先选择带 PR 的分支")
        review = gate.require_review(project, int(argument), token)
        return stage(project, review, operator, token)
    if action == "rollback":
        if not RELEASE.fullmatch(argument):
            raise ValueError("请选择服务器上已有的部署版本")
        return remote(project, action, argument)
    if action not in {"advance", "pause", "publish", "promote"} or argument:
        raise ValueError("无效的发布操作")
    if action != "pause":
        state = remote(project, "status")
        candidate = next((release for release in state["releases"] if release["id"] == state["candidate"]), None)
        if not candidate or not candidate.get("pr"):
            raise ValueError("请先选择已审批的分支并构建候选版本")
        gate.require_review(project, candidate["pr"], token, candidate)
    return remote(project, action)


class Console:
    def __init__(self, project, port, public_origin=None, base_path=""):
        self.project = project
        self.origin = public_origin or "http://127.0.0.1:" + str(port)
        self.base_path = base_path
        self.hosted = bool(public_origin)
        self.csrf = secrets.token_urlsafe(32)
        self.lock = threading.Lock()
        self.job = None
        self.sessions = {}

    def start(self, action, value, token):
        with self.lock:
            if self.job and self.job["running"]:
                raise ValueError("已有发布操作正在执行")
            self.job = {"action": action, "running": True, "message": "正在执行"}
            threading.Thread(target=self.work, args=(action, value, token), daemon=True).start()

    def work(self, action, value, token):
        try:
            state = execute(self.project, action, value, token)
            result = {"ok": True, "message": "操作完成", "state": state}
        except (ValueError, OSError, subprocess.SubprocessError, urllib.error.URLError) as error:
            print(type(error).__name__, str(error), flush=True)
            result = {"ok": False, "message": str(error)[:400]}
        with self.lock:
            self.job.update(result, running=False)


def handler_for(console):
    class Handler(http.server.BaseHTTPRequestHandler):
        def request_allowed(self):
            return self.headers.get("Host") == urlsplit(console.origin).netloc

        def reply(self, status, body, media="application/json; charset=utf-8", cookie=None):
            if not isinstance(body, str):
                body = json.dumps(body, ensure_ascii=False)
            content = body.encode()
            self.send_response(status)
            self.send_header("Content-Type", media)
            self.send_header("Content-Length", str(len(content)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            if cookie:
                self.send_header("Set-Cookie", cookie)
            self.send_header("Content-Security-Policy", "default-src 'none'; script-src 'self'; style-src 'unsafe-inline'; connect-src 'self'; base-uri 'none'; frame-ancestors 'none'")
            self.end_headers()
            self.wfile.write(content)

        def route(self):
            if not self.path.startswith(console.base_path + "/"):
                return ""
            return self.path[len(console.base_path):]

        def session_key(self):
            cookies = SimpleCookie()
            cookies.load(self.headers.get("Cookie", ""))
            value = cookies.get("verra_operator")
            return value.value if value else ""

        def token(self):
            with console.lock:
                session = console.sessions.get(self.session_key())
                if session and session["expires"] > time.monotonic():
                    return session["token"]
            return None

        def cookie(self, token, expired=False):
            secure = "; Secure" if console.hosted else ""
            age = "; Max-Age=0" if expired else ""
            return f"verra_operator={token}; HttpOnly; SameSite=Strict; Path={console.base_path}/{secure}{age}"

        def hosted_access(self, token):
            if not console.hosted:
                return True
            key = self.session_key()
            with console.lock:
                session = console.sessions.get(key)
                if not token or not session:
                    return False
                if session["checked"] + 60 > time.monotonic():
                    return session["admin"]
            admin = gate.actor(console.project, token)["admin"]
            with console.lock:
                if console.sessions.get(key) is session:
                    session.update(admin=admin, checked=time.monotonic())
                    return admin
            return False

        def do_GET(self):
            if not self.request_allowed():
                return self.reply(403, {"error": "地址无效"})
            route = self.route()
            if route == "/":
                html = (ROOT / "index.html").read_text().replace("__CSRF__", console.csrf)
                html = html.replace("__BASE__", console.base_path).replace("__HOSTED__", str(console.hosted).lower())
                return self.reply(200, html, "text/html; charset=utf-8")
            if route == "/console.js":
                return self.reply(200, (ROOT / "console.js").read_text(), "text/javascript; charset=utf-8")
            try:
                token = self.token()
                if route == "/api/access":
                    return self.reply(200, gate.actor(console.project, token))
                if route.startswith("/api/") and not self.hosted_access(token):
                    return self.reply(403, {"error": "请先验证业务仓库管理员身份"})
                if route == "/api/branches":
                    return self.reply(200, gate.selectable_branches(console.project, token))
                match = re.fullmatch(r"/api/review/([1-9][0-9]{0,9})", route)
                if match:
                    return self.reply(200, gate.review_status(console.project, int(match[1]), token))
            except (ValueError, OSError, urllib.error.URLError) as error:
                return self.reply(502, {"error": "GitHub 检查失败：" + str(error)[:140]})
            if route == "/api/status":
                with console.lock:
                    job = dict(console.job) if console.job else None
                try:
                    state = None if job and job["running"] else remote(console.project, "status")
                    return self.reply(200, {"project": console.project["name"], "url": console.project["publicUrl"], "state": state, "job": job})
                except (OSError, ValueError, subprocess.SubprocessError):
                    return self.reply(502, {"error": "无法读取生产状态，请检查本机 SSH 连接"})
            return self.reply(404, {"error": "页面不存在"})

        def do_POST(self):
            if not self.request_allowed() or self.headers.get("Origin") != console.origin or not secrets.compare_digest(self.headers.get("X-CSRF-Token", ""), console.csrf):
                return self.reply(403, {"error": "请求来源无效"})
            route = self.route()
            if route not in {"/api/action", "/api/login", "/api/logout"} or self.headers.get_content_type() != "application/json":
                return self.reply(404, {"error": "无效请求"})
            try:
                size = int(self.headers.get("Content-Length", "0"))
                if not 0 < size <= 2048:
                    raise ValueError("请求大小无效")
                data = json.loads(self.rfile.read(size))
                if not isinstance(data, dict):
                    raise ValueError("请求格式无效")
                if route == "/api/login":
                    token = data.get("token")
                    if not isinstance(token, str) or not re.fullmatch(r"[A-Za-z0-9_]{20,300}", token):
                        raise ValueError("请输入有效的 GitHub Access Token")
                    identity = gate.actor(console.project, token)
                    if console.hosted and not identity["admin"]:
                        return self.reply(403, {"error": "此页面仅限业务仓库管理员"})
                    key = secrets.token_urlsafe(32)
                    with console.lock:
                        console.sessions = {k: v for k, v in console.sessions.items() if v["expires"] > time.monotonic()}
                        console.sessions.pop(self.session_key(), None)
                        console.sessions[key] = {"token": token, "expires": time.monotonic() + 8 * 3600,
                                                 "admin": identity["admin"], "checked": time.monotonic()}
                    return self.reply(200, identity, cookie=self.cookie(key))
                if route == "/api/logout":
                    with console.lock:
                        console.sessions.pop(self.session_key(), None)
                    return self.reply(200, {"ok": True}, cookie=self.cookie("", expired=True))
                token = self.token()
                if not token or not self.hosted_access(token):
                    return self.reply(403, {"error": "请先验证 GitHub 管理员身份"})
                action, value = data.get("action"), data.get("value", "")
                if not isinstance(action, str) or action not in MOVES or not isinstance(value, str):
                    raise ValueError("无效的发布操作")
                console.start(action, value, token)
                return self.reply(202, {"ok": True})
            except ValueError as error:
                return self.reply(400, {"error": str(error)})
            except (OSError, urllib.error.URLError):
                return self.reply(502, {"error": "GitHub 身份验证失败，请检查令牌的有效期和权限"})
    return Handler


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    if not CONFIG.is_file():
        parser.error("请从 projects.example.json 创建 projects.local.json")
    projects = json.loads(CONFIG.read_text())
    parser.add_argument("--project", choices=projects, default="verravoile-2")
    parser.add_argument("--port", type=int, default=3050)
    parser.add_argument("--public-origin", help="HTTPS origin forwarded by the reverse proxy")
    parser.add_argument("--base-path", default="")
    args = parser.parse_args()
    if args.public_origin and (not re.fullmatch(r"https://[A-Za-z0-9.-]+(?::[0-9]+)?", args.public_origin)
                               or not re.fullmatch(r"/[a-z0-9-]+", args.base_path)):
        parser.error("线上模式需要合法的 HTTPS origin 和独立的 base path")
    console = Console(projects[args.project], args.port, args.public_origin, args.base_path)
    print(console.origin, flush=True)
    with http.server.ThreadingHTTPServer(("127.0.0.1", args.port), handler_for(console)) as server:
        server.serve_forever()
