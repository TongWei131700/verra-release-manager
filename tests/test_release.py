import base64
import hashlib
import http.client
import json
from pathlib import Path
from contextlib import nullcontext
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlencode, urlsplit

import github_actions as actions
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



class DockerProductionTests(unittest.TestCase):
    def test_docker_port_is_limited_to_2_0_slots(self):
        self.assertIn("127.0.0.1:3103;", prod.nginx_map(0, 3103))
        with self.assertRaises(ValueError):
            prod.nginx_map(0, 5432)

    def test_failed_public_check_restores_systemd_target(self):
        state = {"stable": "1" * 12, "releases": {}}
        candidate = {"sha": "2" * 40, "digest": "sha256:" + "a" * 64, "port": 3103}
        with patch.object(prod, "share_static"), patch.object(prod, "event") as record, \
                patch.object(prod, "configure_traffic") as traffic, \
                patch.object(prod, "stable_health", side_effect=[None, ValueError("public down"), None]):
            with self.assertRaisesRegex(ValueError, "已恢复"):
                prod.switch_docker_traffic(state, candidate, None, "Docker 发布")
        self.assertEqual([call.kwargs["stable_port"] for call in traffic.call_args_list], [3103, 3100])
        self.assertNotIn("docker", state)
        record.assert_not_called()

    def test_success_records_image_and_preserves_systemd_pointer(self):
        stable = "1" * 12
        state = {"stable": stable}
        active = {"sha": "2" * 40, "digest": "sha256:" + "a" * 64, "port": 3103}
        target = {"sha": "3" * 40, "digest": "sha256:" + "b" * 64, "port": 3104}
        with patch.object(prod, "configure_traffic") as traffic, patch.object(prod, "event") as record, \
                patch.object(prod, "stable_health"):
            prod.switch_docker_traffic(state, target, active, "Docker 发布")
        traffic.assert_called_once_with(0, stable_port=3104)
        self.assertEqual(state["stable"], stable)
        self.assertEqual(state["docker"], {"active": target, "previous": active})
        record.assert_called_once_with(state, "Docker 发布", target["sha"][:12])

    def test_corrupt_encrypted_archive_stops_before_loading(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / "docker").mkdir()
            (root / "image.cms").write_bytes(b"not the approved encrypted archive")
            with patch.object(prod, "BASE", root), patch.object(prod, "run") as command:
                with self.assertRaisesRegex(ValueError, "摘要"):
                    prod.load_docker_image(folder, "b" * 64)
            command.assert_not_called()
            self.assertEqual(list((root / "docker").iterdir()), [])

    def test_route_requires_ci_and_forwards_digest_from_authorized_run(self):
        sha = "1" * 40
        digest = "sha256:" + "a" * 64
        directory = "/var/tmp/verra-release.ABCDef01"
        image = {"imageDigest": digest, "archiveId": "37", "archiveSha": "b" * 64,
                 "imageId": "sha256:" + "c" * 64, "archiveToken": "ghs_" + "t" * 36}
        with patch.object(actions, "require_owner_run") as actor, \
                patch.object(gate, "api", return_value={"object": {"sha": sha}}), \
                patch.object(manager, "verify_ci") as ci, \
                patch.object(manager, "actions_source", return_value=nullcontext(directory)), \
                patch.object(manager, "actions_image_archive", return_value=nullcontext()) as archive, \
                patch.object(manager, "remote") as remote:
            manager.deploy_from_actions({}, "42", "1", sha, image)
        actor.assert_called_once_with("42", "1", sha)
        ci.assert_called_once_with({}, sha, require_image=True)
        archive.assert_called_once_with(directory, "42", sha, image)
        remote.assert_called_once_with({}, "deploy-image",
                                       f"{sha} {digest} {directory} {image['archiveSha']} {image['imageId']}")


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


class ActionsDeployTests(unittest.TestCase):
    def setUp(self):
        now = int(time.time())
        self.claims = {
            "iss": actions.ISSUER, "aud": actions.AUDIENCE, "repository_id": actions.REPOSITORY_ID,
            "repository_owner_id": actions.OWNER_ID, "actor_id": actions.OWNER_ID,
            "repository": actions.REPOSITORY, "ref": "refs/heads/main", "event_name": "workflow_dispatch",
            "runner_environment": "github-hosted", "workflow_ref": f"{actions.REPOSITORY}/{actions.WORKFLOW}@refs/heads/main",
            "iat": now, "nbf": now, "exp": now + 300, "sha": "a" * 40, "run_id": "42", "run_attempt": "1",
        }

    def credential(self, **overrides):
        values = [{"alg": "RS256", "kid": "test"}, {**self.claims, **overrides}]
        encoded = [base64.urlsafe_b64encode(json.dumps(value).encode()).decode().rstrip("=") for value in values]
        return "Bearer " + ".".join([*encoded, "YWJj"])

    def test_workflow_origin_is_checked_before_signature(self):
        with patch.object(actions, "verify_signature") as verify:
            for claims in ({"actor_id": "2"}, {"event_name": "pull_request"}, {"ref": "refs/heads/other"},
                           {"workflow_ref": "another.yml"}, {"aud": "unrelated"}, {"exp": 1}):
                with self.subTest(claims=claims), self.assertRaises(ValueError):
                    actions.identity(self.credential(**claims))
            verify.assert_not_called()
            self.assertEqual(actions.identity(self.credential()), ("42", "1", "a" * 40))
            verify.assert_called_once()
            verify.side_effect = ValueError("Wrong signature")
            with self.assertRaisesRegex(ValueError, "Wrong signature"):
                actions.identity(self.credential())

    def test_rerun_by_other_actor_is_denied(self):
        run = {"id": 42, "run_attempt": 2, "head_sha": "a" * 40, "head_branch": "main",
               "event": "workflow_dispatch", "triggering_actor": {"id": 2}}
        with patch.object(gate, "api", return_value=run):
            with self.assertRaisesRegex(ValueError, "仓库所有者"):
                actions.require_owner_run("42", "2", "a" * 40)
            run["triggering_actor"]["id"] = int(actions.OWNER_ID)
            actions.require_owner_run("42", "2", "a" * 40)

    def test_actions_build_downloads_the_verified_main_commit(self):
        sha = "a" * 40
        project = {"repository": actions.REPOSITORY, "ref": "main"}
        with patch.object(actions, "require_owner_run"), patch.object(gate, "api", return_value={"object": {"sha": sha}}), \
                patch.object(manager, "verify_ci") as ci, patch.object(manager, "remote", side_effect=[{"stable": "b" * 12}, {"stable": sha[:12]}]) as remote, \
                patch.object(manager, "actions_source", return_value=nullcontext("/var/tmp/verra-release.testtest")) as source:
            self.assertEqual(manager.deploy_from_actions(project, "42", "1", sha)["stable"], sha[:12])
            ci.assert_called_once_with(project, sha)
            source.assert_called_once_with(sha)
            self.assertEqual(remote.call_args.args[1], "deploy-actions")

    def test_actions_failure_discards_candidate_after_rollback(self):
        sha = "a" * 40
        target = sha[:12]
        old = "b" * 12
        state = {"stable": old, "candidate": None, "releases": {target: {"ready": True}}}
        with patch.object(prod, "stage", side_effect=lambda *args, **kwargs: state.update(candidate=target)), \
                patch.object(prod, "promote", side_effect=ValueError("unhealthy")) as promote, \
                patch.object(prod, "CURRENT", Path("/tmp") / old), patch.object(prod, "stop_canary"), \
                patch.object(prod, "event"), patch.object(prod, "healthy") as healthy:
            with self.assertRaisesRegex(ValueError, "已恢复并验证上一版本"):
                prod.deploy_actions(state, sha, "unused", "unused")
            promote.assert_called_once_with(state, target, via_canary=True, action="GitHub Actions 发布")
            self.assertIsNone(state["candidate"])
            self.assertFalse(state["releases"][target]["ready"])
            self.assertEqual(healthy.call_count, 2)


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
