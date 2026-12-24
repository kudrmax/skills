#!/usr/bin/env python3
"""Lists every git worktree on the machine with the facts needed to decide whether it can be removed.

Read-only towards working files: it never deletes, moves or checks out anything.
"""
import argparse
import dataclasses
import enum
import glob
import json
import os
import re
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor

DAY = 86400
HOME = os.path.expanduser("~")
DEFAULT_ROOT = os.path.join(HOME, "worktrees")
DEFAULT_SCAN = [HOME, "/Users/Shared", "/private/tmp"]
PRUNED_DIRECTORIES = ["node_modules", ".Trash", "site-packages", "Pods", ".venv"]
BASE_CANDIDATES = ["origin/master", "origin/main", "origin/develop", "master", "main"]
DEPENDENCY_DIRECTORIES = {"node_modules/", ".venv/", "venv/", "vendor/", "build/", "dist/", "__pycache__/", ".gradle/"}


class Verdict(str, enum.Enum):
    ACTIVE = "active"
    REMOVABLE = "removable"
    UNSAVED = "unsaved"
    PUSHED = "pushed"


class GitError(Exception):
    pass


def run_git(cwd, *args, timeout=60):
    try:
        result = subprocess.run(
            ["git", "--no-optional-locks", *args], cwd=cwd, capture_output=True, text=True, timeout=timeout
        )
    except subprocess.TimeoutExpired as error:
        raise GitError(f"timeout: git {' '.join(args)}") from error
    if result.returncode != 0:
        raise GitError(result.stderr.strip() or f"git {' '.join(args)} failed")
    return result.stdout.strip()


def git_succeeds(cwd, *args):
    try:
        run_git(cwd, *args)
        return True
    except GitError:
        return False


@dataclasses.dataclass
class WorktreeEntry:
    path: str
    head: str
    branch: str | None


@dataclasses.dataclass
class WorktreeReport:
    path: str
    repository: str
    branch: str | None
    inside_root: bool
    size_mb: int
    last_commit_days: int | None
    age_days: int
    dirty_files: int
    ignored_files: list[str]
    unpushed_commits: int
    upstream_gone: bool
    merge_state: str
    base: str | None
    base_fetched_days: int | None
    remote_kind: str
    pull_request: dict | None
    processes: int
    hours_since_session: float | None
    changed_within_day: bool
    verdict: Verdict


class Repository:
    def __init__(self, path):
        self.path = path

    def worktrees(self):
        """Linked worktrees from the repository's own registry; the main checkout is not included."""
        blocks = [block for block in run_git(self.path, "worktree", "list", "--porcelain").split("\n\n") if block]
        entries = []
        for block in blocks[1:]:
            fields = dict((line.split(" ", 1) + [""])[:2] for line in block.splitlines())
            path = os.path.realpath(fields["worktree"])
            if os.path.isdir(path):
                branch = fields.get("branch", "").removeprefix("refs/heads/") or None
                entries.append(WorktreeEntry(path, fields.get("HEAD", ""), branch))
        return entries

    def base_ref(self):
        try:
            return run_git(self.path, "symbolic-ref", "-q", "--short", "refs/remotes/origin/HEAD")
        except GitError:
            pass
        for candidate in BASE_CANDIDATES:
            if git_succeeds(self.path, "rev-parse", "-q", "--verify", candidate):
                return candidate
        return None

    def remote_url(self):
        try:
            return run_git(self.path, "remote", "get-url", "origin")
        except GitError:
            return ""

    def remote_kind(self):
        url = self.remote_url()
        if not url:
            return "none"
        if "github.com" in url:
            return "github"
        if "stash." in url or "bitbucket" in url:
            return "stash"
        return "other"

    def base_fetched_days(self, now):
        fetch_head = os.path.join(run_git(self.path, "rev-parse", "--path-format=absolute", "--git-common-dir"), "FETCH_HEAD")
        if not os.path.exists(fetch_head):
            return None
        return int((now - os.path.getmtime(fetch_head)) / DAY)

    def fetch(self):
        return git_succeeds(self.path, "fetch", "--prune", "--quiet", "origin")


class MergeDetector:
    """Tells whether a commit's work already lives in the base branch, including squash and rebase merges."""

    def __init__(self, repository, base):
        self.cwd = repository.path
        self.base = base

    def state(self, commit):
        if not self.base:
            return "unknown"
        try:
            if git_succeeds(self.cwd, "merge-base", "--is-ancestor", commit, self.base):
                return "merged"
            fork_point = run_git(self.cwd, "merge-base", self.base, commit)
            if self._all_patches_present(commit):
                return "rebased"
            if self._combined_patch_present(commit, fork_point):
                return "squashed"
            return "unmerged"
        except GitError:
            return "unknown"

    def _all_patches_present(self, commit):
        marks = run_git(self.cwd, "cherry", self.base, commit).splitlines()
        return bool(marks) and all(mark.startswith("-") for mark in marks)

    def _combined_patch_present(self, commit, fork_point):
        probe = run_git(self.cwd, "commit-tree", f"{commit}^{{tree}}", "-p", fork_point, "-m", "squash probe")
        return run_git(self.cwd, "cherry", self.base, probe).startswith("-")


class Activity:
    """Signs that somebody is working in a directory right now."""

    def __init__(self):
        self._working_directories = None
        self._sessions = None

    def processes_in(self, path):
        if self._working_directories is None:
            output = subprocess.run(["lsof", "-a", "-d", "cwd", "-Fn"], capture_output=True, text=True).stdout
            self._working_directories = [line[1:] for line in output.splitlines() if line.startswith("n/")]
        return sum(1 for cwd in self._working_directories if cwd == path or cwd.startswith(path + os.sep))

    def hours_since_session(self, path):
        if self._sessions is None:
            self._sessions = {}
            for project in glob.glob(os.path.join(HOME, ".claude", "projects", "*")):
                transcripts = glob.glob(os.path.join(project, "*.jsonl"))
                if transcripts:
                    self._sessions[os.path.basename(project)] = max(map(os.path.getmtime, transcripts))
        encoded = re.sub(r"[^A-Za-z0-9]", "-", path)
        latest = [seen for name, seen in self._sessions.items() if name == encoded or name.startswith(encoded + "-")]
        return round((time.time() - max(latest)) / 3600, 1) if latest else None

    def changed_within_day(self, path):
        threshold = time.time() - DAY
        for directory, children, files in os.walk(path):
            children[:] = [child for child in children if child not in (".git", *PRUNED_DIRECTORIES)]
            for name in files:
                try:
                    if os.lstat(os.path.join(directory, name)).st_mtime > threshold:
                        return True
                except OSError:
                    continue
        return False


class GithubPullRequests:
    def find(self, repository, branch):
        slug = re.sub(r"^.*github\.com[:/]|\.git$", "", repository.remote_url())
        command = ["gh", "pr", "list", "--repo", slug, "--head", branch, "--state", "all", "--limit", "1", "--json", "number,state,url"]
        try:
            found = json.loads(subprocess.run(command, capture_output=True, text=True, timeout=20).stdout or "[]")
        except (OSError, subprocess.TimeoutExpired, json.JSONDecodeError):
            return None
        return found[0] if found else None


class WorktreeInspector:
    def __init__(self, root, activity, pull_requests=None, now=None):
        self.root = os.path.realpath(root)
        self.activity = activity
        self.pull_requests = pull_requests
        self.now = now or time.time()

    def inspect(self, repository, entry):
        path = entry.path
        base = repository.base_ref()
        merge_state = MergeDetector(repository, base).state(entry.head)
        status = run_git(path, "status", "--porcelain", "--ignored").splitlines()
        dirty = [line for line in status if not line.startswith("!!")]
        ignored = [line[3:] for line in status if line.startswith("!!") and line[3:] not in DEPENDENCY_DIRECTORIES]
        remote_kind = repository.remote_kind()
        report = WorktreeReport(
            path=path,
            repository=repository.path,
            branch=entry.branch,
            inside_root=path.startswith(self.root + os.sep),
            size_mb=self._size_mb(path),
            last_commit_days=self._days_since(run_git(path, "log", "-1", "--format=%ct", entry.head)),
            age_days=int((self.now - self._created(path)) / DAY),
            dirty_files=len(dirty),
            ignored_files=ignored[:20],
            unpushed_commits=int(run_git(path, "rev-list", "--count", entry.head, "--not", "--remotes")),
            upstream_gone=self._upstream_gone(repository, entry.branch),
            merge_state=merge_state,
            base=base,
            base_fetched_days=repository.base_fetched_days(self.now),
            remote_kind=remote_kind,
            pull_request=self._pull_request(repository, entry.branch, remote_kind),
            processes=self.activity.processes_in(path),
            hours_since_session=self.activity.hours_since_session(path),
            changed_within_day=self.activity.changed_within_day(path),
            verdict=Verdict.PUSHED,
        )
        report.verdict = self._verdict(report)
        return report

    def _verdict(self, report):
        recent_session = report.hours_since_session is not None and report.hours_since_session < 24
        if report.processes or recent_session or report.changed_within_day or report.age_days < 1:
            return Verdict.ACTIVE
        merged = report.merge_state in ("merged", "squashed", "rebased")
        if report.dirty_files or (report.unpushed_commits and not merged):
            return Verdict.UNSAVED
        return Verdict.REMOVABLE if merged else Verdict.PUSHED

    def _pull_request(self, repository, branch, remote_kind):
        if not (self.pull_requests and branch and remote_kind == "github"):
            return None
        return self.pull_requests.find(repository, branch)

    def _upstream_gone(self, repository, branch):
        if not branch:
            return False
        return "gone" in run_git(repository.path, "for-each-ref", "--format=%(upstream:track)", f"refs/heads/{branch}")

    def _days_since(self, timestamp):
        return int((self.now - int(timestamp)) / DAY) if timestamp else None

    def _created(self, path):
        stat = os.stat(run_git(path, "rev-parse", "--path-format=absolute", "--git-dir"))
        return getattr(stat, "st_birthtime", stat.st_ctime)

    def _size_mb(self, path):
        output = subprocess.run(["du", "-sk", path], capture_output=True, text=True).stdout
        return int(output.split()[0]) // 1024 if output else 0


@dataclasses.dataclass
class Scan:
    repositories: list[str]
    orphans: list[str]


class RepositoryFinder:
    """Finds every repository with a working directory, and worktree directories whose repository is gone."""

    def __init__(self, roots):
        self.roots = [os.path.realpath(root) for root in roots if os.path.isdir(root)]

    def scan(self):
        starts = []
        for root in self.roots:
            starts += [entry.path for entry in os.scandir(root) if entry.is_dir(follow_symlinks=False) and entry.name != ".git"]
        with ThreadPoolExecutor(8) as pool:
            found = [path for paths in pool.map(self._find, starts) for path in paths]
        found += [os.path.join(root, ".git") for root in self.roots if os.path.exists(os.path.join(root, ".git"))]
        repositories, orphans = [], []
        for marker in found:
            if os.path.isdir(marker):
                repositories.append(os.path.dirname(marker))
            elif self._is_orphan(marker):
                orphans.append(os.path.dirname(marker))
        return Scan(sorted(set(repositories)), sorted(set(orphans)))

    def _find(self, start):
        prune = []
        for name in PRUNED_DIRECTORIES:
            prune += ["-name", name, "-o"]
        command = ["find", start, "(", *prune[:-1], ")", "-prune", "-o", "-name", ".git", "-print", "-prune"]
        return subprocess.run(command, capture_output=True, text=True).stdout.splitlines()

    def _is_orphan(self, marker):
        try:
            with open(marker, errors="ignore") as file:
                match = re.match(r"gitdir: (.*)", file.read().strip())
        except OSError:
            return False
        if not match or "/modules/" in match.group(1):
            return False
        return not os.path.exists(os.path.join(os.path.dirname(marker), match.group(1)))


class Audit:
    def __init__(self, root, scan_roots, fetch):
        self.root = root
        self.scan_roots = scan_roots
        self.fetch = fetch

    def run(self):
        scan = RepositoryFinder(self.scan_roots).scan()
        inspector = WorktreeInspector(self.root, Activity(), GithubPullRequests())
        jobs, fetch_failed, errors = [], [], []
        for path in scan.repositories:
            repository = Repository(path)
            try:
                entries = repository.worktrees()
            except GitError as error:
                errors.append({"repository": path, "error": str(error)})
                continue
            if entries and self.fetch and not repository.fetch():
                fetch_failed.append(path)
            jobs += [(repository, entry) for entry in entries]
        reports = []
        with ThreadPoolExecutor(8) as pool:
            for (repository, entry), outcome in zip(jobs, pool.map(lambda job: self._inspect(inspector, *job), jobs)):
                if isinstance(outcome, WorktreeReport):
                    reports.append(outcome)
                else:
                    errors.append({"worktree": entry.path, "error": outcome})
        return {
            "root": self.root,
            "scanned": self.scan_roots,
            "skipped_directory_names": PRUNED_DIRECTORIES,
            "repositories_found": len(scan.repositories),
            "fetch_failed": fetch_failed,
            "orphans": scan.orphans,
            "errors": errors,
            "worktrees": [dataclasses.asdict(report) for report in sorted(reports, key=lambda r: (r.repository, r.path))],
        }

    def _inspect(self, inspector, repository, entry):
        try:
            return inspector.inspect(repository, entry)
        except (GitError, OSError, ValueError) as error:
            return str(error)


def summary(result):
    worktrees = result["worktrees"]
    lines = [f"repositories {result['repositories_found']}, worktrees {len(worktrees)}, orphans {len(result['orphans'])}, errors {len(result['errors'])}"]
    for verdict in Verdict:
        group = [w for w in worktrees if w["verdict"] == verdict]
        lines.append(f"{verdict.value}: {len(group)} worktrees, {sum(w['size_mb'] for w in group)} MB")
    outside = [w for w in worktrees if not w["inside_root"]]
    lines.append(f"outside {result['root']}: {len(outside)}")
    if result["fetch_failed"]:
        lines.append(f"fetch failed in {len(result['fetch_failed'])} repositories: merge states there rely on stale data")
    return "\n".join(lines)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", default=DEFAULT_ROOT, help="the single directory where worktrees are meant to live")
    parser.add_argument("--scan", nargs="+", default=DEFAULT_SCAN, help="directories searched for repositories")
    parser.add_argument("--fetch", action="store_true", help="run git fetch --prune in every repository that has worktrees")
    parser.add_argument("--out", required=True, help="file for the full JSON report")
    arguments = parser.parse_args()
    result = Audit(arguments.root, arguments.scan, arguments.fetch).run()
    with open(arguments.out, "w") as file:
        json.dump(result, file, ensure_ascii=False, indent=1)
    print(summary(result))
    print(f"full report: {arguments.out}")


if __name__ == "__main__":
    sys.exit(main())
