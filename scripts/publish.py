#!/usr/bin/env python3
# Copyright 2026 LabRat contributors
# SPDX-License-Identifier: Apache-2.0

"""Publish a LabRat release to a public repository without the private history.

The private repository keeps its full history. The public repository gets
one commit per release, holding exactly a snapshot of the private release
branch, plus the pull requests contributors made and the maintainer
merged there. Those are brought back into the private repository with
``import`` before any release, so a release never drops them.

Public repository layout:

- ``release-snapshots``: one commit per release holding exactly the
  exported tree; each one's parent is the previous release's snapshot.
- ``main``: what people clone. Each release adds a release commit whose
  tree is the new snapshot's and whose parents are ``main``'s previous
  head and the snapshot, so ``main`` moves forward and keeps every merged
  pull request in its history. On the first release, a starter commit the
  host made (a placeholder README) is merged and overwritten where the
  release has the same file.
- ``v<version>``: an annotated tag on that release commit.

The snapshot is ``git archive`` of the release branch, so files marked
``export-ignore`` in ``.gitattributes`` are left out. Before anything is
written to the public repository, the snapshot must pass three checks: no
private files (local configuration, credentials, ``data/``, databases), no
line matching a pattern in the ignored denylist
(``data/publish-denylist.txt``, one regular expression per line), and the
validation gate run on the snapshot itself. Every commit on public
``main``'s first-parent line since the last release must also have a
private counterpart in the release branch (an imported pull request, found
through the ``refs/notes/public`` notes ``import`` writes), or the release
is refused.

``export`` stages the release in the public clone and writes a release
record (``.git/labrat-release-<version>.json``) pinning the private commit
it exported and every public ref before and after staging. After the push,
``finalize`` checks the remote holds exactly the staged release, tags the
pinned private commit ``v<version>`` (where ``scripts/changelog.py`` starts
the next release's notes), and cuts ``version/<next>`` from it with every
version string bumped (patch by default), in a temporary worktree.
``export --push`` pushes atomically and finalizes on success; a refused
push is undone with ``discard``, which only touches the staged attempt.
When the snapshot has a ``CHANGELOG.md``, it must have a ``## <version>``
entry.

``import --pr <n>`` brings a pull request merged on GitHub back as a
private ``contrib/`` branch: the contributor's own commits applied
unchanged onto the private counterpart of where their branch left
``main``, merged with GitHub's merge message, checked file by file against
GitHub's merge, and noted. ``--check`` rehearses it before the GitHub
merge. Usage::

    # Preview: build and check the snapshot, change nothing.
    .venv/bin/python scripts/publish.py export --public ../labrat-public --dry-run
    # Stage the release, push it, and finish the private side in one go.
    .venv/bin/python scripts/publish.py export --public ../labrat-public --push
    # After a manual push instead, finish the private side.
    .venv/bin/python scripts/publish.py finalize --public ../labrat-public --version 0.5.7
    # Undo a staged release whose push was refused.
    .venv/bin/python scripts/publish.py discard --public ../labrat-public --version 0.5.7
    # Before merging pull request 19 on GitHub, then after.
    .venv/bin/python scripts/publish.py import --public ../labrat-public --pr 19 --check
    .venv/bin/python scripts/publish.py import --public ../labrat-public --pr 19 --name linux-health
    # Only roll the version forward.
    .venv/bin/python scripts/publish.py bump --part patch
"""

from __future__ import annotations

import argparse
import fnmatch
import io
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import urllib.error
import urllib.request


ROOT = Path(__file__).resolve().parents[1]
SNAPSHOT_BRANCH = "release-snapshots"
PUBLIC_BRANCH = "main"
DEFAULT_DENYLIST = ROOT / "data" / "publish-denylist.txt"
#: Notes ``import`` writes on private commits: ``public: <public commit>``.
NOTES_REF = "refs/notes/public"
GITHUB_API = "https://api.github.com"
#: Every file that carries the version, with the pattern whose group is it.
VERSION_FILES = {
    "pyproject.toml": re.compile(r'^version = "([^"]+)"$', re.M),
    "src/labrat/__init__.py": re.compile(r'^__version__ = "([^"]+)"$', re.M),
}
BUMP_PARTS = ("major", "minor", "patch")
#: Paths that must never reach the public repository, as fnmatch patterns
#: against the snapshot's relative paths (``.gitignore`` already keeps them
#: out of Git; this catches one tracked by mistake).
FORBIDDEN = (
    "local_config.toml", "*/local_config.toml", "AGENT-ENV-CREDS*", "*/AGENT-ENV-CREDS*",
    "creds.txt", "*.env", "data/*", "deploy/data/*", "deploy/config/*", "*.db", "*.sqlite*",
)


class PublishError(Exception):
    """A check failed or Git refused; the message says what to do."""


def git(repo, *args, data=None):
    """Run a Git command in a repository and return its output.

    Args:
        repo: The repository's working directory.
        *args: Git's arguments.
        data: Optional bytes for standard input.

    Returns:
        bytes: The command's standard output.

    Raises:
        PublishError: When Git exits non-zero.
    """
    result = subprocess.run(["git", "-C", str(repo), *args], input=data, capture_output=True)
    if result.returncode:
        message = result.stderr.decode(errors="replace").strip() or result.stdout.decode(errors="replace").strip()
        raise PublishError(f"git {' '.join(args)}: {message}")
    return result.stdout


def git_text(repo, *args):
    """Run a Git command and return its output as stripped text.

    Args:
        repo: The repository's working directory.
        *args: Git's arguments.

    Returns:
        str: Standard output without surrounding whitespace.
    """
    return git(repo, *args).decode().strip()


def has_ref(repo, ref):
    """Say whether a ref (branch, tag, or commit) exists.

    Args:
        repo: The repository's working directory.
        ref: The ref to look up.

    Returns:
        bool: True when it resolves to a commit.
    """
    try:
        git(repo, "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}")
    except PublishError:
        return False
    return True


def export_tree(source, ref, dest):
    """Extract a ref's tree, without ``export-ignore`` paths, into a folder.

    Args:
        source: The private repository.
        ref: The commit or branch to export.
        dest: An empty folder to fill.

    Returns:
        None
    """
    archive = git(source, "archive", "--format=tar", ref)
    with tarfile.open(fileobj=io.BytesIO(archive)) as tar:
        tar.extractall(dest, filter="data")


def snapshot_files(root):
    """List a snapshot's files as relative POSIX paths.

    Args:
        root: The snapshot folder.

    Returns:
        list[str]: Every file and symlink, sorted.
    """
    found = []
    for folder, dirs, files in os.walk(root):
        for name in files + [d for d in dirs if (Path(folder) / d).is_symlink()]:
            found.append((Path(folder) / name).relative_to(root).as_posix())
    return sorted(found)


def load_denylist(path):
    """Read the denylist's regular expressions, skipping blanks and comments.

    Args:
        path: The denylist file.

    Returns:
        list[re.Pattern]: The compiled patterns.

    Raises:
        PublishError: When the file is missing, empty, or has a bad pattern.
    """
    if not Path(path).is_file():
        raise PublishError(
            f"no denylist at {path}: create it (it is ignored by Git) with one regular expression "
            "per line for text that must never be published, such as private hostnames"
        )
    patterns = []
    for number, line in enumerate(Path(path).read_text().splitlines(), 1):
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        try:
            patterns.append(re.compile(line))
        except re.error as error:
            raise PublishError(f"{path}:{number}: bad pattern ({error})") from error
    if not patterns:
        raise PublishError(f"{path} has no patterns")
    return patterns


def literal_hint(pattern):
    """Find text a pattern cannot match without, for a cheap first test.

    The denylist is mostly exact names wrapped in boundary lookarounds, so
    a plain substring test rules most files out far faster than the
    regular expression.

    Args:
        pattern: A compiled denylist pattern.

    Returns:
        str | None: Lowercase text every match contains, or None when the
            pattern is not a simple literal.
    """
    source = re.sub(r"^\(\?[aiLmsux]+\)", "", pattern.pattern)
    source = re.sub(r"^\(\?<!\[[^\]]*\]\)", "", source)
    source = re.sub(r"\(\?!\[[^\]]*\]\)$", "", source)
    if re.search(r"(?<!\\)[][(){}*+?|^$.]", source):
        return None
    return re.sub(r"\\(.)", r"\1", source).lower() or None


def check_snapshot(root, patterns):
    """Find private files and denylisted text in a snapshot.

    Problems name the file, line, and denylist pattern number, never the
    matched text, so the report itself is safe to paste anywhere.

    Args:
        root: The snapshot folder.
        patterns: Compiled denylist patterns.

    Returns:
        list[str]: One line per problem; empty when the snapshot is clean.
    """
    problems = []
    hints = [literal_hint(pattern) for pattern in patterns]
    for relative in snapshot_files(root):
        if any(fnmatch.fnmatch(relative, rule) for rule in FORBIDDEN):
            problems.append(f"{relative}: private file")
            continue
        path = Path(root) / relative
        if path.is_symlink():
            continue
        text = path.read_bytes().decode("utf-8", errors="ignore")
        lowered = f"{relative}\n{text}".lower()
        for index, (pattern, hint) in enumerate(zip(patterns, hints), 1):
            if hint is not None and hint not in lowered:
                continue
            if pattern.search(relative):
                problems.append(f"{relative}: path matches denylist pattern {index}")
            if not pattern.search(text):
                continue
            for number, line in enumerate(text.splitlines(), 1):
                if pattern.search(line):
                    problems.append(f"{relative}:{number}: denylist pattern {index}")
    return problems


def run_gate(snapshot):
    """Run the validation gate against the snapshot's own code.

    The snapshot borrows this checkout's virtualenv, with ``src`` first on
    the import path so the tests exercise the snapshot, not this checkout.

    Args:
        snapshot: The snapshot folder.

    Returns:
        tuple[bool, str]: Whether it passed, and the gate's output.
    """
    venv = Path(snapshot) / ".venv"
    if not venv.exists():
        venv.symlink_to(ROOT / ".venv")
    env = dict(os.environ, PYTHONPATH=str(Path(snapshot) / "src"))
    result = subprocess.run(
        [str(venv / "bin" / "python"), "scripts/gate.py"],
        cwd=snapshot, env=env, capture_output=True, text=True,
    )
    venv.unlink()
    return result.returncode == 0, (result.stdout + result.stderr).strip()


def tree_version(root):
    """Read the version from a tree, requiring every version file to agree.

    Args:
        root: A snapshot folder or working tree.

    Returns:
        str: The version.

    Raises:
        PublishError: When a file lacks it or the files disagree.
    """
    found = {}
    for relative, pattern in VERSION_FILES.items():
        path = Path(root) / relative
        match = pattern.search(path.read_text()) if path.is_file() else None
        if not match:
            raise PublishError(f"no version in {relative}")
        found[relative] = match.group(1)
    if len(set(found.values())) != 1:
        raise PublishError("version files disagree: " + ", ".join(f"{k} {v}" for k, v in found.items()))
    return next(iter(found.values()))


def next_version(version, part):
    """Roll a ``major.minor.patch`` version forward.

    Args:
        version: The released version, such as ``0.5.0``.
        part: ``major``, ``minor``, or ``patch``.

    Returns:
        str: The next version, with lower parts reset to zero.

    Raises:
        PublishError: When the version is not three numbers.
    """
    if not re.fullmatch(r"\d+\.\d+\.\d+", version):
        raise PublishError(f"cannot bump {version!r}: expected major.minor.patch")
    numbers = [int(n) for n in version.split(".")]
    index = BUMP_PARTS.index(part)
    numbers[index] += 1
    numbers[index + 1:] = [0] * (2 - index)
    return ".".join(map(str, numbers))


def set_version(root, version):
    """Write a version into every version file of a working tree.

    Args:
        root: The working tree.
        version: The new version.

    Returns:
        None
    """
    for relative, pattern in VERSION_FILES.items():
        path = Path(root) / relative
        text = path.read_text()
        start, end = pattern.search(text).span(1)
        path.write_text(text[:start] + version + text[end:])


def roll_forward(source, ref, released, part):
    """Commit the next version on a new private branch cut from the release.

    Args:
        source: The private repository.
        ref: The released commit or branch.
        released: The version just released.
        part: Which part to bump.

    Returns:
        str: The new branch's name.

    Raises:
        PublishError: When the branch already exists or Git refuses.
    """
    upcoming = next_version(released, part)
    branch = f"version/{upcoming}"
    if has_ref(source, f"refs/heads/{branch}"):
        raise PublishError(f"{branch} already exists in {source}")
    with tempfile.TemporaryDirectory(prefix="labrat-bump-") as temp:
        work = Path(temp) / "work"
        git(source, "worktree", "add", "--quiet", "-b", branch, str(work), ref)
        try:
            set_version(work, upcoming)
            git(work, "commit", "--quiet", "--all", "-m", f"Start {upcoming} after releasing {released}")
        finally:
            git(source, "worktree", "remove", "--force", str(work))
    return branch


def replace_worktree(repo, snapshot):
    """Make a working tree's files exactly the snapshot's, keeping ``.git``.

    Args:
        repo: The public repository's working directory.
        snapshot: The snapshot folder.

    Returns:
        None
    """
    for entry in Path(repo).iterdir():
        if entry.name == ".git":
            continue
        if entry.is_dir() and not entry.is_symlink():
            shutil.rmtree(entry)
        else:
            entry.unlink()
    shutil.copytree(snapshot, repo, symlinks=True, dirs_exist_ok=True)


def check_public(public, tag):
    """Refuse to work in a public repository that is not ready.

    Args:
        public: The public repository's working directory.
        tag: The release tag about to be created.

    Returns:
        None

    Raises:
        PublishError: When it has local changes or no Git identity, the
            tag exists, or a branch is behind its remote.
    """
    if git_text(public, "status", "--porcelain"):
        raise PublishError(f"{public} has uncommitted changes; commit or discard them first")
    try:
        git(public, "var", "GIT_COMMITTER_IDENT")
    except PublishError as error:
        raise PublishError(
            f"{public} has no Git identity; set the name and email public commits should carry "
            f"with `git -C {public} config user.name ...` and `user.email ...`"
        ) from error
    if has_ref(public, f"refs/tags/{tag}"):
        raise PublishError(f"tag {tag} already exists in {public}; bump the version")
    remotes = git_text(public, "remote").split()
    if "origin" not in remotes:
        return
    git(public, "fetch", "--quiet", "--tags", "origin")
    for branch in (PUBLIC_BRANCH, SNAPSHOT_BRANCH):
        remote = f"origin/{branch}"
        if has_ref(public, remote) and has_ref(public, branch):
            if git_text(public, "rev-list", "--count", f"{branch}..{remote}") != "0":
                raise PublishError(f"{branch} is behind {remote} in {public}; pull it first")
        elif has_ref(public, remote):
            git(public, "branch", "--quiet", branch, remote)


def ref_value(repo, ref):
    """Read a ref's value without peeling it, or None when it doesn't exist.

    Args:
        repo: The repository's working directory.
        ref: A full ref name, such as ``refs/tags/v0.5.7``.

    Returns:
        str | None: The object name (a tag object for an annotated tag).
    """
    result = subprocess.run(["git", "-C", str(repo), "rev-parse", "--verify", "--quiet", ref],
                            capture_output=True, text=True)
    return result.stdout.strip() if result.returncode == 0 else None


def is_ancestor(repo, older, newer):
    """Say whether one commit is an ancestor of (or the same as) another.

    Args:
        repo: The repository's working directory.
        older: The possible ancestor.
        newer: The descendant.

    Returns:
        bool: True when ``older`` is reachable from ``newer``.
    """
    return subprocess.run(["git", "-C", str(repo), "merge-base", "--is-ancestor", older, newer],
                          capture_output=True).returncode == 0


def parents_of(repo, commit):
    """List a commit's parents.

    Args:
        repo: The repository's working directory.
        commit: The commit.

    Returns:
        list[str]: Parent commit names, first parent first.
    """
    return git_text(repo, "rev-list", "--parents", "-n", "1", commit).split()[1:]


def public_notes(source):
    """Map public commits to the private commits whose notes name them.

    ``import`` notes every private commit it makes with ``public: <sha>``
    under :data:`NOTES_REF`.

    Args:
        source: The private repository.

    Returns:
        dict[str, list[str]]: Public commit name to private commit names.
    """
    found = {}
    if ref_value(source, NOTES_REF) is None:
        return found
    for line in git_text(source, "notes", f"--ref={NOTES_REF}", "list").splitlines():
        blob, private = line.split()
        match = re.search(r"^public: ([0-9a-f]{40})$", git_text(source, "cat-file", "-p", blob), re.M)
        if match:
            found.setdefault(match.group(1), []).append(private)
    return found


def counterpart(public, source, commit, notes):
    """Find a public commit's private counterpart; never guess one.

    A public release commit maps to the private tag of the same name, and
    any other public commit to the private commit whose note names it.

    Args:
        public: The public repository.
        source: The private repository.
        commit: The public commit's full name.
        notes: :func:`public_notes` of the private repository.

    Returns:
        str | None: The private commit, or None when there is none.
    """
    for tag in git_text(public, "tag", "--points-at", commit, "--list", "v*").split():
        private = ref_value(source, f"refs/tags/{tag}^{{commit}}")
        if private:
            return private
    found = notes.get(commit) or []
    return found[0] if found else None


def last_release_commit(public):
    """Find the newest release commit on public ``main``'s first-parent line.

    Args:
        public: The public repository.

    Returns:
        str | None: Its full name, or None before the first release.
    """
    try:
        tag = git_text(public, "describe", "--tags", "--abbrev=0", "--match", "v*", "--first-parent",
                       PUBLIC_BRANCH)
    except PublishError:
        return None
    return git_text(public, "rev-parse", f"{tag}^{{commit}}")


def uncovered_public_commits(public, source, ref):
    """List public ``main`` commits since the last release the release lacks.

    Every commit on ``main``'s first-parent line since the last release
    commit needs a private counterpart reachable from the release branch:
    otherwise the release, whose tree is the private snapshot, would
    silently undo it.

    Args:
        public: The public repository.
        source: The private repository.
        ref: The private release branch (or commit) being exported.

    Returns:
        list[str]: The uncovered public commits, oldest first.
    """
    last = last_release_commit(public)
    if last is None:
        return []
    notes = public_notes(source)
    gaps = []
    for commit in git_text(public, "rev-list", "--reverse", "--first-parent", f"{last}..{PUBLIC_BRANCH}").split():
        private = counterpart(public, source, commit, notes)
        if private is None or not is_ancestor(source, private, ref):
            gaps.append(commit)
    return gaps


def commit_snapshot(public, snapshot, version):
    """Commit the snapshot on the snapshot branch and add the release to main.

    A release commit takes the snapshot's tree exactly, with ``main``'s
    head and the snapshot as parents, so ``main`` moves forward. On the
    first release into a repository the host created with a starter commit
    (unrelated history), the snapshot is merged instead, its version of
    any file both have replacing the starter's; files only the starter has
    are kept and listed.

    Args:
        public: The public repository's working directory.
        snapshot: The snapshot folder.
        version: The release version.

    Returns:
        str | None: ``release`` when the release commit (or the first
            snapshot) is ``main``, ``starter`` when it was merged into the
            host's starter commit, and None when that merge stopped on a
            conflict for the owner.

    Raises:
        PublishError: When the release changes nothing.
    """
    first = not has_ref(public, SNAPSHOT_BRANCH)
    if first:
        git(public, "checkout", "--quiet", "--orphan", SNAPSHOT_BRANCH)
    else:
        git(public, "checkout", "--quiet", SNAPSHOT_BRANCH)
    replace_worktree(public, snapshot)
    git(public, "add", "--all")
    if not first and subprocess.run(["git", "-C", str(public), "diff", "--cached", "--quiet"]).returncode == 0:
        git(public, "checkout", "--quiet", PUBLIC_BRANCH)
        raise PublishError("the release branch matches the last published snapshot; nothing to publish")
    git(public, "commit", "--quiet", "-m", f"Snapshot {version}")
    if not has_ref(public, PUBLIC_BRANCH):
        git(public, "branch", PUBLIC_BRANCH, SNAPSHOT_BRANCH)
        git(public, "checkout", "--quiet", PUBLIC_BRANCH)
        return "release"
    git(public, "checkout", "--quiet", PUBLIC_BRANCH)
    starter = subprocess.run(["git", "-C", str(public), "merge-base", PUBLIC_BRANCH, SNAPSHOT_BRANCH],
                             capture_output=True).returncode != 0
    if not starter:
        release = git_text(public, "commit-tree", f"{SNAPSHOT_BRANCH}^{{tree}}", "-p", PUBLIC_BRANCH,
                           "-p", SNAPSHOT_BRANCH, "-m", f"Release {version}")
        git(public, "reset", "--quiet", "--hard", release)
        return "release"
    # main holds only what the host created with the repository (a
    # placeholder README, say): the release's version of a shared file wins.
    merge = ["merge", "--no-ff", "--allow-unrelated-histories", "-X", "theirs", "-m", f"Release {version}",
             SNAPSHOT_BRANCH]
    result = subprocess.run(["git", "-C", str(public), *merge], capture_output=True, text=True)
    if result.returncode == 0:
        released = set(git_text(public, "ls-tree", "-r", "--name-only", SNAPSHOT_BRANCH).splitlines())
        kept = sorted(set(git_text(public, "ls-tree", "-r", "--name-only", PUBLIC_BRANCH).splitlines()) - released)
        if kept:
            print("publish: kept from the repository's starter commit: " + ", ".join(kept))
    return "starter" if result.returncode == 0 else None


def record_path(public, version):
    """Locate a staged release's record in the public clone's Git folder.

    Args:
        public: The public repository.
        version: The release version.

    Returns:
        Path: ``.git/labrat-release-<version>.json``.
    """
    return Path(git_text(public, "rev-parse", "--absolute-git-dir")) / f"labrat-release-{version}.json"


def release_refs(tag):
    """Name the public refs a release stages.

    Args:
        tag: The release tag, such as ``v0.5.7``.

    Returns:
        tuple[str, str, str]: ``main``, the snapshot branch, and the tag.
    """
    return f"refs/heads/{PUBLIC_BRANCH}", f"refs/heads/{SNAPSHOT_BRANCH}", f"refs/tags/{tag}"


def read_record(public, version):
    """Load a staged release's record.

    Args:
        public: The public repository.
        version: The release version.

    Returns:
        dict: The record ``export`` wrote.

    Raises:
        PublishError: When there is none.
    """
    path = record_path(public, version)
    if not path.is_file():
        raise PublishError(f"no staged release {version} in {public} ({path.name} is missing)")
    return json.loads(path.read_text())


def remote_refs(public, refs):
    """Read refs from the public clone's ``origin``.

    Args:
        public: The public repository.
        refs: Full ref names.

    Returns:
        dict[str, str]: The ones the remote has, with their values.

    Raises:
        PublishError: When the remote can't be read; the answer is unknown.
    """
    found = {}
    for line in git_text(public, "ls-remote", "origin", *refs).splitlines():
        value, name = line.split("\t")
        if name in refs:
            found[name] = value
    return found


def finalize_release(source, public, version, part):
    """Finish the private side of a release that is fully and exactly public.

    Safe to rerun: an existing private tag or ``version/<next>`` branch is
    kept when it matches and stops the run when it doesn't; nothing is
    moved or recreated.

    Args:
        source: The private repository.
        public: The public repository.
        version: The released version.
        part: Which version part ``version/<next>`` bumps, or ``none``.

    Returns:
        int: The exit status.

    Raises:
        PublishError: When the remote doesn't hold exactly the staged
            release, can't be read, or a private ref doesn't match.
    """
    record = read_record(public, version)
    tag, pinned = record["tag"], record["private_commit"]
    remote = remote_refs(public, release_refs(tag))
    for ref in release_refs(tag):
        if remote.get(ref) != record["staged"][ref]:
            raise PublishError(f"origin's {ref} is not the staged release; nothing changed. Push the release "
                               "first, or discard it")
    released, before = record["staged"][release_refs(tag)[0]], record["remote"][release_refs(tag)[0]]
    if before and parents_of(public, released)[0] != before:
        raise PublishError(f"the published {PUBLIC_BRANCH} doesn't follow the {PUBLIC_BRANCH} export read; "
                           "nothing changed")
    existing = ref_value(source, f"refs/tags/{tag}")
    if existing is None:
        git(source, "tag", "-a", tag, pinned, "-m", f"LabRat {version}, released")
        print(f"publish: tagged the released private commit {pinned[:12]} {tag}")
    elif git_text(source, "rev-parse", f"{tag}^{{commit}}") != pinned:
        raise PublishError(f"{source} already has {tag} on another commit; a tag is never moved")
    else:
        print(f"publish: {tag} is already on the released private commit")
    pushes = [(tag, f"refs/tags/{tag}")]
    if part != "none":
        upcoming = next_version(version, part)
        branch = f"version/{upcoming}"
        if not has_ref(source, f"refs/heads/{branch}"):
            roll_forward(source, pinned, version, part)
            print(f"publish: {branch} starts the next version")
        else:
            with tempfile.TemporaryDirectory(prefix="labrat-version-") as temp:
                export_tree(source, branch, temp)
                found = tree_version(temp)
            if parents_of(source, branch)[:1] != [pinned] or found != upcoming:
                raise PublishError(f"{branch} exists but isn't the next version cut from {tag}; fix it by hand")
            print(f"publish: {branch} already starts the next version")
        pushes.append((branch, f"refs/heads/{branch}"))
    if "origin" in git_text(source, "remote").split():
        try:
            published = remote_refs(source, [ref for _, ref in pushes])
        except PublishError:
            published = {}
        pushes = [(name, ref) for name, ref in pushes if published.get(ref) != ref_value(source, ref)]
    record_path(public, version).unlink()
    if pushes:
        print(f"publish: push the private side with: git -C {source} push origin "
              + " ".join(name for name, _ in pushes))
    if part != "none":
        print("publish: then merge the version branch into main")
    return 0


def discard_release(public, version):
    """Undo a staged release that was never published, and nothing else.

    Args:
        public: The public repository.
        version: The staged version.

    Returns:
        None

    Raises:
        PublishError: When the clone has local changes, a staged ref
            moved, the remote can't be read or holds part of the release,
            or this was the repository's first release.
    """
    record = read_record(public, version)
    tag = record["tag"]
    if git_text(public, "status", "--porcelain"):
        raise PublishError(f"{public} has uncommitted changes; nothing discarded")
    for ref in release_refs(tag):
        if ref_value(public, ref) != record["staged"][ref]:
            raise PublishError(f"{ref} moved since the release was staged; nothing discarded")
    remote = remote_refs(public, release_refs(tag))
    if any(remote.get(ref) == record["staged"][ref] for ref in release_refs(tag)):
        raise PublishError("the remote already has part of this release; nothing discarded. The owner decides")
    if any(record["before"][ref] is None for ref in release_refs(tag)[:2]):
        raise PublishError("this was the repository's first release; reset its branches by hand")
    git(public, "checkout", "--quiet", "--detach")
    for ref in release_refs(tag)[:2]:
        git(public, "update-ref", ref, record["before"][ref], record["staged"][ref])
    git(public, "tag", "--delete", tag)
    git(public, "checkout", "--quiet", "--force", PUBLIC_BRANCH)
    record_path(public, version).unlink()


def export(args):
    """Build, check, and stage a release in the public repository.

    Args:
        args: Parsed command-line arguments.

    Returns:
        int: The exit status.

    Raises:
        PublishError: When the release branch is missing or a step fails.
    """
    source, public = Path(args.source), Path(args.public)
    ref = args.branch
    if args.remote:
        git(source, "fetch", "--quiet", args.remote, args.branch)
        # Never forced: notes made by an import that isn't pushed yet stay.
        subprocess.run(["git", "-C", str(source), "fetch", "--quiet", args.remote, f"{NOTES_REF}:{NOTES_REF}"],
                       capture_output=True)
        ref = f"{args.remote}/{args.branch}"
    if not has_ref(source, ref):
        raise PublishError(f"{source} has no {ref}; create the release branch first")
    pinned = git_text(source, "rev-parse", f"{ref}^{{commit}}")
    patterns = load_denylist(args.denylist)
    with tempfile.TemporaryDirectory(prefix="labrat-release-") as temp:
        snapshot = Path(temp) / "tree"
        snapshot.mkdir()
        export_tree(source, ref, snapshot)
        version = args.version or tree_version(snapshot)
        tag = f"v{version}"
        print(f"publish: {ref} ({pinned[:12]}) as {tag}, {len(snapshot_files(snapshot))} files")
        changelog = snapshot / "CHANGELOG.md"
        if changelog.is_file() and not re.search(rf"^## {re.escape(version)}\b", changelog.read_text(), re.M):
            raise PublishError(f"CHANGELOG.md has no '## {version}' entry; add one (scripts/changelog.py drafts it)")
        if has_ref(source, f"refs/tags/{tag}"):
            raise PublishError(f"{source} already has tag {tag}; bump the version")
        problems = check_snapshot(snapshot, patterns)
        if problems:
            print("publish: the snapshot is not safe to publish:", *problems, sep="\n  ", file=sys.stderr)
            return 1
        print("publish: no private files or denylisted text")
        if not args.skip_gate:
            ok, output = run_gate(snapshot)
            print("\n".join("  " + line for line in output.splitlines()[-6:]))
            if not ok:
                print("publish: the gate fails on the snapshot", file=sys.stderr)
                return 1
        if args.dry_run:
            print("publish: dry run, public repository untouched")
            return 0
        if record_path(public, version).exists():
            raise PublishError(f"release {version} is already staged in {public}; finalize or discard it first")
        check_public(public, tag)
        gaps = uncovered_public_commits(public, source, ref) if has_ref(public, PUBLIC_BRANCH) else []
        if gaps:
            print(f"publish: public {PUBLIC_BRANCH} has changes the release doesn't include; import each one "
                  "(publish.py import --pr <n>) and merge it into the release branch first:", file=sys.stderr)
            for commit in gaps:
                print(f"  {git_text(public, 'log', '-1', '--format=%h %s', commit)}", file=sys.stderr)
            return 1
        names = release_refs(tag)
        before = {name: ref_value(public, name) for name in names[:2]}
        remote = {name: ref_value(public, name.replace("refs/heads/", "refs/remotes/origin/")) for name in names[:2]}
        made = commit_snapshot(public, snapshot, version)
        if made is None:
            print(
                f"publish: the merge into {PUBLIC_BRANCH} conflicts with the starter commit. In {public}, "
                f"resolve the conflicts, `git commit`, then `git tag -a {tag} -m 'LabRat {version}'` "
                "and push as below.",
                file=sys.stderr,
            )
            return 1
    git(public, "tag", "-a", tag, "-m", f"LabRat {version}")
    snapshot_tree = git_text(public, "rev-parse", f"{SNAPSHOT_BRANCH}^{{tree}}")
    if made == "release" and git_text(public, "rev-parse", f"{tag}^{{tree}}") != snapshot_tree:
        raise PublishError(f"{tag}'s tree differs from the snapshot; nothing is pushed. Discard the release")
    record = {"version": version, "tag": tag, "private_commit": pinned, "private_ref": ref, "before": before,
              "remote": remote, "staged": {name: ref_value(public, name) for name in names}}
    record_path(public, version).write_text(json.dumps(record, indent=2) + "\n")
    push = ["push", "--atomic", "origin", PUBLIC_BRANCH, SNAPSHOT_BRANCH, tag]
    if not args.push:
        print(f"publish: {tag} staged in {public}; review it, then: git -C {public} {' '.join(push)}")
        print(f"publish: then finish the private side: publish.py finalize --public {public} --version {version}"
              + ("" if args.bump == "patch" else f" --bump {args.bump}"))
        return 0
    pushed = subprocess.run(["git", "-C", str(public), *push], capture_output=True, text=True)
    if pushed.returncode:
        print(f"publish: the push was refused: {pushed.stderr.strip()}", file=sys.stderr)
        try:
            discard_release(public, version)
        except PublishError as error:
            print(f"publish: the staged release was kept: {error}", file=sys.stderr)
            return 1
        print("publish: nothing was published and the staged release was discarded; fetch, import what "
              "changed, and release again", file=sys.stderr)
        return 1
    print(f"publish: pushed {PUBLIC_BRANCH}, {SNAPSHOT_BRANCH}, and {tag}")
    return finalize_release(source, public, version, args.bump)


def bump(args):
    """Roll the version forward on its own, from the release branch.

    Args:
        args: Parsed command-line arguments.

    Returns:
        int: The exit status.
    """
    source = Path(args.source)
    ref = args.branch
    if args.remote:
        git(source, "fetch", "--quiet", args.remote, args.branch)
        ref = f"{args.remote}/{args.branch}"
    with tempfile.TemporaryDirectory(prefix="labrat-version-") as temp:
        export_tree(source, ref, temp)
        released = tree_version(temp)
    branch = roll_forward(source, ref, released, args.part)
    print(f"publish: {branch} in {source} starts the next version; push it and merge it into main")
    return 0


def finalize(args):
    """Finish the private side after a release's public push.

    Args:
        args: Parsed command-line arguments.

    Returns:
        int: The exit status.
    """
    return finalize_release(Path(args.source), Path(args.public), args.version, args.bump)


def discard(args):
    """Undo a staged release whose push was refused or abandoned.

    Args:
        args: Parsed command-line arguments.

    Returns:
        int: The exit status.
    """
    discard_release(Path(args.public), args.version)
    print(f"publish: discarded the staged release {args.version}; the public clone is back where it was")
    return 0


def github_repository(public):
    """Name the GitHub repository the public clone's ``origin`` points at.

    Args:
        public: The public repository.

    Returns:
        str: ``owner/name``.

    Raises:
        PublishError: When ``origin`` isn't a GitHub URL.
    """
    url = git_text(public, "remote", "get-url", "origin")
    match = re.search(r"github\.com[:/]([^/]+)/([^/]+?)(?:\.git)?/?$", url)
    if not match:
        raise PublishError("origin isn't a GitHub repository; pass --repository owner/name")
    return f"{match.group(1)}/{match.group(2)}"


def fetch_pull(repository, number):
    """Read a pull request from GitHub's public API (no token needed).

    Args:
        repository: ``owner/name``.
        number: The pull request number.

    Returns:
        dict: The API's answer.

    Raises:
        PublishError: When GitHub can't be reached or doesn't know it.
    """
    request = urllib.request.Request(f"{GITHUB_API}/repos/{repository}/pulls/{number}",
                                     headers={"Accept": "application/vnd.github+json", "User-Agent": "labrat-publish"})
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            return json.load(response)
    except (urllib.error.URLError, ValueError) as error:
        raise PublishError(f"could not read pull request {number} from GitHub: {error}") from error


def tree_files(root):
    """Describe every file of an exported tree for an exact comparison.

    Args:
        root: The tree's folder.

    Returns:
        dict[str, tuple]: Relative path to (kind, executable, content).
    """
    found = {}
    for relative in snapshot_files(root):
        path = Path(root) / relative
        if path.is_symlink():
            found[relative] = ("link", False, os.readlink(path).encode())
        else:
            found[relative] = ("file", bool(path.stat().st_mode & 0o111), path.read_bytes())
    return found


def differing_paths(public, merge, source, branch):
    """Compare a private branch's export with a public commit's tree.

    Args:
        public: The public repository.
        merge: The public commit.
        source: The private repository.
        branch: The private branch.

    Returns:
        list[str]: Paths that differ, sorted; empty when identical.
    """
    with tempfile.TemporaryDirectory(prefix="labrat-compare-") as temp:
        ours, theirs = Path(temp) / "private", Path(temp) / "public"
        ours.mkdir()
        theirs.mkdir()
        export_tree(source, branch, ours)
        export_tree(public, merge, theirs)
        mine, upstream = tree_files(ours), tree_files(theirs)
    return sorted(path for path in set(mine) | set(upstream) if mine.get(path) != upstream.get(path))


def import_pull(args):
    """Bring a pull request merged on GitHub back as a private ``contrib/`` branch.

    With ``--check``, rehearse it against GitHub's proposed merge before
    the pull request is merged, and leave nothing behind.

    Args:
        args: Parsed command-line arguments.

    Returns:
        int: The exit status.

    Raises:
        PublishError: When the pull request can't be imported; the message
            says whether that is the contributor's or the maintainer's to fix.
    """
    source, public, number = Path(args.source), Path(args.public), args.pr
    pull = fetch_pull(args.repository or github_repository(public), number)
    head = (pull.get("head") or {}).get("sha")
    if (pull.get("base") or {}).get("ref") != PUBLIC_BRANCH or not head:
        raise PublishError(f"pull request {number} isn't against {PUBLIC_BRANCH}")
    git(public, "fetch", "--quiet", "--tags", "origin", PUBLIC_BRANCH)
    git(public, "fetch", "--quiet", "origin", f"+refs/pull/{number}/head:refs/remotes/origin/pull/{number}/head")
    main_head = git_text(public, "rev-parse", f"origin/{PUBLIC_BRANCH}")
    if args.check:
        if pull.get("merged"):
            raise PublishError(f"pull request {number} is already merged; import it without --check")
        git(public, "fetch", "--quiet", "origin",
            f"+refs/pull/{number}/merge:refs/remotes/origin/pull/{number}/merge")
        merge = git_text(public, "rev-parse", f"origin/pull/{number}/merge")
    else:
        if not pull.get("merged"):
            raise PublishError(f"pull request {number} isn't merged; merge it on GitHub first")
        merge = pull.get("merge_commit_sha") or ""
        if not has_ref(public, merge) or not is_ancestor(public, merge, f"origin/{PUBLIC_BRANCH}"):
            raise PublishError(f"pull request {number}'s merge {merge[:12]} isn't on {PUBLIC_BRANCH}")
    parents = parents_of(public, merge)
    if len(parents) != 2 or parents[1] != head:
        raise PublishError(f"pull request {number} wasn't merged with a merge commit of its head "
                           "(squashed or rebased); this flow can't import it")
    if args.check and parents[0] != main_head:
        raise PublishError(f"GitHub's proposed merge for {number} isn't on {PUBLIC_BRANCH}'s head yet; try again")
    first = parents[0]
    commits = git_text(public, "rev-list", "--reverse", f"{first}..{head}").split()
    if not commits:
        raise PublishError(f"pull request {number} brings in no commits")
    if any(len(parents_of(public, commit)) > 1 for commit in commits):
        raise PublishError(f"pull request {number} contains a merge commit; ask the contributor to rebase "
                           "their branch onto the latest release (theirs to fix)")
    fork = git_text(public, "merge-base", first, head)
    notes = public_notes(source)
    ends = {"fork point": counterpart(public, source, fork, notes),
            f"{PUBLIC_BRANCH} at the merge": counterpart(public, source, first, notes)}
    for label, private in ends.items():
        if private is None:
            missing = fork if label == "fork point" else first
            raise PublishError(f"the {label} {missing[:12]} has no private counterpart; import "
                               f"{git_text(public, 'log', '-1', '--format=%s', missing)!r} first (the maintainer's to fix)")
    suffix = f"-{args.name}" if args.name else ""
    branch = f"contrib/gh-{number}{suffix}" if not args.check else f"contrib/check-gh-{number}-{os.getpid()}"
    if has_ref(source, f"refs/heads/{branch}"):
        raise PublishError(f"{branch} already exists in {source}")
    message = git(public, "log", "-1", "--format=%B", merge).decode()
    author = git_text(public, "log", "-1", "--format=%an%x00%ae%x00%aI", merge).split("\0")
    env = dict(os.environ, GIT_AUTHOR_NAME=author[0], GIT_AUTHOR_EMAIL=author[1], GIT_AUTHOR_DATE=author[2])
    made = kept = False
    with tempfile.TemporaryDirectory(prefix="labrat-import-") as temp:
        patches, work = Path(temp) / "patches", Path(temp) / "work"
        git(public, "format-patch", "--quiet", "--binary", "-o", str(patches), f"{first}..{head}")
        git(source, "worktree", "add", "--quiet", "--detach", str(work), ends["fork point"])
        try:
            applied = subprocess.run(["git", "-C", str(work), "am", "--quiet", *sorted(map(str, patches.iterdir()))],
                                     capture_output=True, text=True)
            if applied.returncode:
                raise PublishError(f"the contributor's commits don't apply onto the private fork point: "
                                   f"{applied.stderr.strip()[:300]}")
            tip = git_text(work, "rev-parse", "HEAD")
            mine = git_text(work, "rev-list", "--reverse", f"{ends['fork point']}..{tip}").split()
            git(work, "checkout", "--quiet", "-b", branch, ends[f"{PUBLIC_BRANCH} at the merge"])
            made = True
            (Path(temp) / "message").write_text(message)
            merged = subprocess.run(["git", "-C", str(work), "merge", "--quiet", "--no-ff", "-F",
                                     str(Path(temp) / "message"), tip], capture_output=True, text=True, env=env)
            if merged.returncode:
                raise PublishError(f"the private merge doesn't reproduce GitHub's: {merged.stdout.strip()[:300]}")
            differ = differing_paths(public, merge, source, branch)
            if differ:
                raise PublishError("the private import doesn't match GitHub's merge: " + ", ".join(differ[:20]))
            kept = not args.check
        except PublishError:
            subprocess.run(["git", "-C", str(work), "merge", "--abort"], capture_output=True)
            subprocess.run(["git", "-C", str(work), "am", "--abort"], capture_output=True)
            raise
        finally:
            git(source, "worktree", "remove", "--force", str(work))
            if made and not kept:
                git(source, "branch", "--quiet", "-D", branch)
    if args.check:
        print(f"publish: pull request {number} imports cleanly (head {head[:12]}, proposed merge {merge[:12]}); "
              "merge it on GitHub while main is still there, or check again")
        return 0
    merge_private = git_text(source, "rev-parse", branch)
    for private, public_commit in [*zip(mine, commits), (merge_private, merge)]:
        git(source, "notes", f"--ref={NOTES_REF}", "add", "-m", f"public: {public_commit}", private)
    print(f"publish: {branch} holds pull request {number} ({len(commits)} commit(s)):")
    target = ends[f"{PUBLIC_BRANCH} at the merge"]
    for line in git(source, "log", "--reverse", "--format=  %h %an: %s", f"{target}..{branch}").decode().splitlines():
        print(line)
    print(f"publish: push it with: git -C {source} push origin {branch} {NOTES_REF}")
    print("publish: then merge it into the private main with a merge commit")
    return 0


def parse_args(argv):
    """Parse the command line.

    Args:
        argv: Arguments without the program name.

    Returns:
        argparse.Namespace: The parsed arguments.
    """
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    commands = parser.add_subparsers(dest="command", required=True)
    out = commands.add_parser("export", help="stage the release branch as a public release")
    out.add_argument("--public", required=True, help="the public repository's local clone")
    out.add_argument("--version", help="release version (default: pyproject.toml's)")
    out.add_argument("--denylist", default=str(DEFAULT_DENYLIST), help="regular expressions never to publish")
    out.add_argument("--skip-gate", action="store_true", help="do not run the gate on the snapshot")
    out.add_argument("--dry-run", action="store_true", help="build and check only; leave the public repo alone")
    out.add_argument("--push", action="store_true", help="push the release, then finalize it")
    out.add_argument("--bump", choices=(*BUMP_PARTS, "none"), default="patch",
                     help="which part version/<next> bumps when finalizing (default: patch)")
    roll = commands.add_parser("bump", help="only roll the private version forward")
    roll.add_argument("--part", choices=BUMP_PARTS, default="patch", help="which part (default: patch)")
    for sub in (out, roll):
        sub.add_argument("--branch", default="release", help="the private release branch (default: release)")
        sub.add_argument("--remote", default="origin",
                         help="fetch the release branch from this remote first; '' uses the local branch")
    done = commands.add_parser("finalize", help="tag the private release and start the next version after the push")
    done.add_argument("--public", required=True, help="the public repository's local clone")
    done.add_argument("--version", required=True, help="the released version")
    done.add_argument("--bump", choices=(*BUMP_PARTS, "none"), default="patch",
                      help="which part version/<next> bumps (default: patch)")
    drop = commands.add_parser("discard", help="undo a staged release that was not published")
    drop.add_argument("--public", required=True, help="the public repository's local clone")
    drop.add_argument("--version", required=True, help="the staged version")
    back = commands.add_parser("import", help="bring a pull request merged on GitHub back as a contrib/ branch")
    back.add_argument("--public", required=True, help="the public repository's local clone")
    back.add_argument("--pr", required=True, type=int, help="the pull request number")
    back.add_argument("--name", help="a short slug for the branch name")
    back.add_argument("--check", action="store_true", help="rehearse the import before the GitHub merge")
    back.add_argument("--repository", help="owner/name on GitHub (default: from the clone's origin)")
    for sub in (out, roll, done, back):
        sub.add_argument("--source", default=str(ROOT), help="the private repository (default: this checkout)")
    return parser.parse_args(argv)


def main(argv=None):
    """Run a subcommand and report failures in one line.

    Args:
        argv: Arguments without the program name; ``sys.argv`` by default.

    Returns:
        int: The exit status.
    """
    args = parse_args(sys.argv[1:] if argv is None else argv)
    commands = {"export": export, "import": import_pull, "bump": bump, "finalize": finalize, "discard": discard}
    try:
        return commands[args.command](args)
    except PublishError as error:
        print(f"publish: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
