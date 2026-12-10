#!/usr/bin/env python3
"""Loopback release console. The operator's SSH identity stays on this computer."""
import argparse
import http.server
import json
import os
from pathlib import Path
import re
import secrets
import subprocess
import tempfile
import threading
import time
import urllib.error
import urllib.request

ROOT = Path(__file__).resolve().parent
CONFIG = ROOT / "projects.local.json"
SHA = re.compile(r"[0-9a-f]{40}")
RELEASE = re.compile(r"[0-9a-f]{12}")
STAGE = re.compile(r"/var/tmp/verra-release\.[A-Za-z0-9]{8}")
MOVES = {"stage", "advance", "pause", "publish", "rollback"}
REQUIRED_JOBS = {"test", "test (/verravoile)"}


def command(args, **options):
    return subprocess.run(args, check=True, timeout=900, **options)


def capture(args, **options):
    return command(args, stdout=subprocess.PIPE, text=True, **options).stdout.strip()


def ssh(project, remote, **options):
    return command(["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", project["ssh"], remote], **options)


def api(path):
    headers = {"Accept": "application/vnd.github+json", "User-Agent": "verra-release-manager"}
    if os.environ.get("VERRA_GITHUB_TOKEN"):
        headers["Authorization"] = "Bearer " + os.environ["VERRA_GITHUB_TOKEN"]
    with urllib.request.urlopen(urllib.request.Request("https://api.github.com" + path, headers=headers), timeout=15) as response:
        return json.load(response)


def verify_ci(project, sha):
    base = "/repos/" + project["repository"] + "/actions"
    result = api(base + "/workflows/ci.yml/runs?event=push&branch=" + project["ref"] + "&head_sha=" + sha)
    runs = result["workflow_runs"]
    if not runs or runs[0]["head_sha"] != sha or runs[0]["conclusion"] != "success":
        raise ValueError("此 main 提交尚未通过 GitHub CI")
    jobs = api(base + "/runs/" + str(runs[0]["id"]) + "/jobs")["jobs"]
    passed = {job["name"] for job in jobs if job["conclusion"] == "success"}
    if not REQUIRED_JOBS <= passed:
        raise ValueError("默认路径与 /verravoile 必须同时通过 CI")
    return runs[0]["html_url"]


def remote(project, action, argument=""):
    argv = "sudo -n /usr/bin/python3 - " + action
    if argument:
        argv += " " + argument
    try:
        result = ssh(project, argv, input=(ROOT / "production.py").read_text(),
                     text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    except subprocess.CalledProcessError as error:
        tail = (error.stderr or "").splitlines()
        raise ValueError(tail[-1][:300] if tail else "服务器发布操作失败") from error
    return json.loads(result.stdout)


def stage(project, sha):
    if not SHA.fullmatch(sha):
        raise ValueError("请填写完整的 40 位提交 SHA")
    repo = (ROOT / project["checkout"]).resolve()
    expected = "git@github.com:" + project["repository"] + ".git"
    git = ["git", "-C", str(repo)]
    if capture(git + ["remote", "get-url", "origin"]) != expected:
        raise ValueError("本地项目 origin 与发布配置不一致")
    command(git + ["fetch", "origin", project["ref"]], stdout=subprocess.DEVNULL)
    ref = capture(git + ["rev-parse", "origin/" + project["ref"]])
    if sha != ref:
        raise ValueError("新候选版本必须是当前 origin/main。旧版本请使用回滚。")
    verify_ci(project, sha)
    state = remote(project, "status")
    if state["stable"] == sha[:12]:
        raise ValueError("该版本已在线上")
    stage_dir = capture(["ssh", "-o", "BatchMode=yes", project["ssh"],
                         "mktemp -d /var/tmp/verra-release.XXXXXXXX"])
    if not STAGE.fullmatch(stage_dir):
        raise ValueError("服务器暂存目录格式无效")
    try:
        with tempfile.TemporaryDirectory() as directory:
            asset = Path(directory) / "source.tar.gz"
            with asset.open("wb") as stream:
                command(git + ["archive", "--format=tar.gz", sha], stdout=stream)
            command(["scp", "-q", "-o", "BatchMode=yes", str(asset),
                     project["ssh"] + ":" + stage_dir + "/source.tar.gz"])
        return remote(project, "stage", sha + " " + stage_dir)
    finally:
        ssh(project, "rm -f -- " + stage_dir + "/source.tar.gz; rmdir -- " + stage_dir + " 2>/dev/null || true",
            stdout=subprocess.DEVNULL)


def execute(project, action, argument):
    if action == "stage":
        return stage(project, argument)
    if action == "rollback":
        if not RELEASE.fullmatch(argument):
            raise ValueError("请选择服务器上已有的部署版本")
        return remote(project, action, argument)
    if action not in {"advance", "pause", "publish"} or argument:
        raise ValueError("无效的发布操作")
    return remote(project, action)


class Console:
    def __init__(self, project, port):
        self.project = project
        self.origin = "http://127.0.0.1:" + str(port)
        self.csrf = secrets.token_urlsafe(32)
        self.lock = threading.Lock()
        self.job = None

    def start(self, action, value):
        with self.lock:
            if self.job and self.job["running"]:
                raise ValueError("已有发布操作正在执行")
            self.job = {"action": action, "running": True, "message": "正在执行"}
            threading.Thread(target=self.work, args=(action, value), daemon=True).start()

    def work(self, action, value):
        try:
            state = execute(self.project, action, value)
            result = {"ok": True, "message": "操作完成", "state": state}
        except (ValueError, OSError, subprocess.SubprocessError, urllib.error.URLError) as error:
            print(type(error).__name__, str(error), flush=True)
            result = {"ok": False, "message": str(error)[:400]}
        with self.lock:
            self.job.update(result, running=False)


def handler_for(console):
    class Handler(http.server.BaseHTTPRequestHandler):
        def request_allowed(self):
            return self.headers.get("Host") == console.origin.removeprefix("http://")

        def reply(self, status, body, media="application/json; charset=utf-8"):
            if not isinstance(body, str):
                body = json.dumps(body, ensure_ascii=False)
            content = body.encode()
            self.send_response(status)
            self.send_header("Content-Type", media)
            self.send_header("Content-Length", str(len(content)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Content-Security-Policy", "default-src 'none'; script-src 'self'; style-src 'unsafe-inline'; connect-src 'self'; base-uri 'none'; frame-ancestors 'none'")
            self.end_headers()
            self.wfile.write(content)

        def do_GET(self):
            if not self.request_allowed():
                return self.reply(403, {"error": "地址无效"})
            if self.path == "/":
                html = (ROOT / "index.html").read_text().replace("__CSRF__", console.csrf)
                return self.reply(200, html, "text/html; charset=utf-8")
            if self.path == "/console.js":
                return self.reply(200, (ROOT / "console.js").read_text(), "text/javascript; charset=utf-8")
            if self.path == "/api/status":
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
            if self.path != "/api/action" or self.headers.get_content_type() != "application/json":
                return self.reply(404, {"error": "无效请求"})
            try:
                size = int(self.headers.get("Content-Length", "0"))
                if not 0 < size <= 2048:
                    raise ValueError("请求大小无效")
                data = json.loads(self.rfile.read(size))
                if not isinstance(data, dict):
                    raise ValueError("请求格式无效")
                action, value = data.get("action"), data.get("value", "")
                if not isinstance(action, str) or action not in MOVES or not isinstance(value, str):
                    raise ValueError("无效的发布操作")
                console.start(action, value)
                return self.reply(202, {"ok": True})
            except ValueError as error:
                return self.reply(400, {"error": str(error)})
    return Handler


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    if not CONFIG.is_file():
        parser.error("请从 projects.example.json 创建 projects.local.json")
    projects = json.loads(CONFIG.read_text())
    parser.add_argument("--project", choices=projects, default="verravoile-2")
    parser.add_argument("--port", type=int, default=3050)
    args = parser.parse_args()
    console = Console(projects[args.project], args.port)
    print(console.origin, flush=True)
    with http.server.ThreadingHTTPServer(("127.0.0.1", args.port), handler_for(console)) as server:
        server.serve_forever()
