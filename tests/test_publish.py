# Copyright 2026 LabRat contributors
# SPDX-License-Identifier: Apache-2.0

"""The release script: snapshots without history, release commits, checks, imports, and version bumps."""

import contextlib
import copy
import importlib.util
import io
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location("publish", ROOT / "scripts" / "publish.py")
publish = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(publish)

GIT_ENV = {
    "GIT_AUTHOR_NAME": "Tester", "GIT_AUTHOR_EMAIL": "tester@example.invalid",
    "GIT_COMMITTER_NAME": "Tester", "GIT_COMMITTER_EMAIL": "tester@example.invalid",
    "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1",
}
CONTRIBUTOR = {"GIT_AUTHOR_NAME": "Contributor", "GIT_AUTHOR_EMAIL": "contributor@example.invalid",
               "GIT_AUTHOR_DATE": "2026-01-02T03:04:05+00:00"}
MAINTAINER = {"GIT_AUTHOR_NAME": "Maintainer", "GIT_AUTHOR_EMAIL": "maintainer@example.invalid",
              "GIT_AUTHOR_DATE": "2026-01-03T04:05:06+00:00"}


def sh(repo, *args, env=None):
    """Run Git in a test repository and return its output.

    Args:
        repo: The repository folder.
        *args: Git's arguments.
        env: Extra environment variables, such as an author.

    Returns:
        str: Standard output, stripped.
    """
    return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True,
                          env={**os.environ, **(env or {})}).stdout.strip()


def write(root, relative, text):
    """Write a file inside a test tree, creating its folders.

    Args:
        root: The tree's folder.
        relative: The file's relative path.
        text: Its contents.

    Returns:
        None
    """
    path = Path(root) / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)


class PublishTestCase(unittest.TestCase):
    """Throwaway private and public repositories, with helpers to run the script."""

    def setUp(self):
        """Create a private repository with a release branch and an empty public clone."""
        self.saved_env = {key: os.environ.get(key) for key in GIT_ENV}
        os.environ.update(GIT_ENV)
        self.temp = tempfile.TemporaryDirectory()
        self.base = Path(self.temp.name)
        self.private, self.public = self.base / "private", self.base / "public"
        self.denylist = self.base / "denylist.txt"
        self.denylist.write_text("# private names\nsecret-lab\\.example\n")
        sh(self.base, "init", "--quiet", "-b", "main", str(self.private))
        self.make_public()
        write(self.private, "pyproject.toml", '[project]\nname = "labrat"\nversion = "0.5.0"\n')
        write(self.private, "src/labrat/__init__.py", '"""Package."""\n\n__version__ = "0.5.0"\n')
        write(self.private, "README.md", "LabRat\n")
        write(self.private, "AGENTS.md", "private workflow\n")
        write(self.private, ".gitattributes", "AGENTS.md export-ignore\n/planning export-ignore\n/.gitattributes export-ignore\n")
        sh(self.private, "add", "-A")
        sh(self.private, "commit", "--quiet", "-m", "Private commit message")
        sh(self.private, "branch", "release")

    def make_public(self):
        """Create the public repository: a plain one with no remote.

        Returns:
            None
        """
        sh(self.base, "init", "--quiet", "-b", "main", str(self.public))

    def tearDown(self):
        """Remove the repositories and restore the environment."""
        self.temp.cleanup()
        for key, value in self.saved_env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value

    def run_script(self, *args):
        """Run the script quietly.

        Args:
            *args: Its command line.

        Returns:
            tuple[int, str]: Exit status and combined output.
        """
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            status = publish.main(list(args))
        return status, out.getvalue()

    def export(self, *extra):
        """Export the release branch into the public repository.

        Args:
            *extra: Additional options.

        Returns:
            tuple[int, str]: Exit status and output.
        """
        return self.run_script(
            "export", "--source", str(self.private), "--public", str(self.public), "--remote", "",
            "--denylist", str(self.denylist), "--skip-gate", *extra,
        )

    def private_release(self, relative, text, message):
        """Commit a private change on main and point the release branch at it.

        Args:
            relative: The file to write.
            text: Its contents.
            message: The commit message.

        Returns:
            None
        """
        write(self.private, relative, text)
        sh(self.private, "add", "-A")
        sh(self.private, "commit", "--quiet", "-m", message)
        sh(self.private, "branch", "-f", "release", "main")


class PublishTests(PublishTestCase):
    """Staging releases in a public repository with no remote."""

    def test_first_release_has_no_private_history(self):
        status, output = self.export()
        self.assertEqual(status, 0, output)
        log = sh(self.public, "log", "--format=%s", "--all")
        self.assertNotIn("Private commit message", log)
        self.assertEqual(sh(self.public, "tag"), "v0.5.0")
        self.assertTrue((self.public / "README.md").is_file())
        self.assertFalse((self.public / "AGENTS.md").exists())
        self.assertIn("publish.py finalize", output)
        self.assertNotIn("v0.5.0", sh(self.private, "tag"))

    def test_first_release_overwrites_a_starter_commit(self):
        write(self.public, "README.md", "# labrat\n")
        write(self.public, "LICENSE", "starter license\n")
        sh(self.public, "add", "-A")
        sh(self.public, "commit", "--quiet", "-m", "first commit")
        status, output = self.export()
        self.assertEqual(status, 0, output)
        self.assertEqual((self.public / "README.md").read_text(), "LabRat\n")
        self.assertIn("kept from the repository's starter commit: LICENSE", output)
        self.assertEqual(sh(self.public, "status", "--porcelain"), "")

    def test_denylisted_text_stops_the_release(self):
        self.private_release("docs/notes.md", "see secret-lab.example\n", "Leak")
        status, output = self.export()
        self.assertEqual(status, 1)
        self.assertIn("docs/notes.md:1: denylist pattern 1", output)
        self.assertNotIn("secret-lab", output)
        self.assertEqual(sh(self.public, "branch"), "")

    def test_literal_hints_skip_files_fast_without_missing_matches(self):
        bounded = publish.re.compile(r"(?i)(?<![\w.-])Rack\-A(?![\w-])")
        self.assertEqual(publish.literal_hint(bounded), "rack-a")
        self.assertIsNone(publish.literal_hint(publish.re.compile(r"10\.0\.\d+\.\d+")))
        tree = self.base / "tree"
        write(tree, "notes.md", "first\nsee RACK-A and 10.0.4.2\n")
        write(tree, "clean.md", "nothing here, not even rack-ab\n")
        problems = publish.check_snapshot(tree, [bounded, publish.re.compile(r"10\.0\.\d+\.\d+")])
        self.assertEqual(problems, ["notes.md:2: denylist pattern 1", "notes.md:2: denylist pattern 2"])

    def test_private_files_stop_the_release(self):
        write(self.private, "local_config.toml", "[auth]\n")
        sh(self.private, "add", "-f", "-A")
        sh(self.private, "commit", "--quiet", "-m", "Oops")
        sh(self.private, "branch", "-f", "release", "main")
        status, output = self.export()
        self.assertEqual(status, 1)
        self.assertIn("local_config.toml: private file", output)

    def test_missing_denylist_refuses(self):
        self.denylist.unlink()
        status, output = self.export()
        self.assertEqual(status, 1)
        self.assertIn("no denylist", output)

    def test_bump_alone_and_its_parts(self):
        status, output = self.run_script("bump", "--source", str(self.private), "--remote", "", "--part", "patch")
        self.assertEqual(status, 0, output)
        self.assertIn("version/0.5.1", sh(self.private, "branch"))
        self.assertEqual(publish.next_version("1.4.2", "major"), "2.0.0")
        self.assertEqual(publish.next_version("1.4.2", "minor"), "1.5.0")
        with self.assertRaises(publish.PublishError):
            publish.next_version("1.4", "minor")

    def test_disagreeing_version_files_refuse(self):
        write(self.private, "src/labrat/__init__.py", '__version__ = "0.4.0"\n')
        sh(self.private, "commit", "--quiet", "-am", "Drift")
        sh(self.private, "branch", "-f", "release", "main")
        status, output = self.export()
        self.assertEqual(status, 1)
        self.assertIn("version files disagree", output)

    def test_staged_release_must_be_finished_first(self):
        self.assertEqual(self.export()[0], 0)
        status, output = self.export()
        self.assertEqual(status, 1)
        self.assertIn("already staged", output)

    def test_changelog_needs_an_entry_for_the_version(self):
        self.private_release("CHANGELOG.md", "# Changelog\n\n## 0.4.9\n\n- Older.\n", "Changelog")
        status, output = self.export()
        self.assertEqual(status, 1)
        self.assertIn("no '## 0.5.0' entry", output)
        self.private_release("CHANGELOG.md", "# Changelog\n\n## 0.5.0\n\n- New.\n", "Entry")
        self.assertEqual(self.export()[0], 0)

    def test_dry_run_leaves_public_alone(self):
        status, output = self.export("--dry-run")
        self.assertEqual(status, 0, output)
        self.assertEqual(sh(self.public, "branch"), "")
        self.assertNotIn("version/", sh(self.private, "branch"))


class RemoteTestCase(PublishTestCase):
    """A public clone of a bare repository standing in for GitHub, with pull requests."""

    def make_public(self):
        """Create a bare ``origin``, the public clone, and a second clone for GitHub's side.

        Returns:
            None
        """
        self.origin, self.hub = self.base / "origin.git", self.base / "github"
        sh(self.base, "init", "--quiet", "--bare", "-b", "main", str(self.origin))
        sh(self.base, "clone", "--quiet", str(self.origin), str(self.public))
        self.pulls = {}
        self.saved_fetch = publish.fetch_pull
        publish.fetch_pull = lambda repository, number: copy.deepcopy(self.pulls[number])
        self.addCleanup(setattr, publish, "fetch_pull", self.saved_fetch)

    def release(self, version, *extra):
        """Export, push, and finalize a release, syncing the public clone first.

        Args:
            version: The version to release.
            *extra: Additional options.

        Returns:
            tuple[int, str]: Exit status and output.
        """
        self.sync_public()
        return self.export("--version", version, "--push", "--bump", "none", *extra)

    def sync_public(self):
        """Bring the public clone's main up to the remote's, as a maintainer would.

        Returns:
            None
        """
        sh(self.public, "fetch", "--quiet", "origin")
        if subprocess.run(["git", "-C", str(self.public), "rev-parse", "--verify", "--quiet", "origin/main"],
                          capture_output=True).returncode == 0:
            sh(self.public, "merge", "--quiet", "--ff-only", "origin/main")

    def hub_sync(self):
        """Clone or refresh GitHub's side of the remote.

        Returns:
            None
        """
        if not self.hub.exists():
            sh(self.base, "clone", "--quiet", str(self.origin), str(self.hub))
        sh(self.hub, "fetch", "--quiet", "origin")

    def open_pull(self, number, start, files, message="Add a feature"):
        """Push a contributor's branch as pull request ``number``.

        Args:
            number: The pull request number.
            start: Where the branch starts, in GitHub's clone.
            files: Files to write, by relative path.
            message: The commit message.

        Returns:
            str: The head commit.
        """
        self.hub_sync()
        sh(self.hub, "checkout", "--quiet", "-B", f"topic-{number}", start)
        for relative, text in files.items():
            write(self.hub, relative, text)
        sh(self.hub, "add", "-A")
        sh(self.hub, "commit", "--quiet", "-m", message, env=CONTRIBUTOR)
        head = sh(self.hub, "rev-parse", "HEAD")
        sh(self.hub, "push", "--quiet", "--force", "origin", f"HEAD:refs/pull/{number}/head")
        self.pulls[number] = {"number": number, "merged": False, "base": {"ref": "main"}, "head": {"sha": head},
                              "merge_commit_sha": None}
        return head

    def propose(self, number):
        """Make GitHub's test merge of an open pull request into main.

        Args:
            number: The pull request number.

        Returns:
            str: The proposed merge commit.
        """
        self.hub_sync()
        sh(self.hub, "checkout", "--quiet", "--detach", "origin/main")
        sh(self.hub, "merge", "--quiet", "--no-ff", "-m", f"Merge into main for {number}",
           self.pulls[number]["head"]["sha"], env=MAINTAINER)
        sh(self.hub, "push", "--quiet", "--force", "origin", f"HEAD:refs/pull/{number}/merge")
        return sh(self.hub, "rev-parse", "HEAD")

    def merge_pull(self, number):
        """Merge a pull request on GitHub with a merge commit.

        Args:
            number: The pull request number.

        Returns:
            str: The merge commit.
        """
        self.hub_sync()
        sh(self.hub, "checkout", "--quiet", "-B", "main", "origin/main")
        sh(self.hub, "merge", "--quiet", "--no-ff", "-m",
           f"Merge pull request #{number} from contributor/topic-{number}\n\nA contribution",
           self.pulls[number]["head"]["sha"], env=MAINTAINER)
        merge = sh(self.hub, "rev-parse", "HEAD")
        sh(self.hub, "push", "--quiet", "origin", "main")
        self.pulls[number].update(merged=True, merge_commit_sha=merge)
        return merge

    def import_pull(self, number, *extra):
        """Run ``import --pr`` against the simulated GitHub.

        Args:
            number: The pull request number.
            *extra: Additional options.

        Returns:
            tuple[int, str]: Exit status and output.
        """
        return self.run_script("import", "--source", str(self.private), "--public", str(self.public),
                               "--pr", str(number), "--repository", "example/labrat", *extra)

    def merge_private(self, branch, resolve=None):
        """Merge an imported branch into private main, resolving a conflict if given.

        Args:
            branch: The ``contrib/`` branch.
            resolve: Files to write when the merge conflicts.

        Returns:
            None
        """
        merged = subprocess.run(["git", "-C", str(self.private), "merge", "--quiet", "--no-ff", "--no-edit", branch],
                                capture_output=True, text=True)
        if merged.returncode:
            self.assertIsNotNone(resolve, merged.stdout)
            for relative, text in resolve.items():
                write(self.private, relative, text)
            sh(self.private, "add", "-A")
            sh(self.private, "commit", "--quiet", "--no-edit")
        sh(self.private, "branch", "-f", "release", "main")


class ReleaseTests(RemoteTestCase):
    """Pushing, finalizing, and discarding releases."""

    def test_push_finalizes_the_private_side(self):
        status, output = self.export("--push")
        self.assertEqual(status, 0, output)
        self.assertEqual(sh(self.private, "rev-parse", "v0.5.0^{commit}"), sh(self.private, "rev-parse", "release"))
        self.assertIn('version = "0.5.1"', sh(self.private, "show", "version/0.5.1:pyproject.toml"))
        self.assertEqual(sh(self.private, "rev-parse", "version/0.5.1^"), sh(self.private, "rev-parse", "release"))
        self.assertEqual(sh(self.private, "branch", "--show-current"), "main")
        self.assertEqual(sh(self.private, "status", "--porcelain"), "")
        self.assertEqual(sh(self.origin, "rev-parse", "v0.5.0^{tree}"), sh(self.origin, "rev-parse", "release-snapshots^{tree}"))
        self.assertFalse(list((self.public / ".git").glob("labrat-release-*.json")))
        status, output = self.release("0.5.0")
        self.assertIn("already has tag v0.5.0", output)
        status, output = self.release("0.5.9")
        self.assertEqual(status, 1)
        self.assertIn("nothing to publish", output)

    def test_second_release_is_a_release_commit_on_main(self):
        self.assertEqual(self.release("0.5.0")[0], 0)
        first = sh(self.origin, "rev-parse", "main")
        self.private_release("README.md", "LabRat, now better\n", "Another private message")
        status, output = self.release("0.5.1")
        self.assertEqual(status, 0, output)
        self.assertEqual(sh(self.origin, "rev-parse", "main^1"), first)
        self.assertEqual(sh(self.origin, "rev-parse", "main^{tree}"), sh(self.origin, "rev-parse", "release-snapshots^{tree}"))
        self.assertNotIn("Another private message", sh(self.origin, "log", "--format=%s", "--all"))

    def test_manual_push_then_finalize_tags_the_pinned_commit(self):
        self.assertEqual(self.release("0.5.0")[0], 0)
        self.private_release("README.md", "LabRat 2\n", "Second")
        pinned = sh(self.private, "rev-parse", "release")
        self.sync_public()
        status, output = self.export("--version", "0.5.1")
        self.assertEqual(status, 0, output)
        self.private_release("README.md", "LabRat 3\n", "Moved on")
        finalize = ("finalize", "--source", str(self.private), "--public", str(self.public), "--version", "0.5.1")
        status, output = self.run_script(*finalize)
        self.assertEqual(status, 1)
        self.assertIn("not the staged release", output)
        sh(self.public, "push", "--quiet", "--atomic", "origin", "main", "release-snapshots", "v0.5.1")
        sh(self.private, "tag", "-a", "v0.5.1", pinned, "-m", "made by an interrupted finalize")
        status, output = self.run_script(*finalize)
        self.assertEqual(status, 0, output)
        self.assertIn("already on the released private commit", output)
        self.assertEqual(sh(self.private, "rev-parse", "v0.5.1^{commit}"), pinned)
        self.assertEqual(sh(self.private, "rev-parse", "version/0.5.2^"), pinned)

    def test_finalize_refuses_a_moved_tag_and_an_unreadable_remote(self):
        self.assertEqual(self.release("0.5.0")[0], 0)
        self.private_release("README.md", "LabRat 2\n", "Second")
        self.sync_public()
        self.assertEqual(self.export("--version", "0.5.1")[0], 0)
        sh(self.public, "push", "--quiet", "--atomic", "origin", "main", "release-snapshots", "v0.5.1")
        finalize = ("finalize", "--source", str(self.private), "--public", str(self.public), "--version", "0.5.1")
        sh(self.public, "remote", "set-url", "origin", str(self.base / "missing.git"))
        status, output = self.run_script(*finalize)
        self.assertEqual(status, 1)
        sh(self.public, "remote", "set-url", "origin", str(self.origin))
        sh(self.private, "tag", "-a", "v0.5.1", "main~1", "-m", "elsewhere")
        status, output = self.run_script(*finalize)
        self.assertEqual(status, 1)
        self.assertIn("never moved", output)

    def test_a_merge_during_the_release_refuses_the_push_and_is_discarded(self):
        self.assertEqual(self.release("0.5.0")[0], 0)
        before = {ref: sh(self.public, "rev-parse", ref) for ref in ("main", "release-snapshots")}
        self.open_pull(1, "origin/main", {"a.txt": "A\n"})
        staged = publish.commit_snapshot

        def merge_while_staging(*args):
            """Stage the release, then merge a pull request on GitHub before the push.

            Args:
                *args: ``commit_snapshot``'s arguments.

            Returns:
                str | None: What ``commit_snapshot`` returned.
            """
            made = staged(*args)
            if not self.pulls[1]["merged"]:
                self.merge_pull(1)
            return made

        publish.commit_snapshot = merge_while_staging
        self.addCleanup(setattr, publish, "commit_snapshot", staged)
        self.private_release("README.md", "LabRat 2\n", "Second")
        status, output = self.release("0.5.1")
        self.assertEqual(status, 1)
        self.assertIn("nothing was published", output)
        self.assertEqual({ref: sh(self.public, "rev-parse", ref) for ref in before}, before)
        self.assertNotIn("v0.5.1", sh(self.public, "tag") + sh(self.private, "tag"))
        self.assertNotIn("version/", sh(self.private, "branch"))
        self.assertFalse(list((self.public / ".git").glob("labrat-release-*.json")))
        status, output = self.release("0.5.1")
        self.assertEqual(status, 1)
        self.assertIn("Merge pull request #1", output)
        self.assertEqual(self.import_pull(1)[0], 0)
        self.merge_private("contrib/gh-1")
        status, output = self.release("0.5.1")
        self.assertEqual(status, 0, output)
        self.assertEqual(sh(self.origin, "show", "v0.5.1:a.txt"), "A")

    def test_discard_only_touches_an_unchanged_unpublished_attempt(self):
        self.assertEqual(self.release("0.5.0")[0], 0)
        self.private_release("README.md", "LabRat 2\n", "Second")
        self.sync_public()
        self.assertEqual(self.export("--version", "0.5.1")[0], 0)
        discard = ("discard", "--public", str(self.public), "--version", "0.5.1")
        write(self.public, "README.md", "an edit in progress\n")
        status, output = self.run_script(*discard)
        self.assertIn("uncommitted changes", output)
        sh(self.public, "checkout", "--quiet", "--", "README.md")
        sh(self.public, "commit", "--quiet", "--allow-empty", "-m", "Local work")
        status, output = self.run_script(*discard)
        self.assertIn("moved since", output)
        sh(self.public, "reset", "--quiet", "--hard", "main~1")
        sh(self.public, "remote", "set-url", "origin", str(self.base / "missing.git"))
        status, output = self.run_script(*discard)
        self.assertEqual(status, 1)
        sh(self.public, "remote", "set-url", "origin", str(self.origin))
        sh(self.public, "push", "--quiet", "origin", "release-snapshots")
        status, output = self.run_script(*discard)
        self.assertIn("already has part of this release", output)
        self.assertIn("v0.5.1", sh(self.public, "tag"))

    def test_discard_restores_the_clone(self):
        self.assertEqual(self.release("0.5.0")[0], 0)
        before = {ref: sh(self.public, "rev-parse", ref) for ref in ("main", "release-snapshots")}
        self.private_release("README.md", "LabRat 2\n", "Second")
        self.sync_public()
        self.assertEqual(self.export("--version", "0.5.1")[0], 0)
        status, output = self.run_script("discard", "--public", str(self.public), "--version", "0.5.1")
        self.assertEqual(status, 0, output)
        self.assertEqual({ref: sh(self.public, "rev-parse", ref) for ref in before}, before)
        self.assertEqual(sh(self.public, "branch", "--show-current"), "main")
        self.assertEqual(sh(self.public, "status", "--porcelain"), "")


class ContributionTests(RemoteTestCase):
    """Importing pull requests merged on GitHub and releasing them."""

    def setUp(self):
        """Publish a first release to build contributions on."""
        super().setUp()
        status, output = self.release("0.5.0")
        self.assertEqual(status, 0, output)

    def test_two_merged_contributions_ship_in_the_next_release(self):
        self.open_pull(1, "origin/main", {"README.md": "LabRat A\n"}, "Change the readme")
        merge_a = self.merge_pull(1)
        self.open_pull(2, "origin/main", {"b.txt": "from B\n"}, "Add B")
        merge_b = self.merge_pull(2)
        self.private_release("README.md", "LabRat private\n", "Private readme")
        status, output = self.import_pull(1, "--name", "readme")
        self.assertEqual(status, 0, output)
        self.merge_private("contrib/gh-1-readme", resolve={"README.md": "LabRat A private\n"})
        status, output = self.release("0.5.1")
        self.assertEqual(status, 1)
        self.assertIn("Merge pull request #2", output)
        status, output = self.import_pull(2)
        self.assertEqual(status, 0, output)
        self.merge_private("contrib/gh-2")
        status, output = self.release("0.5.1")
        self.assertEqual(status, 0, output)
        self.assertEqual(sh(self.origin, "rev-parse", "main^1"), merge_b)
        self.assertEqual(sh(self.origin, "rev-parse", "v0.5.1^{tree}"), sh(self.origin, "rev-parse", "release-snapshots^{tree}"))
        self.assertEqual(sh(self.origin, "show", "v0.5.1:README.md"), "LabRat A private")
        self.assertEqual(sh(self.origin, "show", "v0.5.1:b.txt"), "from B")
        self.assertTrue(publish.is_ancestor(self.origin, merge_a, "main"))
        self.private_release("README.md", "LabRat later\n", "Later")
        status, output = self.release("0.5.2")
        self.assertEqual(status, 0, output)
        self.assertEqual(sh(self.origin, "rev-parse", "v0.5.2^{tree}"), sh(self.origin, "rev-parse", "release-snapshots^{tree}"))

    def test_import_keeps_authorship_and_the_merge_message(self):
        self.open_pull(1, "origin/main", {"feature.txt": "new\n"}, "Add a feature\n\nWith a body")
        merge = self.merge_pull(1)
        branch_before = sh(self.private, "branch", "--show-current")
        status, output = self.import_pull(1)
        self.assertEqual(status, 0, output)
        self.assertEqual(sh(self.private, "log", "-1", "--format=%an <%ae> %at%n%B", "contrib/gh-1^2"),
                         sh(self.hub, "log", "-1", "--format=%an <%ae> %at%n%B", self.pulls[1]["head"]["sha"]))
        self.assertTrue(sh(self.private, "log", "-1", "--format=%an <%ae>%n%B", "contrib/gh-1^2").startswith(
            "Contributor <contributor@example.invalid>\nAdd a feature\n\nWith a body"))
        self.assertEqual(sh(self.private, "log", "-1", "--format=%an%n%B", "contrib/gh-1"),
                         "Maintainer\nMerge pull request #1 from contributor/topic-1\n\nA contribution")
        self.assertEqual(sh(self.private, "notes", "--ref=refs/notes/public", "show", "contrib/gh-1"), f"public: {merge}")
        self.assertEqual(sh(self.private, "branch", "--show-current"), branch_before)
        self.assertEqual(sh(self.private, "status", "--porcelain"), "")
        self.assertIn("  " + sh(self.private, "log", "-1", "--format=%h Contributor: Add a feature", "contrib/gh-1^2"), output)
        self.assertNotIn("Private commit message", output)
        status, output = self.import_pull(1)
        self.assertIn("already exists", output)

    def test_branch_from_main_after_another_merge_needs_no_rebase(self):
        self.open_pull(1, "origin/main", {"a.txt": "A\n"}, "Add A")
        self.merge_pull(1)
        self.open_pull(2, "origin/main", {"b.txt": "B\n"}, "Add B")
        self.merge_pull(2)
        status, output = self.import_pull(2)
        self.assertEqual(status, 1)
        self.assertIn("maintainer's to fix", output)
        self.assertIn("Merge pull request #1", output)
        self.assertEqual(self.import_pull(1)[0], 0)
        status, output = self.import_pull(2)
        self.assertEqual(status, 0, output)
        self.assertIn("(1 commit(s))", output)

    def test_both_branched_from_the_release(self):
        self.open_pull(1, "origin/main", {"a.txt": "A\n"}, "Add A")
        self.open_pull(2, "origin/main", {"b.txt": "B\n"}, "Add B")
        self.merge_pull(1)
        self.merge_pull(2)
        self.assertEqual(self.import_pull(1)[0], 0)
        status, output = self.import_pull(2)
        self.assertEqual(status, 0, output)
        self.assertEqual(sh(self.private, "show", "contrib/gh-2:a.txt"), "A")

    def test_unimportable_pull_requests_are_refused(self):
        self.open_pull(1, "origin/main", {"a.txt": "A\n"})
        status, output = self.import_pull(1)
        self.assertIn("isn't merged", output)
        self.pulls[1]["base"]["ref"] = "dev"
        status, output = self.import_pull(1)
        self.assertIn("isn't against main", output)
        self.pulls[1]["base"]["ref"] = "main"
        self.hub_sync()
        sh(self.hub, "checkout", "--quiet", "-B", "main", "origin/main")
        sh(self.hub, "merge", "--quiet", "--squash", self.pulls[1]["head"]["sha"])
        sh(self.hub, "commit", "--quiet", "-m", "Squashed")
        sh(self.hub, "push", "--quiet", "origin", "main")
        self.pulls[1].update(merged=True, merge_commit_sha=sh(self.hub, "rev-parse", "HEAD"))
        status, output = self.import_pull(1)
        self.assertIn("squashed or rebased", output)
        self.assertNotIn("contrib/", sh(self.private, "branch"))

    def test_a_shared_head_follows_the_pinned_merge(self):
        head = self.open_pull(1, "origin/main", {"a.txt": "A\n"})
        self.pulls[2] = copy.deepcopy(self.pulls[1])
        sh(self.hub, "push", "--quiet", "origin", f"{head}:refs/pull/2/head")
        self.open_pull(3, "origin/main", {"c.txt": "C\n"})
        self.merge_pull(1)
        other = self.merge_pull(3)
        self.pulls[2].update(merged=True, merge_commit_sha=other)
        self.assertEqual(self.pulls[2]["head"]["sha"], head)
        status, output = self.import_pull(2)
        self.assertIn("squashed or rebased", output)
        self.assertEqual(self.import_pull(1)[0], 0)

    def test_a_contributor_merge_is_theirs_to_rebase(self):
        self.open_pull(1, "origin/main", {"a.txt": "A\n"})
        self.merge_pull(1)
        self.hub_sync()
        sh(self.hub, "checkout", "--quiet", "-B", "topic-2", "origin/main~1")
        write(self.hub, "b.txt", "B\n")
        sh(self.hub, "add", "-A")
        sh(self.hub, "commit", "--quiet", "-m", "Add B", env=CONTRIBUTOR)
        sh(self.hub, "merge", "--quiet", "--no-edit", "origin/main", env=CONTRIBUTOR)
        sh(self.hub, "push", "--quiet", "origin", "HEAD:refs/pull/2/head")
        self.pulls[2] = {"number": 2, "merged": False, "base": {"ref": "main"},
                         "head": {"sha": sh(self.hub, "rev-parse", "HEAD")}, "merge_commit_sha": None}
        self.propose(2)
        status, output = self.import_pull(2, "--check")
        self.assertIn("theirs to fix", output)

    def test_a_tree_that_does_not_match_is_refused(self):
        self.open_pull(1, "origin/main", {"planning/notes.md": "a public file at a private path\n"})
        self.merge_pull(1)
        status, output = self.import_pull(1)
        self.assertEqual(status, 1)
        self.assertIn("doesn't match GitHub's merge: planning/notes.md", output)
        self.assertNotIn("contrib/", sh(self.private, "branch"))

    def test_check_rehearses_and_leaves_nothing(self):
        self.open_pull(1, "origin/main", {"a.txt": "A\n"})
        self.propose(1)
        status, output = self.import_pull(1, "--check")
        self.assertEqual(status, 0, output)
        self.assertIn("imports cleanly", output)
        self.assertNotIn("contrib/", sh(self.private, "branch"))
        self.assertEqual(sh(self.private, "worktree", "list").count("\n"), 0)
        self.assertIsNone(publish.ref_value(self.private, "refs/notes/public"))

    def test_a_direct_commit_on_public_main_refuses_the_release(self):
        self.hub_sync()
        sh(self.hub, "checkout", "--quiet", "-B", "main", "origin/main")
        write(self.hub, "README.md", "fixed in the browser\n")
        sh(self.hub, "commit", "--quiet", "-am", "Fix a typo")
        sh(self.hub, "push", "--quiet", "origin", "main")
        self.private_release("README.md", "LabRat 2\n", "Second")
        status, output = self.release("0.5.1")
        self.assertEqual(status, 1)
        self.assertIn("Fix a typo", output)
        self.assertNotIn("v0.5.1", sh(self.public, "tag"))


if __name__ == "__main__":
    unittest.main()
