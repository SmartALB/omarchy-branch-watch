"""Real temporary Git repositories without external network access.

The probe itself never fetches. Fetches in tests prepare fixtures so ancestry
classification can be verified independently of network access. SSH security
tests use a fake ssh executable connected to a local git-upload-pack.
"""
import concurrent.futures
import json
import os
from pathlib import Path
import subprocess
import tempfile
import time
import unittest

ROOT = Path(__file__).resolve().parents[1]
CHECK = ROOT / "bin/omarchy-branch-watch-check"
LIST_BRANCHES = ROOT / "bin/branch-watch-list-branches"


class RepoWatchTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="branch-watch-")
        self.addCleanup(self.tmp.cleanup)
        self.box = Path(self.tmp.name)
        self.home = self.box / "home"
        self.home.mkdir()
        self.config = self.box / "branch-watch.json"
        self.state = self.box / "state" / "branch-watch-state.json"
        self.notify_log = self.box / "notifications"
        self.notify = self.box / "notify-send"
        self.notify.write_text(
            '#!/usr/bin/python3\nimport os,sys\n'
            'with open(os.environ["NOTIFY_LOG"], "a") as f: f.write(repr(sys.argv[1:])+"\\n")\n'
        )
        self.notify.chmod(0o755)
        self.env = {
            "HOME": str(self.home), "PATH": "/usr/bin:/bin", "LC_ALL": "C.UTF-8",
            "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": "/dev/null",
            "GIT_CONFIG_SYSTEM": "/dev/null", "GIT_ALLOW_PROTOCOL": "file",
            "GIT_AUTHOR_NAME": "Fixture", "GIT_AUTHOR_EMAIL": "fixture@example.invalid",
            "GIT_COMMITTER_NAME": "Fixture", "GIT_COMMITTER_EMAIL": "fixture@example.invalid",
            "GIT_SSH_COMMAND": "/usr/bin/false", "BRANCH_WATCH_TIMEOUT": "2",
            "XDG_CONFIG_HOME": str(self.box / "config"), "XDG_STATE_HOME": str(self.box / "state"),
            "BRANCH_WATCH_NOTIFY_SEND": str(self.notify), "NOTIFY_LOG": str(self.notify_log),
        }
        self.repos = {}

    def git(self, directory, *args):
        cmd = ["/usr/bin/git"] + (["-C", str(directory)] if directory else []) + list(args)
        return subprocess.run(cmd, env=self.env, capture_output=True, text=True,
                              check=True, timeout=10).stdout.strip()

    def make_repo(self, name, default="main", branches=()):
        remote = self.box / f"{name}.git"
        work = self.box / f"{name}-work"
        clone = self.box / "clones" / name
        self.git(None, "init", "--bare", f"--initial-branch={default}", str(remote))
        self.git(None, "init", f"--initial-branch={default}", str(work))
        self.git(work, "commit", "--allow-empty", "-m", "initial")
        for branch in branches:
            self.git(work, "branch", branch)
        self.git(work, "remote", "add", "upstream", remote.as_uri())
        self.git(work, "push", "upstream", default, *branches)
        self.git(None, "clone", remote.as_uri(), str(clone))
        for branch in branches:
            self.git(clone, "branch", branch, f"origin/{branch}")
        self.repos[name] = (remote, work, clone, default)
        return remote, work, clone

    def write_config(self, repositories, notifications=True):
        self.config.write_text(json.dumps({
            "schemaVersion": 1, "intervalMinutes": 10,
            "notifications": notifications, "repositories": repositories,
        }))

    def probe(self):
        return subprocess.run(
            ["/bin/bash", str(CHECK), "--json", "--config", str(self.config)],
            env=self.env, capture_output=True, text=True, timeout=15,
        )

    def result(self):
        result = self.probe()
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def list_branches(self, repository, remote="origin"):
        result = subprocess.run(
            ["/bin/bash", str(LIST_BRANCHES), "--json",
             "--path", str(repository), "--remote", remote],
            env=self.env, capture_output=True, text=True, timeout=15,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def notified(self):
        return self.notify_log.read_text().splitlines() if self.notify_log.exists() else []

    def advance(self, name, branch):
        remote, work, clone, default = self.repos[name]
        self.git(work, "switch", branch)
        self.git(work, "commit", "--allow-empty", "-m", "remote update")
        self.git(work, "push", "upstream", branch)

    def test_empty_configuration(self):
        self.write_config([])
        data = self.result()
        self.assertEqual(data["state"], "empty")
        self.assertEqual(data["rows"], [])

    def test_auto_detects_main(self):
        _, _, clone = self.make_repo("modern", "main")
        self.write_config([{"id": "modern", "name": "Modern", "path": str(clone),
                            "remote": "origin", "branches": []}])
        row = self.result()["rows"][0]
        self.assertEqual((row["branch"], row["state"]), ("main", "current"))

    def test_auto_detects_master(self):
        _, _, clone = self.make_repo("legacy", "master")
        self.write_config([{"id": "legacy", "name": "Legacy", "path": str(clone),
                            "remote": "origin", "branches": []}])
        row = self.result()["rows"][0]
        self.assertEqual((row["branch"], row["state"]), ("master", "current"))

    def test_branch_discovery_marks_default_checkout_and_locations(self):
        _, work, clone = self.make_repo("discover", "main")
        self.git(work, "switch", "-c", "remote-only")
        self.git(work, "push", "upstream", "remote-only")
        self.git(clone, "branch", "local-only")
        before = (self.git(clone, "show-ref"), self.git(clone, "count-objects", "-v"))
        data = self.list_branches(clone)
        self.assertEqual(before, (self.git(clone, "show-ref"),
                                  self.git(clone, "count-objects", "-v")))
        branches = {branch["name"]: branch for branch in data["branches"]}
        self.assertEqual(data["defaultBranch"], "main")
        self.assertTrue(branches["main"]["default"])
        self.assertTrue(branches["main"]["checkedOut"])
        self.assertEqual((branches["main"]["local"], branches["main"]["remote"]),
                         (True, True))
        self.assertEqual((branches["remote-only"]["local"],
                          branches["remote-only"]["remote"]), (False, True))
        self.assertEqual((branches["local-only"]["local"],
                          branches["local-only"]["remote"]), (True, False))

    def test_branch_discovery_reports_missing_repository(self):
        data = self.list_branches(self.box / "absent")
        self.assertEqual(data["branches"], [])
        self.assertIn("not found", data["error"].lower())

    def test_branch_discovery_reports_missing_jq_as_json(self):
        empty_path = self.box / "empty-path"
        empty_path.mkdir()
        env = dict(self.env)
        env["PATH"] = str(empty_path)
        result = subprocess.run(
            ["/bin/bash", str(LIST_BRANCHES), "--json",
             "--path", str(self.box / "absent")],
            env=env, capture_output=True, text=True, timeout=5,
        )
        self.assertEqual(result.returncode, 0)
        self.assertIn("jq", json.loads(result.stdout)["error"])

    def test_branch_discovery_bounds_remote_output_while_streaming(self):
        _, _, clone = self.make_repo("backend", "main")
        fake_bin = self.box / "large-output-bin"
        fake_bin.mkdir()
        fake_git = fake_bin / "git"
        fake_git.write_text(
            '#!/bin/bash\n'
            'if [[ " $* " == *" ls-remote "* && "$*" == *"huge-output"* ]]; then\n'
            '  /usr/bin/head -c 300000 /dev/zero\n'
            '  exit 0\n'
            'fi\n'
            'exec /usr/bin/git "$@"\n'
        )
        fake_git.chmod(0o755)
        self.env["PATH"] = f"{fake_bin}:/usr/bin:/bin"
        data = self.list_branches(clone, "huge-output")
        self.assertEqual(data["branches"], [])
        self.assertIn("256 KiB", data["error"])

    def test_non_array_branches_use_default_detection(self):
        _, _, clone = self.make_repo("legacy", "master")
        for invalid in ("master", {"name": "master"}, None):
            self.write_config([{"id": "legacy", "name": "Legacy", "path": str(clone),
                                "remote": "origin", "branches": invalid}])
            row = self.result()["rows"][0]
            self.assertEqual((row["branch"], row["state"]), ("master", "current"))

    def test_arbitrary_branches_and_non_origin_remote(self):
        _, _, clone = self.make_repo("release", "trunk", ("develop", "release/2.x"))
        self.git(clone, "remote", "rename", "origin", "company")
        self.write_config([{
            "id": "release", "name": "Release", "label": "REL", "path": str(clone),
            "remote": "company", "branches": [
                {"name": "develop", "label": "D"},
                {"name": "release/2.x", "label": "R"},
            ],
        }])
        rows = self.result()["rows"]
        self.assertEqual([(r["branch"], r["branchLabel"], r["state"]) for r in rows],
                         [("develop", "D", "current"), ("release/2.x", "R", "current")])

    def test_unknown_remote_object_is_different_not_behind(self):
        _, _, clone = self.make_repo("backend", "main")
        self.write_config([{"name": "Backend", "path": str(clone),
                            "remote": "origin", "branches": ["main"]}])
        self.advance("backend", "main")
        row = self.result()["rows"][0]
        self.assertEqual(row["state"], "different")
        self.assertIn("without fetching", row["message"])

    def test_known_ancestor_is_behind(self):
        _, _, clone = self.make_repo("backend", "main")
        self.write_config([{"name": "Backend", "path": str(clone),
                            "remote": "origin", "branches": ["main"]}])
        self.advance("backend", "main")
        self.git(clone, "fetch", "origin")
        self.assertEqual(self.result()["rows"][0]["state"], "behind")

    def test_local_ahead_and_diverged(self):
        _, _, clone = self.make_repo("backend", "main")
        self.write_config([{"name": "Backend", "path": str(clone),
                            "remote": "origin", "branches": ["main"]}])
        self.git(clone, "commit", "--allow-empty", "-m", "local")
        self.assertEqual(self.result()["rows"][0]["state"], "ahead")
        self.advance("backend", "main")
        self.git(clone, "fetch", "origin")
        self.assertEqual(self.result()["rows"][0]["state"], "diverged")

    def test_missing_local_branch(self):
        _, _, clone = self.make_repo("backend", "main", ("stable",))
        self.git(clone, "branch", "-D", "stable")
        self.write_config([{"name": "Backend", "path": str(clone),
                            "remote": "origin", "branches": ["stable"]}])
        self.assertEqual(self.result()["rows"][0]["state"], "missing")

    def test_linked_worktree_with_spaces_is_supported(self):
        _, _, clone = self.make_repo("backend", "main")
        linked = self.box / "linked worktree"
        self.git(clone, "worktree", "add", "--detach", str(linked))
        self.write_config([{"name": "Backend", "path": str(linked),
                            "remote": "origin", "branches": ["main"]}])
        self.assertEqual(self.result()["rows"][0]["state"], "current")

    def test_invalid_branch_is_rejected_without_broad_remote_query(self):
        _, _, clone = self.make_repo("backend", "main")
        self.write_config([{"name": "Backend", "path": str(clone),
                            "remote": "origin", "branches": ["bad name", "bad..name"]}])
        rows = self.result()["rows"]
        self.assertEqual([row["state"] for row in rows], ["error", "error"])
        self.assertTrue(all(row["message"] == "Invalid Git branch name" for row in rows))

    def test_notifications_are_deduplicated_across_instances(self):
        _, _, clone = self.make_repo("backend", "main")
        self.write_config([{"name": "Backend", "path": str(clone),
                            "remote": "origin", "branches": ["main"]}])
        self.advance("backend", "main")
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda _: self.probe(), range(2)))
        self.assertTrue(all(result.returncode == 0 for result in results))
        self.assertEqual(len(self.notified()), 1)

    def test_same_remote_commit_is_not_notified_again_after_local_recovery(self):
        _, _, clone = self.make_repo("backend", "main")
        self.write_config([{"name": "Backend", "path": str(clone),
                            "remote": "origin", "branches": ["main"]}])
        old = self.git(clone, "rev-parse", "main")
        self.advance("backend", "main")
        self.result()
        self.assertEqual(len(self.notified()), 1)
        self.git(clone, "fetch", "origin")
        current = self.git(clone, "rev-parse", "origin/main")
        self.git(clone, "reset", "--hard", current)
        self.result()
        self.git(clone, "reset", "--hard", old)
        self.result()
        self.assertEqual(len(self.notified()), 1)

    def test_notifications_can_be_disabled(self):
        _, _, clone = self.make_repo("backend", "main")
        self.write_config([{"name": "Backend", "path": str(clone),
                            "remote": "origin", "branches": ["main"]}], notifications=False)
        self.advance("backend", "main")
        self.result()
        self.assertEqual(self.notified(), [])

    def test_changes_while_notifications_are_disabled_do_not_arrive_late(self):
        _, _, clone = self.make_repo("backend", "main")
        repository = {"name": "Backend", "path": str(clone),
                      "remote": "origin", "branches": ["main"]}
        self.write_config([repository], notifications=False)
        self.advance("backend", "main")
        self.result()
        self.write_config([repository], notifications=True)
        self.result()
        self.assertEqual(self.notified(), [])

    def test_failed_notification_is_retried(self):
        _, _, clone = self.make_repo("backend", "main")
        self.write_config([{"name": "Backend", "path": str(clone),
                            "remote": "origin", "branches": ["main"]}])
        self.advance("backend", "main")
        working_notify = self.env["BRANCH_WATCH_NOTIFY_SEND"]
        self.env["BRANCH_WATCH_NOTIFY_SEND"] = "/usr/bin/false"
        self.result()
        self.assertEqual(self.notified(), [])
        self.env["BRANCH_WATCH_NOTIFY_SEND"] = working_notify
        self.result()
        self.assertEqual(len(self.notified()), 1)

    def test_disabled_duplicate_does_not_suppress_notification_retry(self):
        _, _, clone = self.make_repo("backend", "main")
        repository = {"name": "Backend", "path": str(clone),
                      "remote": "origin", "branches": ["main"]}
        self.write_config([
            {**repository, "id": "enabled", "notifications": True},
            {**repository, "id": "disabled", "notifications": False},
        ])
        self.advance("backend", "main")
        working_notify = self.env["BRANCH_WATCH_NOTIFY_SEND"]
        self.env["BRANCH_WATCH_NOTIFY_SEND"] = "/usr/bin/false"
        self.result()
        self.env["BRANCH_WATCH_NOTIFY_SEND"] = working_notify
        self.result()
        self.assertEqual(len(self.notified()), 1)

    def test_repository_notifications_can_be_disabled(self):
        _, _, clone = self.make_repo("backend", "main")
        self.write_config([{"name": "Backend", "path": str(clone), "remote": "origin",
                            "notifications": False, "branches": ["main"]}])
        self.advance("backend", "main")
        self.result()
        self.assertEqual(self.notified(), [])

    def test_probe_does_not_change_repository(self):
        _, _, clone = self.make_repo("backend", "main")
        self.write_config([{"name": "Backend", "path": str(clone),
                            "remote": "origin", "branches": ["main"]}])
        self.advance("backend", "main")
        before = (self.git(clone, "show-ref"), self.git(clone, "count-objects", "-v"))
        self.result()
        self.assertEqual(before, (self.git(clone, "show-ref"), self.git(clone, "count-objects", "-v")))
        self.assertFalse((clone / ".git" / "FETCH_HEAD").exists())

    def test_invalid_and_oversized_configuration_fail(self):
        self.config.write_text("not json")
        self.assertNotEqual(self.probe().returncode, 0)
        self.config.write_bytes(b" " * (1024 * 1024 + 1))
        self.assertNotEqual(self.probe().returncode, 0)

    def test_slow_remotes_are_checked_with_bounded_parallelism(self):
        _, _, clone = self.make_repo("backend", "main")
        fake_bin = self.box / "bin"
        fake_bin.mkdir()
        fake_git = fake_bin / "git"
        fake_git.write_text(
            '#!/bin/bash\n'
            'if [[ " $* " == *" ls-remote "* && "$*" == *"slow-"* ]]; then\n'
            '  sleep 1\n'
            '  exit 1\n'
            'fi\n'
            'exec /usr/bin/git "$@"\n'
        )
        fake_git.chmod(0o755)
        self.env["PATH"] = f"{fake_bin}:/usr/bin:/bin"
        self.write_config([
            {"id": f"slow-{index}", "name": f"Slow {index}", "path": str(clone),
             "remote": f"slow-{index}", "branches": ["main"]}
            for index in range(8)
        ])
        started = time.monotonic()
        data = self.result()
        elapsed = time.monotonic() - started
        self.assertEqual(len(data["rows"]), 8)
        self.assertTrue(all(row["state"] == "error" for row in data["rows"]))
        self.assertLess(elapsed, 5)

    def test_ssh_queries_ignore_configured_and_inherited_transport_commands(self):
        remote, _, clone = self.make_repo("backend", "main")
        marker = self.box / "transport-command-executed"
        untrusted_command = f'touch "{marker}"; /usr/bin/false'
        self.git(clone, "config", "core.sshCommand", untrusted_command)
        self.git(clone, "config", "ssh.variant", "plink")
        self.git(clone, "remote", "set-url", "origin",
                 "ssh://git@branch-watch.invalid:2222/repository")
        fake_bin = self.box / "ssh-bin"
        fake_bin.mkdir()
        ssh_log = self.box / "ssh-arguments"
        fake_ssh = fake_bin / "ssh"
        fake_ssh.write_text(
            '#!/usr/bin/python3\n'
            'import json, os, sys\n'
            'with open(os.environ["SSH_LOG"], "a") as f:\n'
            '    f.write(json.dumps(sys.argv[1:]) + "\\n")\n'
            'os.execv("/usr/bin/git-upload-pack", '
            '["git-upload-pack", os.environ["FIXTURE_REMOTE"]])\n'
        )
        fake_ssh.chmod(0o755)
        self.env["PATH"] = f"{fake_bin}:/usr/bin:/bin"
        self.env["SSH_LOG"] = str(ssh_log)
        self.env["FIXTURE_REMOTE"] = str(remote)
        self.env["GIT_ALLOW_PROTOCOL"] = "file:ssh"
        before = (self.git(clone, "show-ref"), self.git(clone, "count-objects", "-v"))
        for inherited_override in (False, True):
            self.env.pop("GIT_SSH_COMMAND", None)
            self.env.pop("GIT_SSH", None)
            self.env.pop("GIT_SSH_VARIANT", None)
            if inherited_override:
                self.env["GIT_SSH_COMMAND"] = untrusted_command
                self.env["GIT_SSH"] = str(marker)
                self.env["GIT_SSH_VARIANT"] = "plink"
            for mode in ("auto", "explicit", "discovery"):
                with self.subTest(inherited_override=inherited_override, mode=mode):
                    if mode == "discovery":
                        data = self.list_branches(clone)
                        self.assertEqual(data["error"], "")
                        self.assertEqual(data["defaultBranch"], "main")
                        self.assertTrue(data["branches"][0]["remote"])
                    else:
                        self.write_config([{"name": "Backend", "path": str(clone),
                                            "branches": [] if mode == "auto" else ["main"]}])
                        row = self.result()["rows"][0]
                        self.assertEqual((row["branch"], row["state"]), ("main", "current"))
                    self.assertFalse(marker.exists(), "Untrusted SSH command executed")
        calls = [json.loads(line) for line in ssh_log.read_text().splitlines()]
        self.assertEqual(len(calls), 6)
        for args in calls:
            self.assertEqual(args[:4], ["-o", "BatchMode=yes", "-o", "ConnectTimeout=10"])
            self.assertIn("-p", args)
            self.assertEqual(args[args.index("-p") + 1], "2222")
            self.assertIn("git@branch-watch.invalid", args)
        self.assertEqual(before, (self.git(clone, "show-ref"),
                                  self.git(clone, "count-objects", "-v")))
        self.assertFalse((clone / ".git" / "FETCH_HEAD").exists())

    def test_duplicate_repository_ids_get_distinct_result_keys(self):
        _, _, clone = self.make_repo("backend", "main")
        self.write_config([
            {"id": "same", "name": "First", "path": str(clone),
             "remote": "origin", "branches": ["main"]},
            {"id": "same", "name": "Second", "path": str(clone),
             "remote": "origin", "branches": ["main"]},
        ])
        rows = self.result()["rows"]
        self.assertEqual([row["repoId"] for row in rows], ["same", "same"])
        self.assertEqual(len({row["repoKey"] for row in rows}), 2)


if __name__ == "__main__":
    unittest.main(verbosity=2)
