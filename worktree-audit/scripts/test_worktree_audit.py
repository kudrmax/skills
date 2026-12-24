import os
import subprocess
import tempfile
import time
import unittest

from worktree_audit import (
    Activity,
    Repository,
    RepositoryFinder,
    Verdict,
    WorktreeInspector,
)

DAY = 86400


class NoActivity(Activity):
    def processes_in(self, path):
        return 0

    def hours_since_session(self, path):
        return None

    def changed_within_day(self, path):
        return False


class BusyActivity(NoActivity):
    def processes_in(self, path):
        return 2


def git(cwd, *args):
    env = dict(os.environ, GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@t", GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@t")
    return subprocess.run(["git", *args], cwd=cwd, env=env, check=True, capture_output=True, text=True).stdout.strip()


class Sandbox:
    """A bare origin, its clone and a worktree root, all inside one temporary directory."""

    def __init__(self, base):
        self.base = os.path.realpath(base)
        self.origin = os.path.join(self.base, "origin.git")
        self.clone = os.path.join(self.base, "code", "service")
        self.root = os.path.join(self.base, "worktrees")
        git(self.base, "init", "-q", "--bare", "-b", "master", self.origin)
        git(self.base, "clone", "-q", self.origin, self.clone)
        self.commit(self.clone, "README", "base")
        git(self.clone, "push", "-q", "-u", "origin", "master")

    def commit(self, cwd, name, text):
        with open(os.path.join(cwd, name), "a") as file:
            file.write(text + "\n")
        git(cwd, "add", name)
        git(cwd, "commit", "-q", "-m", f"{name}: {text}")

    def worktree(self, branch, inside_root=True):
        parent = os.path.join(self.root, "service") if inside_root else os.path.join(self.base, "code")
        path = os.path.join(parent, branch)
        git(self.clone, "worktree", "add", "-q", "-b", branch, path, "master")
        return path

    def push(self, path, branch):
        git(path, "push", "-q", "-u", "origin", branch)

    def advance_master(self, name="other"):
        self.commit(self.clone, name, "unrelated work")
        git(self.clone, "push", "-q", "origin", "master")

    def report(self, path, activity=None, now=None):
        repository = Repository(self.clone)
        entry = next(e for e in repository.worktrees() if e.path == path)
        inspector = WorktreeInspector(self.root, activity or NoActivity(), now=now or time.time() + 2 * DAY)
        return inspector.inspect(repository, entry)


class WorktreeAuditTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.box = Sandbox(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_branch_merged_with_merge_commit_is_removable(self):
        path = self.box.worktree("feature")
        self.box.commit(path, "a", "feature")
        self.box.push(path, "feature")
        git(self.box.clone, "merge", "-q", "--no-ff", "feature", "-m", "merge")
        git(self.box.clone, "push", "-q", "origin", "master")
        report = self.box.report(path)
        self.assertEqual(report.merge_state, "merged")
        self.assertEqual(report.verdict, Verdict.REMOVABLE)

    def test_squash_merged_branch_is_detected(self):
        path = self.box.worktree("squash")
        self.box.commit(path, "a", "one")
        self.box.commit(path, "a", "two")
        self.box.push(path, "squash")
        self.box.advance_master()
        git(self.box.clone, "merge", "-q", "--squash", "squash")
        git(self.box.clone, "commit", "-q", "-m", "squashed")
        git(self.box.clone, "push", "-q", "origin", "master")
        report = self.box.report(path)
        self.assertEqual(report.merge_state, "squashed")
        self.assertEqual(report.verdict, Verdict.REMOVABLE)

    def test_rebase_merged_branch_is_detected(self):
        path = self.box.worktree("rebase")
        self.box.commit(path, "a", "one")
        self.box.commit(path, "b", "two")
        self.box.push(path, "rebase")
        self.box.advance_master()
        for commit in git(path, "rev-list", "--reverse", "master..rebase").split():
            git(self.box.clone, "cherry-pick", commit)
        git(self.box.clone, "push", "-q", "origin", "master")
        self.assertEqual(self.box.report(path).merge_state, "rebased")

    def test_unmerged_pushed_branch_waits_for_pull_request_check(self):
        path = self.box.worktree("open")
        self.box.commit(path, "a", "work")
        self.box.push(path, "open")
        report = self.box.report(path)
        self.assertEqual(report.merge_state, "unmerged")
        self.assertEqual(report.unpushed_commits, 0)
        self.assertEqual(report.verdict, Verdict.PUSHED)

    def test_commits_that_exist_only_locally_are_unsaved(self):
        path = self.box.worktree("local")
        self.box.commit(path, "a", "work")
        report = self.box.report(path)
        self.assertEqual(report.unpushed_commits, 1)
        self.assertEqual(report.verdict, Verdict.UNSAVED)

    def test_uncommitted_files_are_unsaved_even_when_branch_is_merged(self):
        path = self.box.worktree("dirty")
        with open(os.path.join(path, "note"), "w") as file:
            file.write("x")
        report = self.box.report(path)
        self.assertEqual(report.dirty_files, 1)
        self.assertEqual(report.verdict, Verdict.UNSAVED)

    def test_worktree_created_within_a_day_is_active(self):
        path = self.box.worktree("fresh")
        self.assertEqual(self.box.report(path, now=time.time()).verdict, Verdict.ACTIVE)

    def test_worktree_with_running_process_is_active(self):
        path = self.box.worktree("busy")
        self.assertEqual(self.box.report(path, activity=BusyActivity()).verdict, Verdict.ACTIVE)

    def test_deleted_remote_branch_is_reported(self):
        path = self.box.worktree("gone")
        self.box.commit(path, "a", "work")
        self.box.push(path, "gone")
        git(self.box.clone, "push", "-q", "origin", "--delete", "gone")
        self.assertTrue(self.box.report(path).upstream_gone)

    def test_location_outside_the_single_root_is_reported(self):
        inside = self.box.worktree("inside")
        outside = self.box.worktree("outside", inside_root=False)
        self.assertTrue(self.box.report(inside).inside_root)
        self.assertFalse(self.box.report(outside).inside_root)

    def test_detached_worktree_is_inspected(self):
        path = os.path.join(self.box.root, "service", "detached")
        git(self.box.clone, "worktree", "add", "-q", "--detach", path, "master")
        report = self.box.report(path)
        self.assertIsNone(report.branch)
        self.assertEqual(report.merge_state, "merged")

    def test_finder_returns_repositories_and_orphans(self):
        path = self.box.worktree("kept")
        orphan = os.path.join(self.box.base, "orphan")
        os.makedirs(orphan)
        with open(os.path.join(orphan, ".git"), "w") as file:
            file.write("gitdir: /nonexistent/.git/worktrees/orphan\n")
        scan = RepositoryFinder([self.box.base]).scan()
        self.assertIn(self.box.clone, scan.repositories)
        self.assertEqual(scan.orphans, [orphan])
        self.assertNotIn(path, scan.repositories)


if __name__ == "__main__":
    unittest.main()
