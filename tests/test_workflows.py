import datetime as dt
import os
import re
import subprocess
import tempfile
import textwrap
import unittest
from pathlib import Path

COLLECT = Path(__file__).resolve().parents[1] / ".github" / "workflows" / "collect.yml"


def job(text: str, name: str) -> str:
    match = re.search(rf"^  {name}:\n(.*?)(?=^  \S|\Z)", text, re.S | re.M)
    assert match, name
    return match.group(1)


def steps(block: str) -> list[str]:
    return re.split(r"^      - ", block.split("    steps:\n", 1)[1], flags=re.M)[1:]


def snapshot(day: dt.date) -> str:
    return f"{day.isoformat()}T06-20-00-00-00.json"


class CollectWorkflowTests(unittest.TestCase):
    text = COLLECT.read_text()

    def test_two_daily_schedules(self):
        self.assertIn('cron: "17 6 * * *"', self.text)
        self.assertIn('cron: "17 18 * * *"', self.text)

    def test_a_skipped_run_publishes_and_checks_nothing(self):
        collect = job(self.text, "collect")
        self.assertIn("collected: ${{ steps.due.outputs.collect }}", collect)
        collect_steps = steps(collect)
        gate = next(index for index, step in enumerate(collect_steps) if "id: due" in step)
        self.assertGreater(len(collect_steps), gate + 1)
        for step in collect_steps[gate + 1:]:
            self.assertIn("if: steps.due.outputs.collect == 'true'", step, step.splitlines()[0])
        for name in ("health", "deploy"):
            self.assertIn("needs: collect\n", job(self.text, name), name)
            self.assertIn("if: needs.collect.outputs.collected == 'true'", job(self.text, name), name)

    def gate(self, event: str, files: list[str], attempt: str = "1", today: str = "2026-12-11") -> str:
        """Run the skip step's shell with the UTC date fixed at `today`."""
        step = next(step for step in steps(job(self.text, "collect")) if "id: due" in step)
        script = textwrap.dedent(step.split("run: |\n", 1)[1])
        with tempfile.TemporaryDirectory() as tmp:
            snapshots = Path(tmp, "data", "snapshots")
            snapshots.mkdir(parents=True)
            for name in files:
                (snapshots / name).touch()
            fake_bin = Path(tmp, "bin")
            fake_bin.mkdir()
            fake_date = fake_bin / "date"
            fake_date.write_text(f"#!/bin/sh\necho {today}\n")
            fake_date.chmod(0o755)
            output = Path(tmp, "output")
            env = {
                **os.environ,
                "PATH": f"{fake_bin}{os.pathsep}{os.environ['PATH']}",
                "GITHUB_EVENT_NAME": event,
                "GITHUB_RUN_ATTEMPT": attempt,
                "GITHUB_OUTPUT": str(output),
            }
            subprocess.run(["bash", "-c", script], cwd=tmp, env=env, check=True, capture_output=True)
            return output.read_text().strip()

    def test_gate_collects_once_per_utc_day(self):
        today = dt.date(2026, 12, 11)
        yesterday = today - dt.timedelta(days=1)
        self.assertEqual("collect=true", self.gate("schedule", []))
        self.assertEqual("collect=false", self.gate("schedule", [snapshot(yesterday), snapshot(today)]))
        # A run that starts after midnight UTC fills the new day.
        self.assertEqual("collect=true", self.gate("schedule", [snapshot(yesterday)]))
        # A manual run or a re-run always collects.
        self.assertEqual("collect=true", self.gate("workflow_dispatch", [snapshot(today)]))
        self.assertEqual("collect=true", self.gate("schedule", [snapshot(today)], attempt="2"))


if __name__ == "__main__":
    unittest.main()
