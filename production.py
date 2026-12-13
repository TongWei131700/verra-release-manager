#!/usr/bin/env python3
"""2.0 production adapter, streamed over the existing operator SSH connection."""
import base64
import copy
from contextlib import contextmanager
import fcntl
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.error
import urllib.request

BASE = Path("/opt/verravoile-2")
RELEASES = BASE / "releases"
CURRENT = BASE / "current"
STATE = BASE / "release-manager.json"
STATIC = BASE / "release-static"
NGINX_MAP = Path("/etc/nginx/conf.d/verravoile-2-release.conf")
NGINX_PROXY = Path("/etc/nginx/snippets/verravoile-2-proxy.inc")
NGINX_ROUTE = Path("/etc/nginx/snippets/verravoile-2-preview.conf")
ACCESS = Path("/var/log/nginx/verravoile-2-release.log")
STABLE = "verravoile-2.service"
CANARY = "verravoile-2-release-canary.service"
STEPS = (5, 25, 50)
MIN_SAMPLES = 20
RELEASE_ID = re.compile(r"[0-9a-f]{12}")
SHA = re.compile(r"[0-9a-f]{40}")
STAGE_PATH = re.compile(r"/var/tmp/verra-release\.[A-Za-z0-9]{8}")
PUBLIC = "https://www.europewedding.cn"
BASELINE = {
    "9bb9cdc8b363": "daily/0.0.4", "6f90bf69b28a": "daily/0.0.3",
    "1bc84f031a58": "daily/0.0.2", "4785b82d955c": "初始预览",
}
# Includes 2.0 only. Static paths are shared because old tabs may still request old build hashes.
STATIC_LOCATION = """
location ^~ /verravoile/_next/static/ {
    alias /opt/verravoile-2/release-static/;
    add_header Cache-Control "public, max-age=31536000, immutable";
}
"""


def run(*args, **options):
    return subprocess.run(args, check=True, timeout=options.pop("timeout", 120), stdout=sys.stderr, **options)


def capture(*args):
    return subprocess.check_output(args, text=True, timeout=30).strip()


def atomic(path, text, mode=0o644):
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as stream:
        staged = Path(stream.name)
        try:
            stream.write(text.encode())
            stream.flush()
            os.fchmod(stream.fileno(), mode)
            os.fsync(stream.fileno())
            staged.replace(path)
        finally:
            staged.unlink(missing_ok=True)


def read_state():
    stable = CURRENT.resolve(strict=True).name
    if not STATE.exists():
        return {"stable": stable, "candidate": None, "percent": 0, "since": 0, "releases": {}, "history": []}
    state = json.loads(STATE.read_text())
    if state["stable"] != stable:
        raise ValueError("current 已被外部发布流程修改，需先同步发布状态")
    return state


def event(state, action, target):
    state["history"] = (state["history"] + [{"at": int(time.time()), "action": action,
        "target": target, "percent": state["percent"]}])[-100:]
    atomic(STATE, json.dumps(state, ensure_ascii=False, indent=2) + "\n")


def metrics(since):
    count = failed = 0
    if since:
        try:
            with ACCESS.open() as stream:
                for line in stream:
                    parts = line.split(maxsplit=3)
                    if len(parts) != 4:
                        continue
                    stamp, cohort, status, upstream = parts
                    try:
                        if float(stamp) < since or cohort != "verra2_release_canary":
                            continue
                        count += 1
                        failed += int(status.startswith("5") or any(
                            code.strip().startswith("5") for code in upstream.split(",")))
                    except ValueError:
                        continue
        except FileNotFoundError:
            pass
    return {"requests": count, "errors": failed, "minimum": MIN_SAMPLES}


def status(state):
    releases = []
    for path in sorted(RELEASES.iterdir(), key=lambda value: value.stat().st_mtime, reverse=True):
        if (path.name in BASELINE or state["releases"].get(path.name, {}).get("ready")) and (path / ".next/BUILD_ID").is_file():
            releases.append({"id": path.name, "branch": BASELINE.get(path.name), **state["releases"].get(path.name, {})})
    docker = state.get("docker", {})
    active = docker.get("active")
    for item in (active, docker.get("previous")):
        if item:
            releases.insert(0, {"id": item["sha"][:12], "branch": "main · Docker", "ready": True, **item})
    stable = active["sha"][:12] if active else state["stable"]
    return {**state, "stable": stable, "releases": releases, "metrics": metrics(state["since"])}


def nginx_map(percent, stable_port=3100):
    if percent not in (0, *STEPS, 100) or stable_port not in (3100, *DOCKER_PORTS):
        raise ValueError("不支持的放量比例")
    if percent in (0, 100):
        target = "stable" if percent == 0 else "canary"
        split = f'map $remote_addr $verra2_release_target {{ default verra2_release_{target}; }}'
    else:
        split = f"""split_clients "${{remote_addr}}verravoile2" $verra2_release_target {{
    {percent}% verra2_release_canary;
    * verra2_release_stable;
}}"""
    return """# Managed by verra-release-manager. HTTP context only.
upstream verra2_release_stable { server 127.0.0.1:3100; }
upstream verra2_release_canary {
    server 127.0.0.1:3102 max_fails=1 fail_timeout=5s;
    server 127.0.0.1:3100 backup;
}
log_format verra2_release '$msec $verra2_release_target $status $upstream_status';
""".replace("127.0.0.1:3100", f"127.0.0.1:{stable_port}") + split + "\n"


def configure_traffic(percent, *, stable_port=3100):
    previous = {path: path.read_text() if path.exists() else None for path in (NGINX_MAP, NGINX_PROXY, NGINX_ROUTE)}
    proxy = previous[NGINX_PROXY]
    route = previous[NGINX_ROUTE]
    if proxy is None or route is None or "proxy_pass " not in proxy:
        raise ValueError("2.0 原有 Nginx 配置不符合预期")
    if "location ^~ /verravoile/_next/static/" not in route:
        route = STATIC_LOCATION + route
    proxy = proxy.replace("proxy_pass http://127.0.0.1:3100;", "proxy_pass http://$verra2_release_target;")
    if "proxy_pass http://$verra2_release_target;" not in proxy:
        raise ValueError("未找到可迁移的 2.0 上游")
    if "verravoile-2-release.log" not in proxy:
        proxy += "access_log /var/log/nginx/verravoile-2-release.log verra2_release;\n"
        proxy += "proxy_next_upstream error timeout http_502 http_503 http_504;\n"
    try:
        for path, value in ((NGINX_MAP, nginx_map(percent, stable_port)), (NGINX_PROXY, proxy), (NGINX_ROUTE, route)):
            atomic(path, value)
        run("/usr/sbin/nginx", "-t")
        run("systemctl", "reload", "nginx")
    except Exception:
        for path, value in previous.items():
            if value is None:
                path.unlink(missing_ok=True)
            else:
                atomic(path, value)
        run("/usr/sbin/nginx", "-t")
        run("systemctl", "reload", "nginx")
        raise


def digest(path):
    with path.open("rb") as stream:
        checksum = hashlib.sha256()
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            checksum.update(chunk)
        return checksum.digest()


def share_static(release):
    source = release / ".next/static"
    if not source.is_dir():
        raise ValueError("发布版本缺少 Next.js 静态资源")
    STATIC.mkdir(mode=0o755, exist_ok=True)
    images = [path for path in source.rglob("*") if path.is_file()]
    for path in images:
        dest = STATIC / path.relative_to(source)
        if path.is_symlink() or (dest.exists() and digest(path) != digest(dest)):
            raise ValueError("静态资源路径存在跨版本冲突")
    for path in images:
        dest = STATIC / path.relative_to(source)
        if not dest.exists():
            dest.parent.mkdir(parents=True, exist_ok=True, mode=0o755)
            with tempfile.NamedTemporaryFile(dir=dest.parent, delete=False) as temporary:
                stage = Path(temporary.name)
                try:
                    with path.open("rb") as original:
                        shutil.copyfileobj(original, temporary)
                    temporary.flush()
                    os.fchmod(temporary.fileno(), 0o644)
                    stage.replace(dest)
                finally:
                    stage.unlink(missing_ok=True)


def healthy(origin, release, tries=1):
    ota = (release / "app/ota/page.tsx").is_file()
    checks = [("/verravoile", 'id="venue-preview"')]
    if ota:
        checks += [("/verravoile/listing", 'href="/verravoile/ota"'), ("/verravoile/ota", "关于场地</h2>")]
    version = release / "public/deploy-version.json"
    if version.is_file():
        checks.append(("/verravoile/deploy-version.json", json.loads(version.read_text())["sha"]))
    check_pages(origin, checks, tries)


def check_pages(origin, checks, tries):
    for attempt in range(tries):
        try:
            for path, marker in checks:
                request = urllib.request.Request(origin + path, headers={"Cache-Control": "no-cache", "User-Agent": "verra-release-manager"})
                with urllib.request.urlopen(request, timeout=5) as response:
                    if marker not in response.read().decode():
                        raise ValueError("健康检查缺少页面内容")
            return
        except (OSError, ValueError):
            if attempt + 1 < tries:
                time.sleep(1)
    raise ValueError("健康检查失败 " + origin)


def assert_migrations_ready(release):
    assert_migrations_applied({p.name for p in (release / "db/migrations").glob("*.sql")})


def assert_migrations_applied(names):
    applied = capture("runuser", "-u", "postgres", "--", "psql", "-XAt", "-d", "verravoile2",
                      "-c", "SELECT name FROM schema_migrations").splitlines()
    pending = names - set(applied)
    if pending:
        raise ValueError("请先单独审核并执行兼容性迁移：" + ", ".join(sorted(pending)))


def stop_canary():
    subprocess.run(["systemctl", "stop", CANARY], check=False, stdout=sys.stderr, stderr=subprocess.DEVNULL, timeout=30)


def start_canary(release):
    stop_canary()
    run("systemd-run", "--quiet", "--collect", "--unit=" + CANARY,
        "--property=DynamicUser=yes", "--property=MemoryMax=700M",
        "--property=WorkingDirectory=" + str(release),
        "--property=EnvironmentFile=/etc/verravoile-2/database.env",
        "--setenv=NODE_ENV=production", "--setenv=NEXT_PUBLIC_BASE_PATH=/verravoile",
        "/usr/bin/node", "node_modules/next/dist/bin/next", "start", "--hostname", "127.0.0.1", "--port", "3102")
    try:
        healthy("http://127.0.0.1:3102", release, 20)
    except Exception:
        stop_canary()
        raise


def stage(state, sha, directory, encoded_metadata, *, from_actions=False):
    if not SHA.fullmatch(sha) or not STAGE_PATH.fullmatch(directory):
        raise ValueError("候选提交或暂存目录无效")
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,3000}", encoded_metadata):
        raise ValueError("审批记录无效")
    metadata = json.loads(base64.urlsafe_b64decode(encoded_metadata + "=" * (-len(encoded_metadata) % 4)))
    if from_actions:
        if (metadata.get("branch") != "main"
                or any(not re.fullmatch(r"[1-9][0-9]{0,19}", metadata.get(key, ""))
                       for key in ("actionsRun", "actionsAttempt"))):
            raise ValueError("GitHub Actions 发布记录无效")
    elif not isinstance(metadata.get("pr"), int) or metadata["pr"] <= 0 or not SHA.fullmatch(metadata.get("reviewHead", "")):
        raise ValueError("审批记录无效")
    if state["candidate"]:
        raise ValueError("已有候选版本，请先发布或回滚以结束当前发布")
    short = sha[:12]
    if short == state["stable"]:
        raise ValueError("该版本已在线上")
    release = RELEASES / short
    root = Path(directory)
    if release.exists():
        if state["releases"].get(short, {}).get("sha") != sha:
            raise ValueError("同名版本缺少提交记录，请先核对服务器上的构建")
    else:
        archive = root / "source.tar.gz"
        build = root / "build"
        run("runuser", "-u", "admin", "--", "mkdir", "--", str(build))
        try:
            archive_options = ["--strip-components=1"] if from_actions else []
            run("runuser", "-u", "admin", "--", "tar", "-xzf", str(archive), "-C", str(build), *archive_options)
            assert_migrations_ready(build)
            for args in (("ci", "--no-audit", "--no-fund"), ("run", "build")):
                run("runuser", "-u", "admin", "--", "env", "NEXT_PUBLIC_BASE_PATH=/verravoile",
                    "/usr/bin/npm", *args, cwd=build, timeout=600)
            if not (build / ".next/BUILD_ID").is_file():
                raise ValueError("候选构建缺少 BUILD_ID")
            run("chown", "-R", "root:root", str(build))
            build.rename(release)
        finally:
            if build.exists():
                shutil.rmtree(build)
    assert_migrations_ready(release)
    if from_actions:
        atomic(release / "public/deploy-version.json", json.dumps({"sha": sha}) + "\n")
    share_static(RELEASES / state["stable"])
    share_static(release)
    state["releases"][short] = {**metadata, "sha": sha}
    event(state, "候选构建完成", short)
    start_canary(release)
    state["releases"][short]["ready"] = True
    state.update(candidate=short, percent=0, since=0)
    event(state, "构建候选", short)


def switch_pointer(target):
    link = BASE / (".release-current-" + str(os.getpid()))
    link.symlink_to(RELEASES / target)
    link.replace(CURRENT)


def require_candidate(state):
    if not state["candidate"]:
        raise ValueError("当前没有候选版本")
    release = RELEASES / state["candidate"]
    healthy("http://127.0.0.1:3102", release)
    return release


def check_observation(state):
    sample = metrics(state["since"])
    if sample["requests"] < MIN_SAMPLES:
        raise ValueError("当前档位至少需要 " + str(MIN_SAMPLES) + " 个候选请求")
    if sample["errors"]:
        raise ValueError("当前档位检测到上游 5xx，请暂停并排查")


def advance(state):
    release = require_candidate(state)
    current = state["percent"]
    if current:
        check_observation(state)
    next_step = next((value for value in STEPS if value > current), None)
    if next_step is None:
        raise ValueError("已到最高灰度档位，请手动发布或暂停")
    configure_traffic(next_step)
    state.update(percent=next_step, since=time.time())
    event(state, "推进放量", release.name)


def pause(state):
    if not state["candidate"]:
        raise ValueError("当前没有候选版本")
    configure_traffic(0)
    state.update(percent=0, since=0)
    event(state, "暂停放量", state["candidate"])


def prepare_stable_cache(release):
    directory = release / ".next/cache"
    if directory.is_symlink():
        if os.readlink(directory) != "/var/cache/verravoile-2":
            raise ValueError("目标版本的缓存路径不符合预期")
        return
    if directory.exists():
        directory.rename(release / ".next/build-cache")
    directory.symlink_to("/var/cache/verravoile-2")


def promote(state, target, via_canary, *, action=None):
    candidate = RELEASES / target
    old = state["stable"]
    if (target not in BASELINE and not state["releases"].get(target, {}).get("ready")) or not (candidate / ".next/BUILD_ID").is_file():
        raise ValueError("目标版本不存在或构建不完整")
    if target == old:
        if state["candidate"] and not via_canary:
            pause(state)
            stop_canary()
            state.update(candidate=None)
            event(state, "撤销候选", old)
            return
        raise ValueError("指定版本已经在线上")
    assert_migrations_ready(candidate)
    share_static(RELEASES / old)
    share_static(candidate)
    prepare_stable_cache(candidate)
    switched = False
    configure_traffic(100 if via_canary else 0)
    try:
        switch_pointer(target)
        switched = True
        run("systemctl", "restart", STABLE)
        healthy("http://127.0.0.1:3100", candidate, 20)
        configure_traffic(0)
        healthy(PUBLIC, candidate, 3)
    except Exception:
        if switched:
            switch_pointer(old)
            run("systemctl", "restart", STABLE)
        configure_traffic(0)
        state.update(percent=0, since=0)
        event(state, "检查失败并回滚", old)
        raise
    state.update(stable=target, candidate=None, percent=0, since=0)
    event(state, action or ("手动发布" if via_canary else "回滚"), target)
    stop_canary()


def verify_actions(state, sha):
    if not SHA.fullmatch(sha) or state["stable"] != sha[:12]:
        raise ValueError("指定提交还没有上线")
    release = RELEASES / state["stable"]
    healthy("http://127.0.0.1:3100", release, 3)
    healthy(PUBLIC, release, 3)


def deploy_actions(state, sha, directory, metadata):
    if not SHA.fullmatch(sha):
        raise ValueError("提交格式无效")
    if sha[:12] == state["stable"]:
        verify_actions(state, sha)
        return
    stage(state, sha, directory, metadata, from_actions=True)
    target = sha[:12]
    previous = state["stable"]
    try:
        promote(state, target, via_canary=True, action="GitHub Actions 发布")
    except Exception as error:
        if CURRENT.resolve().name != previous:
            raise
        stop_canary()
        state["releases"][target]["ready"] = False
        state.update(candidate=None, percent=0, since=0)
        event(state, "GitHub Actions 发布失败，保留上一版本", previous)
        healthy("http://127.0.0.1:3100", RELEASES / previous, 10)
        healthy(PUBLIC, RELEASES / previous, 3)
        raise ValueError("上线验收失败，已恢复并验证上一版本") from error


DOCKER_ENV = Path("/etc/verravoile-2/docker-runtime.env")
DOCKER_IMAGE = "ghcr.io/tongwei131700/verra-voile-v2-production"
DOCKER_PORTS = (3103, 3104)
IMAGE_DIGEST = re.compile(r"sha256:[0-9a-f]{64}")


def docker_command(*args):
    return ["docker", *args]


def docker_compose(release, *args):
    port = release["port"]
    directory = BASE / "docker" / str(port)
    cpuset = Path("/sys/fs/cgroup/cpuset.cpus.effective").read_text().strip()
    first_cpu = re.match(r"[0-9]+", cpuset)
    if not first_cpu:
        raise ValueError("服务器没有可分配给容器的 CPU")
    env = {**os.environ, "VERRA_IMAGE": DOCKER_IMAGE + ":" + release["sha"],
           "VERRA_PORT": str(port), "VERRA_RUNTIME_ENV": str(DOCKER_ENV), "VERRA_CPUSET": first_cpu.group()}
    command = docker_command("compose", "--env-file", "/dev/null", "--project-name", f"verra2-{port}",
                             "--file", str(directory / "compose.yml"), *args)
    return command, env


def docker_health(origin, release, tries):
    checks = [("/verravoile", 'id="venue-preview"'),
              ("/verravoile/listing", 'href="/verravoile/ota"'),
              ("/verravoile/ota", "关于场地</h2>"),
              ("/verravoile/order", "设计表汇总</h1>"),
              ("/verravoile/deploy-version.json", release["sha"])]
    check_pages(origin, checks, tries)


def stable_health(state, release, public=False):
    origin = PUBLIC if public else f"http://127.0.0.1:{release['port'] if release else 3100}"
    if release:
        docker_health(origin, release, 3)
    else:
        healthy(origin, RELEASES / state["stable"], 3)


def assert_image_migrations(directory, sha):
    with tarfile.open(Path(directory) / "source.tar.gz", "r:gz") as archive:
        names = {parts[-1] for member in archive.getmembers() if member.isfile()
                 and len(parts := PurePosixPath(member.name).parts) == 4
                 and parts[0] == "verra-voile-v2-frontend-" + sha
                 and parts[1:3] == ("db", "migrations") and parts[-1].endswith(".sql")}
    if not names:
        raise ValueError("GitHub 提交归档缺少数据库迁移清单")
    assert_migrations_applied(names)


def load_docker_image(directory, archive_sha):
    encrypted = Path(directory) / "image.cms"
    config = DOCKER_ENV.parent
    with tempfile.TemporaryDirectory(prefix="verra2-image-", dir=BASE / "docker") as folder:
        # Copy into a root-only directory before verification and decryption.
        source = Path(folder) / "sealed.cms"
        shutil.copyfile(encrypted, source)
        if digest(source).hex() != archive_sha:
            raise ValueError("加密镜像摘要与工作流回执不一致")
        archive = Path(folder) / "image.tar.gz"
        run("openssl", "cms", "-decrypt", "-binary", "-inform", "DER", "-in", str(source),
            "-recip", str(config / "image-transport.pem"), "-inkey", str(config / "image-transport.key"),
            "-out", str(archive), timeout=90)
        run(*docker_command("load", "-i", str(archive)), timeout=180)


def start_docker_release(release, archive_directory, archive_sha, image_id):
    directory = BASE / "docker" / str(release["port"])
    directory.mkdir(parents=True, exist_ok=True, mode=0o750)
    compose = globals().get("PRODUCTION_COMPOSE")
    if compose is None:
        compose = Path(__file__).with_name("production-compose.yml").read_text()
    atomic(directory / "compose.yml", compose)
    image = DOCKER_IMAGE + ":" + release["sha"]
    load_docker_image(archive_directory, archive_sha)
    if capture(*docker_command("image", "inspect", "--format", "{{.Id}}", image)) != image_id:
        raise ValueError("载入的镜像 ID 与通过验收的镜像不一致")
    revision = capture(*docker_command("image", "inspect", "--format",
                                      '{{index .Config.Labels "org.opencontainers.image.revision"}}', image))
    if revision != release["sha"]:
        raise ValueError("镜像与经过 CI 验证的提交不一致")
    command, env = docker_compose(release, "up", "-d", "--pull", "never", "--force-recreate", "--wait", "--wait-timeout", "75")
    run(*command, env=env, timeout=100)
    docker_health(f"http://127.0.0.1:{release['port']}", release, 5)
    command, env = docker_compose(release, "ps", "-q", "app")
    container = subprocess.check_output(command, env=env, text=True, timeout=30).strip()
    if not re.fullmatch(r"[0-9a-f]{12,64}", container):
        raise ValueError("无法定位候选容器")
    with tempfile.TemporaryDirectory(dir=directory) as folder:
        release_directory = Path(folder)
        (release_directory / ".next").mkdir()
        run(*docker_command("cp", container + ":/app/.next/static", str(release_directory / ".next/static")))
        share_static(release_directory)


def stop_docker_release(release):
    command, env = docker_compose(release, "down")
    run(*command, env=env, timeout=45)


def switch_docker_traffic(state, target, previous, action):
    prior = previous["port"] if previous else 3100
    target_port = target["port"] if target else 3100
    stable_health(state, target)
    if not previous:
        share_static(RELEASES / state["stable"])
    configure_traffic(0, stable_port=target_port)
    snapshot = copy.deepcopy(state)
    try:
        stable_health(state, target, public=True)
        state["docker"] = {"active": target, "previous": previous}
        status_id = target["sha"][:12] if target else state["stable"]
        event(state, action, status_id)
    except Exception as error:
        state.clear()
        state.update(snapshot)
        configure_traffic(0, stable_port=prior)
        stable_health(state, previous, public=True)
        raise ValueError("上线验收失败，已恢复并验证上一版本") from error


def deploy_image(state, sha, image_digest, directory, archive_sha, image_id):
    if (not SHA.fullmatch(sha) or not IMAGE_DIGEST.fullmatch(image_digest) or not STAGE_PATH.fullmatch(directory)
            or not re.fullmatch(r"[0-9a-f]{64}", archive_sha) or not IMAGE_DIGEST.fullmatch(image_id)):
        raise ValueError("镜像部署参数格式无效")
    if state["candidate"] or state["percent"]:
        raise ValueError("已有 2.0 候选版本，请先结束当前发布")
    if not DOCKER_ENV.is_file():
        raise ValueError("生产容器运行环境尚未配置")
    active = state.get("docker", {}).get("active")
    if active and active["sha"] == sha and active["digest"] == image_digest:
        stable_health(state, active)
        stable_health(state, active, public=True)
        return
    assert_image_migrations(directory, sha)
    port = next(port for port in DOCKER_PORTS if not active or port != active["port"])
    candidate = {"sha": sha, "digest": image_digest, "port": port}
    older = state.get("docker", {}).get("previous")
    if older and older["port"] == port:
        # This slot is reused for the next candidate. The active container remains the rollback target.
        state["docker"]["previous"] = None
        event(state, "重用 Docker 候选端口", sha[:12])
    started = False
    switched = False
    try:
        started = True
        start_docker_release(candidate, directory, archive_sha, image_id)
        switched = True
        switch_docker_traffic(state, candidate, active, "Docker 发布")
    except Exception as error:
        config = NGINX_MAP.read_text() if NGINX_MAP.exists() else ""
        if started and (not switched or f"upstream verra2_release_stable {{ server 127.0.0.1:{port}; }}" not in config):
            try:
                stop_docker_release(candidate)
            except (OSError, subprocess.SubprocessError):
                print("候选容器清理失败", file=sys.stderr)
        stable_health(state, active, public=True)
        if isinstance(error, subprocess.SubprocessError):
            raise ValueError("镜像载入或容器启动失败，当前线上版本已验证") from error
        raise


def rollback_image(state, target_id):
    current = state.get("docker", {}).get("active")
    previous = state.get("docker", {}).get("previous")
    if target_id == state["stable"]:
        target = None
    elif previous and target_id == previous["sha"][:12]:
        target = previous
    else:
        raise ValueError("仅可回滚到上一已验收镜像或保留的 systemd 版本")
    if target == current:
        raise ValueError("指定版本已经在线上")
    switch_docker_traffic(state, target, current, "Docker 回滚")


@contextmanager
def lock():
    with open("/run/lock/verravoile-2-release.lock", "a") as pointer:
        fcntl.flock(pointer, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield


def main():
    if os.geteuid() != 0:
        raise ValueError("请通过生产运维账号调用")
    os.umask(0o022)
    action, *args = sys.argv[1:]
    with lock():
        state = read_state()
        if action == "status" and not args:
            pass
        elif action == "deploy-image" and len(args) == 5:
            deploy_image(state, *args)
        elif action == "rollback" and len(args) == 1 and RELEASE_ID.fullmatch(args[0]) and state.get("docker", {}).get("active"):
            rollback_image(state, args[0])
        elif state.get("docker", {}).get("active"):
            raise ValueError("生产正在使用 Docker，请使用镜像发布或回滚")
        elif action == "stage" and len(args) == 3:
            stage(state, *args)
        elif action == "deploy-actions" and len(args) == 3:
            deploy_actions(state, *args)
        elif action == "verify-actions" and len(args) == 1:
            verify_actions(state, args[0])
        elif action == "advance" and not args:
            if state["percent"] not in (5, 25):
                raise ValueError("请先启动发布，或从最高档位切换全量")
            advance(state)
        elif action == "pause" and not args:
            pause(state)
        elif action == "publish" and not args:
            if state["percent"] != 0:
                raise ValueError("候选流量已启动，请推进下一档")
            advance(state)
        elif action == "promote" and not args:
            if state["percent"] != STEPS[-1]:
                raise ValueError("必须先完成 50% 放量")
            release = require_candidate(state)
            check_observation(state)
            promote(state, release.name, True)
        elif action == "rollback" and len(args) == 1 and RELEASE_ID.fullmatch(args[0]):
            promote(state, args[0], False)
        else:
            raise ValueError("无效的生产发布操作")
        print(json.dumps(status(state), ensure_ascii=False))


if __name__ == "__main__":
    try:
        main()
    except (ValueError, OSError, subprocess.SubprocessError, tarfile.TarError) as error:
        print(str(error), file=sys.stderr)
        sys.exit(1)
