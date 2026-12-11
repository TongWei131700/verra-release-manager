import base64
import hashlib
import http.client
import json
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlencode, urlsplit

import github_gate as gate
import production as prod
import release_manager as manager


class ProductionTests(unittest.TestCase):
    def test_config_at_each_step(self):
        for value in (0, 5, 25, 50, 100):
            with self.subTest(value=value):
                text = prod.nginx_map(value)
                self.assertIn("127.0.0.1:3100 backup", text)
                if value in prod.STEPS:
                    self.assertIn(f"{value}% verra2_release_canary;", text)
                else:
                    target = "stable" if value == 0 else "canary"
                    self.assertIn(f"default verra2_release_{target};", text)
        with self.assertRaises(ValueError):
            prod.nginx_map(42)

    def test_step_sample_gate_counts_upstream_failover(self):
        with tempfile.TemporaryDirectory() as directory:
            access = Path(directory) / "access"
            access.write_text("1.0 verra2_release_canary 200 200\n" * 25 +
                              "2.0 verra2_release_stable 200 200\n" * 30 +
                              "3.0 verra2_release_canary 200 200\n" * 19)
            with patch.object(prod, "ACCESS", access):
                with self.assertRaisesRegex(ValueError, "至少"):
                    prod.check_observation({"since": 2})
                with access.open("a") as stream:
                    stream.write("3.0 verra2_release_canary 200 502, 200\n")
                self.assertEqual(prod.metrics(2), {"requests": 20, "errors": 1, "minimum": 20})
                with self.assertRaisesRegex(ValueError, "5xx"):
                    prod.check_observation({"since": 2})

    def test_static_sharing_retains_old_files_and_rejects_conflict(self):
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            (base / "old/.next/static").mkdir(parents=True)
            (base / "new/.next/static").mkdir(parents=True)
            (base / "old/.next/static/old.js").write_text("old version")
            (base / "new/.next/static/new.js").write_text("new version")
            with patch.object(prod, "STATIC", base / "shared"):
                prod.share_static(base / "old")
                prod.share_static(base / "new")
                self.assertEqual(sorted(path.name for path in prod.STATIC.iterdir()), ["new.js", "old.js"])
                (base / "new/.next/static/old.js").write_text("different data")
                with self.assertRaisesRegex(ValueError, "冲突"):
                    prod.share_static(base / "new")

    def test_bad_nginx_config_restores_all_files(self):
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            proxy, route, mapping = [base / name for name in ["proxy", "route", "map"]]
            proxy.write_text("proxy_pass http://127.0.0.1:3100;\n")
            route.write_text("location ^~ /verravoile/ {}\n")
            with patch.multiple(prod, NGINX_PROXY=proxy, NGINX_ROUTE=route, NGINX_MAP=mapping), \
                    patch.object(prod, "run", side_effect=[ValueError("invalid config"), None, None]):
                with self.assertRaisesRegex(ValueError, "invalid config"):
                    prod.configure_traffic(5)
            self.assertFalse(mapping.exists())
            self.assertEqual(proxy.read_text(), "proxy_pass http://127.0.0.1:3100;\n")
            self.assertEqual(route.read_text(), "location ^~ /verravoile/ {}\n")

    def test_release_fails_back_to_previous_pointer(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            old, new = "111111111111", "222222222222"
            (root / new / ".next").mkdir(parents=True)
            (root / new / ".next/BUILD_ID").touch()
            state = {"stable": old, "candidate": new, "percent": 5, "since": 1,
                     "releases": {new: {"ready": True}}}
            mocks = {key: Mock() for key in ("configure_traffic", "switch_pointer", "run", "assert_migrations_ready",
                     "share_static", "prepare_stable_cache", "event", "stop_canary")}
            mocks["healthy"] = Mock(side_effect=ValueError("health failed"))
            with patch.object(prod, "RELEASES", root), patch.multiple(prod, **mocks):
                with self.assertRaisesRegex(ValueError, "health failed"):
                    prod.promote(state, new, True)
            self.assertEqual([item.args[0] for item in mocks["switch_pointer"].call_args_list], [new, old])
            self.assertEqual([item.args[0] for item in mocks["configure_traffic"].call_args_list], [100, 0])
            self.assertEqual(state["stable"], old)
            self.assertEqual(state["percent"], 0)


class ConsoleTests(unittest.TestCase):
    def test_public_ci_requires_both_jobs(self):
        sha = "1" * 40
        project = {"repository": "owner/repo", "ref": "main"}
        runs = {"workflow_runs": [{"head_sha": sha, "conclusion": "success", "id": 1, "html_url": "link"}]}
        with patch.object(manager.gate, "api", side_effect=[runs, {"jobs": [{"name": "test", "conclusion": "success"}]}]):
            with self.assertRaisesRegex(ValueError, "同时通过"):
                manager.verify_ci(project, sha)

    def test_console_rejects_cross_origin_and_bad_csrf(self):
        project = {"name": "test", "publicUrl": "https://example.test"}
        console = manager.Console(project, 0)
        server = manager.http.server.ThreadingHTTPServer(("127.0.0.1", 0), manager.handler_for(console))
        console.origin = "http://127.0.0.1:" + str(server.server_port)
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        connection = http.client.HTTPConnection("127.0.0.1", server.server_port)
        try:
            for origin, token in (("https://example.test", console.csrf), (console.origin, "wrong")):
                connection.request("POST", "/api/action", json.dumps({"action": "publish"}),
                                   {"Origin": origin, "X-CSRF-Token": token, "Content-Type": "application/json"})
                result = connection.getresponse()
                self.assertEqual(result.status, 403)
                result.read()
            connection.request("POST", "/api/action", json.dumps({"action": "publish"}),
                               {"Origin": console.origin, "X-CSRF-Token": console.csrf, "Content-Type": "application/json"})
            result = connection.getresponse()
            self.assertEqual(result.status, 403)
            result.read()
            self.assertIsNone(console.job)
        finally:
            connection.close()
            server.shutdown()
            server.server_close()
            worker.join()


    def test_hosted_admin_session_and_private_endpoints(self):
        project = {"name": "test", "publicUrl": "https://example.test"}
        login = manager.GitHubLogin("test-client-id", "test-client-secret")
        console = manager.Console(project, 0, "https://example.test", "/releases", login)
        server = manager.http.server.ThreadingHTTPServer(("127.0.0.1", 0), manager.handler_for(console))
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        connection = http.client.HTTPConnection("127.0.0.1", server.server_port)
        headers = {"Host": "example.test", "Origin": console.origin, "X-CSRF-Token": console.csrf,
                   "Content-Type": "application/json"}
        try:
            for endpoint in ("status", "branches", "review/42"):
                connection.request("GET", "/releases/api/" + endpoint, headers=headers)
                result = connection.getresponse()
                self.assertEqual(result.status, 403)
                result.read()
            def start_login():
                connection.request("GET", "/releases/auth/github", headers=headers)
                result = connection.getresponse()
                self.assertEqual(result.status, 303)
                target = urlsplit(result.getheader("Location"))
                self.assertEqual((target.scheme, target.netloc, target.path),
                                 ("https", "github.com", "/login/oauth/authorize"))
                cookie = result.getheader("Set-Cookie")
                self.assertIn("HttpOnly", cookie)
                self.assertIn("SameSite=Lax", cookie)
                self.assertIn("; Secure", cookie)
                result.read()
                params = parse_qs(target.query)
                self.assertEqual(params["redirect_uri"], ["https://example.test/releases/auth/github/callback"])
                self.assertEqual(params["code_challenge_method"], ["S256"])
                return params, cookie.split(";", 1)[0]

            def callback(state, cookie=""):
                connection.request("GET", "/releases/auth/github/callback?" + urlencode({
                    "state": state, "code": "sample-code",
                }), headers={**headers, "Cookie": cookie})
                result = connection.getresponse()
                self.assertEqual(result.status, 303)
                result.read()
                return result

            params, browser_cookie = start_login()
            state = params["state"][0]
            with patch.object(manager.GitHubLogin, "exchange") as exchange:
                self.assertTrue(callback(state).getheader("Location").endswith("login=expired"))
                self.assertTrue(callback("wrong", browser_cookie).getheader("Location").endswith("login=expired"))
                exchange.assert_not_called()

            with patch.object(manager.GitHubLogin, "exchange", return_value=("ghu_example", 3600)) as exchange, \
                    patch.object(gate, "actor", return_value={"login": "writer", "admin": False}):
                self.assertTrue(callback(state, browser_cookie).getheader("Location").endswith("login=denied"))
                self.assertTrue(callback(state, browser_cookie).getheader("Location").endswith("login=expired"))
                exchange.assert_called_once()

            params, browser_cookie = start_login()
            with patch.object(manager.GitHubLogin, "exchange", return_value=("ghu_example", 3600)) as exchange, \
                    patch.object(gate, "actor", return_value={"login": "admin", "admin": True}) as actor:
                result = callback(params["state"][0], browser_cookie)
                self.assertTrue(result.getheader("Location").endswith("login=success"))
                actor.assert_called_once_with(project, "ghu_example")
                redirect, code, verifier = exchange.call_args.args
                self.assertEqual(redirect, params["redirect_uri"][0])
                self.assertEqual(code, "sample-code")
                challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
                self.assertEqual(challenge, params["code_challenge"][0])
                cookie = next(value for name, value in result.getheaders()
                              if name == "Set-Cookie" and value.startswith("verra_operator="))
                self.assertIn("HttpOnly", cookie)
                self.assertIn("SameSite=Strict", cookie)
                self.assertIn("Path=/releases/", cookie)
                self.assertIn("; Secure", cookie)
                self.assertNotIn("ghu_example", cookie)
            with patch.object(manager, "remote", return_value={"stable": "abc"}):
                connection.request("GET", "/releases/api/status", headers={**headers, "Cookie": cookie.split(";")[0]})
                result = connection.getresponse()
                self.assertEqual(result.status, 200)
                self.assertEqual(json.loads(result.read())["state"]["stable"], "abc")
            connection.request("POST", "/releases/api/logout", "{}", headers={**headers, "Cookie": cookie.split(";")[0]})
            result = connection.getresponse()
            self.assertEqual(result.status, 200)
            result.read()
            connection.request("GET", "/releases/api/status", headers={**headers, "Cookie": cookie.split(";")[0]})
            result = connection.getresponse()
            self.assertEqual(result.status, 403)
            result.read()
        finally:
            connection.close()
            server.shutdown()
            server.server_close()
            worker.join()


class ApprovalTests(unittest.TestCase):
    project = {"repository": "owner/repo", "ref": "main"}
    head = "1" * 40
    merge = "2" * 40

    def pull(self):
        return {"user": {"login": "author"}, "head": {
            "sha": self.head, "ref": "daily/1", "repo": {"full_name": "owner/repo"},
        }, "base": {"ref": "main"}, "title": "Change", "html_url": "https://github.com/owner/repo/pull/42",
            "changed_files": 1, "additions": 1, "deletions": 0, "merged": True, "merge_commit_sha": self.merge}

    def review(self, user, state="APPROVED", commit=None, association="OWNER"):
        return {"user": {"login": user}, "state": state,
                "commit_id": commit or self.head, "author_association": association}

    def test_non_admin_cannot_mutate_server(self):
        with patch.object(gate, "actor", return_value={"login": "writer", "admin": False}), \
                patch.object(manager, "remote") as remote:
            for action in manager.MOVES:
                with self.assertRaisesRegex(ValueError, "管理员"):
                    manager.execute(self.project, action, "", "token")
            remote.assert_not_called()

    def test_unreviewed_branch_revision_and_own_approval_are_rejected(self):
        reviews = [self.review("admin", commit="3" * 40), self.review("author")]
        with patch.object(gate, "api", return_value=self.pull()), patch.object(gate, "pages", return_value=reviews):
            with self.assertRaisesRegex(ValueError, "审阅者审批"):
                gate.require_review(self.project, 42, "token")

    def test_approval_must_match_candidate_and_can_be_withdrawn(self):
        approval = self.review("admin")
        with patch.object(gate, "api", return_value=self.pull()), patch.object(gate, "pages", return_value=[approval]):
            self.assertEqual(gate.require_review(self.project, 42, "token")["reviewers"], ["admin"])
            with self.assertRaisesRegex(ValueError, "不一致"):
                gate.require_review(self.project, 42, "token", {"sha": "3" * 40, "reviewHead": self.head})
        with patch.object(gate, "api", return_value=self.pull()), \
                patch.object(gate, "pages", return_value=[approval, self.review("admin", "DISMISSED")]):
            with self.assertRaisesRegex(ValueError, "审阅者审批"):
                gate.require_review(self.project, 42, "token")

    def test_writer_can_review_but_cannot_publish(self):
        review = self.review("writer", association="COLLABORATOR")
        with patch.object(gate, "api", side_effect=[self.pull(), {"permission": "write"}]), \
                patch.object(gate, "pages", return_value=[review]):
            self.assertEqual(gate.require_review(self.project, 42, "token")["reviewers"], ["writer"])

    def test_each_production_expansion_checks_review_again(self):
        candidate = {"id": "222222222222", "pr": 42, "sha": self.merge, "reviewHead": self.head}
        with patch.object(gate, "require_admin", return_value="admin"), \
                patch.object(gate, "require_review", side_effect=ValueError("revoked")) as review, \
                patch.object(manager, "remote", return_value={"candidate": candidate["id"], "releases": [candidate]}) as remote:
            for action in ("publish", "advance", "promote"):
                with self.assertRaisesRegex(ValueError, "revoked"):
                    manager.execute(self.project, action, "", "token")
            self.assertEqual([item.args[1] for item in remote.call_args_list], ["status"] * 3)
            self.assertEqual(review.call_count, 3)


if __name__ == "__main__":
    unittest.main()
