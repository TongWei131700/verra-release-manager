#!/usr/bin/env python3
"""Loopback release console. The operator's SSH identity stays on this computer."""
import argparse
import base64
from contextlib import contextmanager
import http.server
from http.cookies import SimpleCookie
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import subprocess
import tempfile
import threading
import time
import urllib.error
import zipfile
from urllib.parse import parse_qs, urlsplit

import github_gate as gate
import github_actions as actions
from github_login import GitHubLogin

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


def verify_ci(project, sha, token=None, *, require_image=False):
    base = "/repos/" + project["repository"] + "/actions"
    result = gate.api(base + "/workflows/ci.yml/runs?event=push&branch=" + project["ref"] + "&head_sha=" + sha, token)
    runs = result["workflow_runs"]
    if not runs or runs[0]["head_sha"] != sha or runs[0]["conclusion"] != "success":
        raise ValueError("此 main 提交尚未通过 GitHub CI")
    jobs = gate.api(base + "/runs/" + str(runs[0]["id"]) + "/jobs", token)["jobs"]
    passed = {job["name"] for job in jobs if job["conclusion"] == "success"}
    if not REQUIRED_JOBS <= passed:
        raise ValueError("默认路径与 /verravoile 必须同时通过 CI")
    if require_image and "image-smoke" not in passed:
        raise ValueError("当前提交尚未通过 Docker 镜像验收")
    return runs[0]["html_url"]


def remote(project, action, argument=""):
    argv = ["sudo", "-n", "/usr/bin/python3", "-", action, *argument.split()]
    adapter = (ROOT / "production.py").read_text()
    compose = (ROOT / "production-compose.yml").read_text()
    source = "PRODUCTION_COMPOSE = " + repr(compose) + "\n"
    options = {"input": source + adapter, "text": True,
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


def verified_source(project, sha, token=None):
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
    return git


@contextmanager
def actions_source(sha):
    directory = capture(["mktemp", "-d", "/var/tmp/verra-release.XXXXXXXX"])
    if not STAGE.fullmatch(directory):
        raise ValueError("服务器暂存目录格式无效")
    folder = Path(directory)
    archive = folder / "source.tar.gz"
    try:
        command(["curl", "--fail", "--silent", "--show-error", "--location",
                 "--retry", "2", "--retry-max-time", "100", "--max-time", "45",
                 "--output", str(archive), f"https://codeload.github.com/{actions.REPOSITORY}/tar.gz/{sha}"])
        yield directory
    except subprocess.CalledProcessError as error:
        raise ValueError("无法从 GitHub 下载已通过 CI 的提交归档") from error
    finally:
        archive.unlink(missing_ok=True)
        folder.rmdir()


@contextmanager
def actions_image_archive(directory, run_id, sha, image):
    path = f"/repos/{actions.REPOSITORY}/actions/artifacts/{image['archiveId']}"
    token = image["archiveToken"]
    metadata = gate.api(path, token)
    workflow = metadata.get("workflow_run") or {}
    if (metadata.get("expired") is not False or metadata.get("name") != "verra-production-image"
            or str(workflow.get("id")) != run_id or workflow.get("head_sha") != sha
            or not 0 < (metadata.get("size_in_bytes") or 0) <= 536870912):
        raise ValueError("无法确认加密镜像与发起发布的工作流一致")
    folder = Path(directory)
    archive = folder / "image.zip"
    encrypted = folder / "image.cms"
    try:
        # curl drops Authorization when redirecting to GitHub's artifact storage host.
        command(["curl", "--config", "-", "--fail", "--silent", "--show-error", "--location",
                 "--max-time", "360", "--max-filesize", "536870912", "--output", str(archive),
                 "https://api.github.com" + path + "/zip"],
                input=f'header = "Authorization: Bearer {token}"\n', text=True)
        with zipfile.ZipFile(archive) as payload:
            files = payload.infolist()
            if len(files) != 1 or files[0].filename != "verra-image.cms" or not 0 < files[0].file_size <= 536870912:
                raise ValueError("加密镜像归档的内容不符合预期")
            with payload.open(files[0]) as source, encrypted.open("xb") as output:
                shutil.copyfileobj(source, output)
        yield
    except (subprocess.CalledProcessError, zipfile.BadZipFile) as error:
        raise ValueError("从 GitHub 下载加密镜像产物失败") from error
    finally:
        archive.unlink(missing_ok=True)
        encrypted.unlink(missing_ok=True)


def deploy_from_actions(project, run_id, attempt, sha, image=None):
    actions.require_owner_run(run_id, attempt, sha)
    ref = gate.api(f"/repos/{actions.REPOSITORY}/git/ref/heads/main")
    if ref["object"]["sha"] != sha:
        raise ValueError("只允许部署当前 main 提交")
    if image:
        verify_ci(project, sha, require_image=True)
        with actions_source(sha) as directory, actions_image_archive(directory, run_id, sha, image):
            return remote(project, "deploy-image", " ".join((
                sha, image["imageDigest"], directory, image["archiveSha"], image["imageId"])))
    verify_ci(project, sha)
    state = remote(project, "status")
    if state["stable"] == sha[:12]:
        return remote(project, "verify-actions", sha)
    with actions_source(sha) as directory:
        metadata = {"branch": "main", "actionsRun": run_id, "actionsAttempt": attempt}
        encoded = base64.urlsafe_b64encode(json.dumps(metadata).encode()).decode().rstrip("=")
        return remote(project, "deploy-actions", " ".join((sha, directory, encoded)))


def stage(project, review, operator, token):
    sha = review["merge_sha"]
    git = verified_source(project, sha, token)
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
    def __init__(self, project, port, public_origin=None, base_path="", github_login=None):
        self.project = project
        self.origin = public_origin or "http://127.0.0.1:" + str(port)
        self.base_path = base_path
        self.hosted = bool(public_origin)
        self.csrf = secrets.token_urlsafe(32)
        self.lock = threading.Lock()
        self.job = None
        self.sessions = {}
        self.github_login = github_login
        self.login_attempts = {}
        self.actions_jobs = {}

    def start(self, action, value, token):
        with self.lock:
            self.start_job({"action": action}, execute, self.project, action, value, token)

    def start_job(self, job, operation, *args):
        if self.job and self.job["running"]:
            raise ValueError("已有发布操作正在执行")
        job.update(running=True, message="正在执行")
        self.job = job
        threading.Thread(target=self.work, args=(job, operation, args), daemon=True).start()

    def start_actions(self, key, image=None):
        image_digest = image["imageDigest"] if image else None
        archive_id = image["archiveId"] if image else None
        with self.lock:
            if key in self.actions_jobs:
                if (self.actions_jobs[key]["imageDigest"], self.actions_jobs[key]["archiveId"]) != (image_digest, archive_id):
                    raise ValueError("同一工作流运行不能更换镜像摘要")
                return self.actions_result(key)
            job = {"action": "actions-deploy", "imageDigest": image_digest, "archiveId": archive_id}
            self.start_job(job, deploy_from_actions, self.project, *key, image)
            self.actions_jobs[key] = job
            if len(self.actions_jobs) > 30:
                del self.actions_jobs[next(iter(self.actions_jobs))]
            return self.actions_result(key)

    def actions_result(self, key, *, image=None):
        job = self.actions_jobs.get(key)
        if job is None or (image is not None and bool(job["imageDigest"]) != image):
            raise ValueError("未找到此 GitHub Actions 部署")
        return {field: job[field] for field in ("running", "message", "ok", "sha", "digest") if field in job}

    def work(self, job, operation, args):
        try:
            state = operation(*args)
            result = {"ok": True, "message": "部署完成，线上验收通过" if job["action"] == "actions-deploy" else "操作完成",
                      "state": state}
            if job.get("imageDigest"):
                release = state["docker"]["active"]
                result.update(sha=release["sha"], digest=release["digest"])
        except (ValueError, OSError, subprocess.SubprocessError, urllib.error.URLError) as error:
            print(type(error).__name__, str(error), flush=True)
            result = {"ok": False, "message": str(error)[:400]}
        with self.lock:
            job.update(result, running=False)


def handler_for(console):
    class Handler(http.server.BaseHTTPRequestHandler):
        def request_allowed(self):
            return self.headers.get("Host") == urlsplit(console.origin).netloc

        def log_request(self, code="-", size="-"):
            self.log_message("%s %s %s %s", self.command, self.path.partition("?")[0], code, size)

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
            path = self.path.partition("?")[0]
            if not path.startswith(console.base_path + "/"):
                return ""
            return path[len(console.base_path):]

        def cookie_value(self, name):
            cookies = SimpleCookie()
            cookies.load(self.headers.get("Cookie", ""))
            value = cookies.get(name)
            return value.value if value else ""

        def session_key(self):
            return self.cookie_value("verra_operator")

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

        def redirect(self, location, *cookies):
            self.send_response(303)
            self.send_header("Location", location)
            self.send_header("Cache-Control", "no-store")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("Content-Length", "0")
            for cookie in cookies:
                self.send_header("Set-Cookie", cookie)
            self.end_headers()

        def login_cookie(self, value, age):
            secure = "; Secure" if console.hosted else ""
            return (f"verra_github_state={value}; HttpOnly; SameSite=Lax; "
                    f"Path={console.base_path}/auth/github; Max-Age={age}{secure}")

        def login_result(self, result, *cookies):
            self.redirect(console.base_path + "/?login=" + result, self.login_cookie("", 0), *cookies)

        def github_callback_url(self):
            return console.origin + console.base_path + "/auth/github/callback"

        def start_github_login(self):
            if not console.github_login:
                return self.login_result("unconfigured")
            state = secrets.token_urlsafe(32)
            verifier = secrets.token_urlsafe(48)
            now = time.monotonic()
            with console.lock:
                console.login_attempts = {
                    key: attempt for key, attempt in console.login_attempts.items() if attempt[1] > now
                }
                console.login_attempts.pop(self.cookie_value("verra_github_state"), None)
                if len(console.login_attempts) >= 256:
                    return self.login_result("unavailable")
                console.login_attempts[state] = (verifier, now + 600)
            self.redirect(console.github_login.authorize_url(self.github_callback_url(), state, verifier),
                          self.login_cookie(state, 600))

        def complete_github_login(self):
            if not console.github_login:
                return self.login_result("unconfigured")
            try:
                params = parse_qs(self.path.partition("?")[2], max_num_fields=12)
            except ValueError:
                return self.login_result("expired")
            states = params.get("state", [])
            state = states[0] if len(states) == 1 else ""
            browser_state = self.cookie_value("verra_github_state")
            if not state or not secrets.compare_digest(state.encode(), browser_state.encode()):
                return self.login_result("expired")
            with console.lock:
                attempt = console.login_attempts.pop(state, None)
            if not attempt or attempt[1] <= time.monotonic():
                return self.login_result("expired")
            codes = params.get("code", [])
            if "error" in params or len(codes) != 1 or len(codes[0]) > 1024:
                return self.login_result("cancelled")
            try:
                token, lifetime = console.github_login.exchange(self.github_callback_url(), codes[0], attempt[0])
                identity = gate.actor(console.project, token)
            except (ValueError, OSError, urllib.error.URLError):
                return self.login_result("unavailable")
            if console.hosted and not identity["admin"]:
                return self.login_result("denied")
            self.login_result("success", self.new_session(token, lifetime, identity))

        def new_session(self, token, lifetime, identity):
            now = time.monotonic()
            key = secrets.token_urlsafe(32)
            with console.lock:
                console.sessions = {
                    session_key: session for session_key, session in console.sessions.items()
                    if session["expires"] > now
                }
                console.sessions.pop(self.session_key(), None)
                console.sessions[key] = {
                    "token": token, "expires": now + lifetime, "admin": identity["admin"], "checked": now,
                }
            return self.cookie(key)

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

        def actions_request(self, start, *, image=False):
            if (not console.hosted or console.project.get("transport") != "local"
                    or console.project.get("repository") != actions.REPOSITORY):
                return self.reply(404, {"error": "页面不存在"})
            try:
                key = actions.identity(self.headers.get("Authorization", ""))
            except (ValueError, OSError):
                return self.reply(403, {"error": "GitHub Actions 身份校验失败"})
            try:
                if start:
                    size = int(self.headers.get("Content-Length", "0"))
                    if not (0 < size <= 4800 if image else size == 0):
                        return self.reply(400, {"error": "镜像请求格式无效"})
                    data = json.loads(self.rfile.read(size)) if size else {}
                    if image:
                        formats = {"imageDigest": r"sha256:[0-9a-f]{64}", "imageId": r"sha256:[0-9a-f]{64}",
                                   "archiveId": r"[1-9][0-9]{0,19}", "archiveSha": r"[0-9a-f]{64}",
                                   "archiveToken": r"[A-Za-z0-9_.-]{20,4096}"}
                        if not isinstance(data, dict) or data.keys() != formats.keys() or any(
                                not isinstance(data[key], str) or not re.fullmatch(pattern, data[key])
                                for key, pattern in formats.items()):
                            return self.reply(400, {"error": "加密镜像参数格式无效"})
                    return self.reply(202, console.start_actions(key, data if image else None))
                with console.lock:
                    result = console.actions_result(key, image=image)
                return self.reply(200, result)
            except ValueError as error:
                return self.reply(409 if start else 404, {"error": str(error)})

        def do_GET(self):
            if not self.request_allowed():
                return self.reply(403, {"error": "地址无效"})
            route = self.route()
            if route in ("/api/actions/deploy", "/api/actions/deploy-image"):
                return self.actions_request(False, image=route.endswith("-image"))
            if route == "/auth/github":
                return self.start_github_login()
            if route == "/auth/github/callback":
                return self.complete_github_login()
            if route == "/":
                html = (ROOT / "index.html").read_text().replace("__CSRF__", console.csrf)
                html = html.replace("__BASE__", console.base_path).replace("__HOSTED__", str(console.hosted).lower())
                html = html.replace("__GITHUB_LOGIN__", str(bool(console.github_login)).lower())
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
            route = self.route()
            if self.request_allowed() and route in ("/api/actions/deploy", "/api/actions/deploy-image"):
                return self.actions_request(True, image=route.endswith("-image"))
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
                    if console.github_login:
                        return self.reply(404, {"error": "请使用 GitHub 登录"})
                    token = data.get("token")
                    if not isinstance(token, str) or not re.fullmatch(r"[A-Za-z0-9_]{20,300}", token):
                        raise ValueError("请输入有效的 GitHub Access Token")
                    identity = gate.actor(console.project, token)
                    if console.hosted and not identity["admin"]:
                        return self.reply(403, {"error": "此页面仅限业务仓库管理员"})
                    return self.reply(200, identity, cookie=self.new_session(token, 8 * 3600, identity))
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
                return self.reply(502, {"error": "GitHub 身份验证失败，请重新登录"})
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
    client_id = os.environ.get("VERRA_GITHUB_APP_CLIENT_ID")
    client_secret = os.environ.get("VERRA_GITHUB_APP_CLIENT_SECRET")
    if bool(client_id) != bool(client_secret):
        parser.error("请同时配置 GitHub App Client ID 和 Client Secret")
    github_login = GitHubLogin(client_id, client_secret) if client_id else None
    console = Console(projects[args.project], args.port, args.public_origin, args.base_path, github_login)
    print(console.origin, flush=True)
    with http.server.ThreadingHTTPServer(("127.0.0.1", args.port), handler_for(console)) as server:
        server.serve_forever()
