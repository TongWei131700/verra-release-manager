"""Exercise real Nginx routing against loopback fixture servers without editing system config."""
import http.server
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from production import nginx_map


def upstream(name):
    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            failure = name == "canary" and self.path.endswith("/fail")
            self.send_response(502 if failure else 200)
            self.end_headers()
            self.wfile.write(name.encode())
        def log_message(self, *_):
            pass
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


def request(port, visitor, suffix=""):
    call = urllib.request.Request(f"http://127.0.0.1:{port}/verravoile" + suffix,
                                  headers={"X-Test-IP": visitor})
    with urllib.request.urlopen(call, timeout=3) as result:
        return result.read().decode()


def main():
    stable, canary = upstream("stable"), upstream("canary")
    with socket.socket() as socket_probe:
        socket_probe.bind(("127.0.0.1", 0))
        port = socket_probe.getsockname()[1]
    visitors = [f"198.18.{i // 256}.{i % 256}" for i in range(500)]
    try:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            cohorts = []
            for percent in (0, 5, 25, 50, 100):
                config = nginx_map(percent).replace("127.0.0.1:3100", f"127.0.0.1:{stable.server_port}")
                config = config.replace("127.0.0.1:3102", f"127.0.0.1:{canary.server_port}")
                (root / "nginx.conf").write_text(f"""
pid {root}/nginx.pid;
error_log {root}/error.log;
daemon off;
events {{ worker_connections 64; }}
http {{
    {config}
    access_log off;
    client_body_temp_path {root}/body;
    proxy_temp_path {root}/proxy;
    fastcgi_temp_path {root}/fastcgi;
    uwsgi_temp_path {root}/uwsgi;
    scgi_temp_path {root}/scgi;
    server {{
        listen 127.0.0.1:{port};
        set_real_ip_from 127.0.0.1;
        real_ip_header X-Test-IP;
        location /verravoile {{
            proxy_pass http://$verra2_release_target;
            proxy_next_upstream error timeout http_502 http_503 http_504;
            access_log {root}/test-access.log verra2_release;
        }}
    }}
}}
""")
                args = ["nginx", "-e", "stderr", "-p", directory, "-c", str(root / "nginx.conf")]
                subprocess.run(args + ["-t"], check=True)
                process = subprocess.Popen(args, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
                try:
                    for _ in range(20):
                        try:
                            request(port, visitors[0])
                            break
                        except OSError:
                            time.sleep(0.1)
                    group = {visitor for visitor in visitors if request(port, visitor) == "canary"}
                    if cohorts:
                        assert cohorts[-1] <= group, "visitor allocation must be monotonic across steps"
                    cohorts.append(group)
                    if percent in (0, 100):
                        assert len(group) == len(visitors) * percent // 100
                    else:
                        assert abs(len(group) / len(visitors) * 100 - percent) < 7
                    if group:
                        visitor = next(iter(group))
                        assert request(port, visitor) == "canary"
                        assert request(port, visitor, "/fail") == "stable"
                    print(f"{percent}%: {len(group)}/{len(visitors)}; stable fallback verified when applicable")
                finally:
                    process.terminate()
                    process.communicate(timeout=5)
    finally:
        for server in (stable, canary):
            server.shutdown()
            server.server_close()


if __name__ == "__main__":
    main()
