"""The database stays out of git: the site publishes it, and the snapshots can rebuild it."""

import itertools
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


def run_steps(workflow: str) -> dict[str, str]:
    """The script of each named step in a workflow that runs one, in order."""
    lines = (ROOT / ".github" / "workflows" / workflow).read_text().splitlines()
    steps, name = {}, ""
    for i, line in enumerate(lines):
        if match := re.fullmatch(r" {6}- name: (.+)", line):
            name = match[1]
        elif match := re.fullmatch(r" {8}run: (.+)", line):
            block = itertools.takewhile(lambda text: not text.strip() or text.startswith(" " * 10), lines[i + 1 :])
            steps[name] = textwrap.dedent("\n".join(block)) if match[1] == "|" else match[1]
    return steps


def fresh_checkout(folder: str) -> list[Path]:
    """Lay out what a checkout holds: the script, the page and a few stored snapshots, but no database."""
    stored = sorted((ROOT / "data" / "snapshots").glob("*.json"))[:5]
    Path(folder, "data", "snapshots").mkdir(parents=True)
    for path in (ROOT / "scripts" / "build_dashboard.py", ROOT / "index.html", *(ROOT / "assets").iterdir(), *stored):
        target = Path(folder, path.relative_to(ROOT))
        target.parent.mkdir(exist_ok=True)
        shutil.copy(path, target)
    return stored


class CommitStepTests(unittest.TestCase):
    """Runs the workflow's own commit and staging scripts against a throwaway repository."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.remote, self.work = Path(tmp.name, "remote.git"), Path(tmp.name, "work")
        self.env = {**os.environ, "HOME": tmp.name, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}
        self.run_in(tmp.name, "git", "init", "--quiet", "--bare", "--initial-branch=main", str(self.remote))
        self.run_in(tmp.name, "git", "init", "--quiet", "--initial-branch=main", str(self.work))
        shutil.copy(ROOT / ".gitignore", self.work)
        (self.work / "assets").mkdir()
        (self.work / "assets" / "theme.css").write_text("")
        # Where main stands when this lands: the database is committed.
        self.collect(1)
        self.run_in(self.work, "git", "add", "--force", ".")
        self.run_in(self.work, "git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-qm", "before")
        self.run_in(self.work, "git", "remote", "add", "origin", str(self.remote))
        self.run_in(self.work, "git", "push", "--quiet", "--set-upstream", "origin", "main")

    def run_in(self, folder, *command) -> str:
        done = subprocess.run(command, cwd=folder, env=self.env, capture_output=True, text=True)
        self.assertEqual(0, done.returncode, f"{command[:3]}: {done.stderr[-500:]}")
        return done.stdout

    def collect(self, day: int) -> None:
        """Write what a collection writes, the database included."""
        (self.work / "data" / "snapshots").mkdir(parents=True, exist_ok=True)
        for name in ("index.html", "data/latest.json", "data/daily.json", f"data/snapshots/{day}.json", "data/metrics.sqlite"):
            (self.work / name).write_text(f"{name} on day {day}")

    def pushed(self) -> set[str]:
        return set(self.run_in(self.remote, "git", "ls-tree", "-r", "--name-only", "main").splitlines())

    def test_runs_push_the_snapshot_and_publish_the_database(self):
        self.assertIn("data/metrics.sqlite", self.pushed())
        for day in (2, 3):  # the run that takes the file out of git, then an ordinary one
            with self.subTest(day=day):
                self.collect(day)
                self.run_in(self.work, "bash", "-c", run_steps("collect.yml")["Commit updated metrics"])
                self.assertNotIn("data/metrics.sqlite", self.pushed())
                self.assertIn(f"data/snapshots/{day}.json", self.pushed())
                self.assertEqual("", self.run_in(self.work, "git", "status", "--porcelain"))
                self.run_in(self.work, "bash", "-c", run_steps("collect.yml")["Stage static dashboard"])
                self.assertEqual(
                    f"data/metrics.sqlite on day {day}", (self.work / "_site/data/metrics.sqlite").read_text()
                )
                shutil.rmtree(self.work / "_site")


class RebuiltDatabaseTests(unittest.TestCase):
    def test_a_site_published_from_a_checkout_has_the_database(self):
        with tempfile.TemporaryDirectory() as tmp:
            stored = fresh_checkout(tmp)
            for name, script in run_steps("pages.yml").items():
                done = subprocess.run(["bash", "-c", script], cwd=tmp, capture_output=True, text=True)
                self.assertEqual(0, done.returncode, f"{name}: {done.stderr[-500:]}")
            published = Path(tmp, "_site", "data", "metrics.sqlite")
            self.assertTrue(published.is_file(), "the published site has no database")
            connection = sqlite3.connect(published)
            try:
                self.assertEqual((len(stored),), connection.execute("select count(*) from snapshots").fetchone())
            finally:
                connection.close()

    def test_database_only_uses_the_stored_snapshots_and_writes_nothing_else(self):
        with tempfile.TemporaryDirectory() as tmp:
            stored = fresh_checkout(tmp)
            files = lambda: {str(p.relative_to(tmp)) for p in Path(tmp).rglob("*") if p.is_file()}
            before = files()
            command = [sys.executable, "-B", str(Path(tmp, "scripts", "build_dashboard.py")), "--database-only"]
            done = subprocess.run(command, capture_output=True, text=True)
            self.assertEqual(0, done.returncode, done.stderr[-500:])
            self.assertEqual({"data/metrics.sqlite"}, files() - before)
            connection = sqlite3.connect(Path(tmp, "data", "metrics.sqlite"))
            try:
                rows = connection.execute("select path, raw_json from snapshots order by path").fetchall()
                generated_at = connection.execute("select value from metadata where key = 'generated_at'").fetchone()[0]
            finally:
                connection.close()
        contents = [json.loads(path.read_text()) for path in stored]
        self.assertEqual([f"data/snapshots/{path.name}" for path in stored], [path for path, _ in rows])
        self.assertEqual(contents, [json.loads(raw) for _, raw in rows])
        self.assertEqual(contents[-1]["generated_at"], generated_at)


if __name__ == "__main__":
    unittest.main()
