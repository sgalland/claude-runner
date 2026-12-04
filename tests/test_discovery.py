"""Tests for project discovery: the runner's token's repositories are its projects.

A local HTTP server stands in for GitHub's API; the token comes from a credential file written by the test.
"""
import json
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "bin"))
import runner  # noqa: E402

GIT_ENV = {"GIT_CONFIG_GLOBAL": "/dev/null"}


class FakeGitHub(BaseHTTPRequestHandler):
    pages = {}  # path -> (repos, next path or None)
    seen_auth = []
    fail = False

    opted = set()  # full names with a .runner/ folder

    def do_GET(self):  # noqa: N802
        FakeGitHub.seen_auth.append(self.headers.get("Authorization"))
        m = re.fullmatch(r"/repos/(.+)/contents/\.runner", self.path)
        if m and not FakeGitHub.fail:
            self.send_response(200 if m.group(1) in FakeGitHub.opted else 404)
            self.end_headers()
            self.wfile.write(b"[]")
            return
        if FakeGitHub.fail or self.path not in FakeGitHub.pages:
            self.send_response(500)
            self.end_headers()
            return
        repos, nxt = FakeGitHub.pages[self.path]
        body = json.dumps(repos).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        if nxt:
            self.send_header("Link", f'<http://127.0.0.1:{self.server.server_port}{nxt}>; rel="next"')
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


class DiscoveryTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.server = HTTPServer(("127.0.0.1", 0), FakeGitHub)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        FakeGitHub.pages, FakeGitHub.seen_auth, FakeGitHub.fail, FakeGitHub.opted = {}, [], False, set()
        self.saved = (runner.STATE, runner.DATA, runner.CREDENTIALS, runner.GITHUB_API)
        self.addCleanup(self.restore)
        runner.STATE, runner.DATA = self.tmp / "state", self.tmp / "data"
        runner.CREDENTIALS = self.tmp / "credentials"
        runner.CREDENTIALS.write_text("https://sgalland:tok%2Fen123@github.com\n")
        runner.GITHUB_API = f"http://127.0.0.1:{self.server.server_port}"

    def restore(self):
        runner.STATE, runner.DATA, runner.CREDENTIALS, runner.GITHUB_API = self.saved

    def serve(self, *pages, opted=None):
        """pages: lists of repository URLs, one list per page. opted: those with a .runner/ folder (default all)."""
        paths = ["/user/repos?per_page=100"] + [f"/page{i}" for i in range(2, len(pages) + 1)]
        for i, urls in enumerate(pages):
            repos = [{"html_url": u, "full_name": runner.repo_key(u), "archived": u.endswith("-old")} for u in urls]
            FakeGitHub.opted |= {r["full_name"] for r in repos if opted is None or r["html_url"] in opted}
            FakeGitHub.pages[paths[i]] = (repos, paths[i + 1] if i + 1 < len(pages) else None)

    def test_lists_every_page_with_the_token(self):
        self.serve(["https://github.com/sgalland/a"], ["https://github.com/sgalland/b", "https://github.com/sgalland/c-old"])
        self.assertEqual(runner.discover(), ["https://github.com/sgalland/a", "https://github.com/sgalland/b"])
        self.assertEqual(set(FakeGitHub.seen_auth), {"Bearer tok/en123"})

    def test_only_repositories_with_a_runner_folder(self):
        self.serve(["https://github.com/sgalland/project", "https://github.com/sgalland/public-notes"],
                   opted=["https://github.com/sgalland/project"])
        self.assertEqual(runner.discover(), ["https://github.com/sgalland/project"])

    def test_unreachable_github_uses_the_last_list(self):
        self.serve(["https://github.com/sgalland/a"])
        runner.discover()
        FakeGitHub.fail = True
        self.assertEqual(runner.discover(), ["https://github.com/sgalland/a"])
        self.assertIn("using the last list", (runner.STATE / "discovery-note.txt").read_text())

    def test_no_token_finds_nothing(self):
        runner.CREDENTIALS.write_text("https://user:pw@gitlab.example\n")
        self.assertEqual(runner.discover(), [])

    def test_projects_merge_config_discovery_and_excludes(self):
        own = subprocess.run(["git", "-C", str(runner.HOME), "remote", "get-url", "origin"], capture_output=True,
                             text=True).stdout.strip()
        self.serve(["https://github.com/sgalland/A", "https://github.com/sgalland/b",
                    "https://github.com/sgalland/skip-me", "https://github.com/sgalland/claude-runner"])
        conf = {**runner.DEFAULTS, "exclude": ["sgalland/skip-me"],
                "projects": [{"url": "https://github.com/sgalland/a.git", "branch": "dev"}]}
        found = runner.projects(conf)
        self.assertEqual(found[0], {"url": "https://github.com/sgalland/a.git", "branch": "dev"},
                         "a config entry wins over the same repository found by discovery")
        urls = [p["url"] for p in found]
        self.assertIn("https://github.com/sgalland/b", urls)
        self.assertNotIn("https://github.com/sgalland/skip-me", urls)
        if runner.repo_key(own) == "sgalland/claude-runner":
            self.assertNotIn("https://github.com/sgalland/claude-runner", urls, "never polls its own repository")
        self.assertEqual(len(urls), 2)
        self.assertEqual(runner.projects({**conf, "discover": False}), conf["projects"])

    def test_a_discovered_repository_is_polled(self):
        remote = self.tmp / "found.git"
        subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(remote)], check=True, env=GIT_ENV)
        seed = self.tmp / "seed"
        subprocess.run(["git", "clone", "-q", str(remote), str(seed)], check=True, capture_output=True)
        (seed / "README.md").write_text("x\n")
        for args in (["add", "-A"], ["-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "x"],
                     ["push", "-q", "origin", "HEAD:main"]):
            subprocess.run(["git", *args], cwd=seed, check=True, capture_output=True)
        self.serve([str(remote)])
        saved_config = runner.CONFIG
        runner.CONFIG = self.tmp / "config.toml"
        runner.CONFIG.write_text("min_free_gb = 0\n")
        self.addCleanup(setattr, runner, "CONFIG", saved_config)
        self.assertEqual(runner.poll(), 0)
        status = subprocess.run(["git", "show", "runner/status:status.json"], cwd=remote, capture_output=True,
                                text=True, check=True).stdout
        self.assertEqual(json.loads(status)["state"], "watching")


if __name__ == "__main__":
    unittest.main()
