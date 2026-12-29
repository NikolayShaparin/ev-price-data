"""Runs the steps of the workflows about places near chargers, with local repositories in place of GitHub."""

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import textwrap
import unittest
from datetime import UTC, datetime
from pathlib import Path

from ev_price_data import dc_amenities

from .test_run import _bash

ROOT = Path(__file__).parents[1]
# In place of the collectors, which write the file or directory given by the environment, or fail without it.
# Any other call is a real one. Nothing waits.
_REPLACEMENTS = """
sleep() { :; }
python() {
  case "$*" in
    *"ev_price_data.amenities "*) printf %s "$NEW_FILE" > out-amenities/amenities.json ;;
    *"dc_amenities collect"*)
      printf '%s\\n' "$@" > "$RUNNER_TEMP/arguments"
      if [ -n "$NEW_DIRECTORY" ]; then cp -r "$NEW_DIRECTORY" out-amenities/amenities; else return 1; fi ;;
    *) "$PYTHON" "$@" ;;
  esac
}
"""


def steps(workflow: str) -> dict[str, str]:
    """The text of each step by its name."""
    text = (ROOT / ".github" / "workflows" / workflow).read_text("utf-8")
    parts = re.split(r"\n      - name: ", text)[1:]
    return {part.split("\n")[0]: part for part in parts}


def script(step: str) -> str:
    lines = step.split("        run: |\n")[1].split("\n")
    end = next((n for n, line in enumerate(lines) if line and not line.startswith(" " * 10)), len(lines))
    return textwrap.dedent("\n".join(lines[:end]))


@unittest.skipIf(_bash() is None, "no bash")
class AmenitiesWorkflowsTest(unittest.TestCase):
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name)
        self.origin = self.directory / "origin"
        self.work = self.directory / "work"
        self.temp = self.directory / "temp"
        self.temp.mkdir()
        self.git(self.directory, "init", "-q", "--bare", "origin")
        self.git(self.directory, "init", "-q", "work")
        self.git(self.work, "remote", "add", "origin", self.origin.as_uri())

    def git(self, directory: Path, *arguments: str) -> str:
        identity = ("-c", "user.name=test", "-c", "user.email=test@example.org")
        done = subprocess.run(["git", *identity, *arguments], cwd=directory, capture_output=True, text=True, check=True)
        return done.stdout

    def files(self, name: str, distance: int) -> Path:
        """Complete files for other DC chargers, which differ by the distance of their only place."""
        site = {"lat": 40.0, "lon": -20.0, "places": [{"category": "food", "distance": distance}]}
        directory = self.directory / name / "amenities"
        dc_amenities._write(directory, dc_amenities._files([site], 1, datetime(2026, 12, 28, tzinfo=UTC)))
        return directory

    def publish(self, *directories: Path) -> None:
        """Makes the branch, with a file for the Superchargers and the given files."""
        source = self.directory / "source"
        self.git(self.directory, "init", "-q", "-b", "amenities", "source")
        (source / "amenities.json").write_text('"old"')
        for directory in directories:
            shutil.copytree(directory, source / "amenities")
        self.git(source, "add", ".")
        self.git(source, "commit", "-q", "-m", "old")
        self.git(source, "push", "-q", self.origin.as_uri(), "amenities")

    def run_step(self, step: str, **environment: str) -> subprocess.CompletedProcess[str]:
        # Relative, because the shell on Windows does not take a drive letter everywhere.
        fixed = {"RUNNER_TEMP": "../temp", "GITHUB_OUTPUT": "../temp/output", "GITHUB_REPOSITORY": "Owner/data"}
        fixed |= {"PYTHON": Path(sys.executable).as_posix(), "PYTHONPATH": str(ROOT), "PYTHONDONTWRITEBYTECODE": "1"}
        text = re.sub(r'"https://x-access-token.*?\.git"', f'"{self.origin.as_uri()}"', script(step))
        return subprocess.run(
            [_bash(), "-e", "-c", _REPLACEMENTS + text],
            cwd=self.work, env=os.environ | fixed | environment, capture_output=True, text=True,
        )  # fmt: skip

    def weekly(self, new: Path | None, accept_drop: str = "false") -> bool:
        """Runs the weekly job from the step for the previous files on. Returns whether it succeeds."""
        by_name = steps("amenities.yml")
        names = list(by_name)
        output = self.temp / "output"
        output.unlink(missing_ok=True)
        environment = {
            "NEW_FILE": '"new"', "NEW_DIRECTORY": new.relative_to(self.directory).as_posix() if new else "",
            "ACCEPT_DROP": accept_drop,
        }  # fmt: skip
        if new:
            environment["NEW_DIRECTORY"] = "../" + environment["NEW_DIRECTORY"]
        outcome, outputs, succeeded = "", {}, True
        for name in names[names.index("Get the previous files") :]:
            step = by_name[name]
            if name == "Keep the previous places near other DC chargers":
                self.assertIn("steps.other.outcome != 'success' && steps.previous.outputs.directory != ''", step)
                if outcome == "success" or "directory" not in outputs:
                    continue
            elif name == "Fail if the places near other DC chargers were not collected":
                self.assertIn("if: ${{ steps.other.outcome != 'success' }}", step)
                if outcome == "success":
                    continue
            else:
                self.assertNotIn("        if: ", step)
            previous = outputs.get("file" if name == "Collect the places" else "directory", "")
            done = self.run_step(step, PREVIOUS=previous, **environment)
            if name == "Get the previous files" and output.exists():
                outputs = dict(line.split("=", 1) for line in output.read_text().splitlines())
            if name == "Collect the places near other DC chargers":
                self.assertIn("continue-on-error: true", step)
                outcome = "failure" if done.returncode else "success"
            elif done.returncode:
                self.assertIn("::error::", done.stdout, done.stderr)
                succeeded = False
                break
        return succeeded

    def published(self) -> tuple[str, int | None]:
        """The file for the Superchargers on the branch, and the distance in the files for other DC chargers."""
        target = self.directory / "published"
        shutil.rmtree(target, ignore_errors=True)
        self.git(self.directory, "clone", "-q", "-b", "amenities", self.origin.as_uri(), "published")
        self.assertTrue((target / "README.md").is_file())
        superchargers = json.loads((target / "amenities.json").read_text())
        if not (target / "amenities").exists():
            return superchargers, None
        dc_amenities.check(target / "amenities")
        [tile] = (target / "amenities" / "10").rglob("*.json")
        return superchargers, json.loads(tile.read_text())["sites"][0]["places"][0]["distance"]

    def test_expressions_of_the_weekly_run(self) -> None:
        """GitHub takes an unknown name in an expression for an empty text, so a mistake would not show."""
        workflow = (ROOT / ".github" / "workflows" / "amenities.yml").read_text("utf-8")
        inputs = workflow.split("    inputs:\n")[1].split("\npermissions:")[0]
        self.assertEqual(re.findall(r"^      (\w+):$", inputs, re.MULTILINE), ["accept_drop"])
        self.assertIn("\n    timeout-minutes: 330\n", workflow)

        by_name = steps("amenities.yml")
        accept_drop = "ACCEPT_DROP: ${{ inputs.accept_drop }}"
        for name, *lines in (
            ("Get the previous files", "id: previous"),
            ("Collect the places", accept_drop, "PREVIOUS: ${{ steps.previous.outputs.file }}"),
            (
                "Collect the places near other DC chargers",
                "id: other",
                "continue-on-error: true",
                "timeout-minutes: 240",
                accept_drop,
                "PREVIOUS: ${{ steps.previous.outputs.directory }}",
            ),
            (
                "Keep the previous places near other DC chargers",
                "if: ${{ steps.other.outcome != 'success' && steps.previous.outputs.directory != '' }}",
                "PREVIOUS: ${{ steps.previous.outputs.directory }}",
            ),
            (
                "Fail if the places near other DC chargers were not collected",
                "if: ${{ steps.other.outcome != 'success' }}",
            ),
        ):
            for line in lines:
                with self.subTest(name, line=line):
                    self.assertIn(line, [text.strip() for text in by_name[name].split("\n")])

    def test_weekly_run_publishes_both(self) -> None:
        self.publish(self.files("old", 1))
        self.assertTrue(self.weekly(self.files("new", 2)))
        self.assertEqual(self.published(), ("new", 2))
        arguments = (self.temp / "arguments").read_text().split()
        self.assertEqual(arguments[arguments.index("--dataset-url") + 1], "https://owner.github.io/data")
        self.assertEqual(arguments[arguments.index("--previous") + 1], "../temp/previous/amenities")
        self.assertNotIn("--accept-drop", arguments)

    def test_weekly_run_keeps_the_previous_files_for_dc_chargers_if_their_step_fails(self) -> None:
        self.publish(self.files("old", 1))
        self.assertFalse(self.weekly(None))
        self.assertEqual(self.published(), ("new", 1))

    def test_first_weekly_runs(self) -> None:
        self.assertFalse(self.weekly(None))
        self.assertEqual(self.published(), ("new", None))
        self.assertNotIn("--previous", (self.temp / "arguments").read_text())

    def test_first_weekly_run_for_dc_chargers(self) -> None:
        self.publish()
        self.assertTrue(self.weekly(self.files("new", 2), accept_drop="true"))
        self.assertEqual(self.published(), ("new", 2))
        arguments = (self.temp / "arguments").read_text()
        self.assertNotIn("--previous", arguments)
        self.assertIn("--accept-drop", arguments)

    def daily(self) -> str:
        """Runs the daily steps about these files. Returns the output of the one that gets them."""
        by_name = steps("daily.yml")
        step = by_name["Get the places near other DC chargers"]
        self.assertIn("continue-on-error: true", step)
        done = self.run_step(step)
        self.assertEqual(done.returncode, 0, done.stderr)
        for name, target in (("first", "public-first"), ("full", "public")):
            (self.work / target).mkdir()
            self.assertEqual(self.run_step(by_name[f"Add the places to the {name} publication"]).returncode, 0)
            self.assertFalse((self.work / target / "amenities.json").exists())
        self.assertEqual((self.work / "public/amenities").exists(), (self.work / "public-first/amenities").exists())
        return done.stdout

    def test_daily_run_adds_complete_files_to_both_publications(self) -> None:
        self.publish(files := self.files("new", 2))
        self.assertNotIn("::warning::", self.daily())
        expected = {p.relative_to(files): p.read_bytes() for p in files.rglob("*.json")}
        self.assertEqual(len(expected), 2)
        for target in ("public-first", "public"):
            directory = self.work / target / "amenities"
            self.assertEqual({p.relative_to(directory): p.read_bytes() for p in directory.rglob("*.json")}, expected)

    def test_daily_run_without_usable_files(self) -> None:
        def missing(files: Path) -> None:
            next(files.glob("10/*/*.json")).unlink()

        def damaged(files: Path) -> None:
            next(files.glob("10/*/*.json")).write_bytes(b"{}")

        for case in (missing, damaged, None, "unreachable"):
            with self.subTest(getattr(case, "__name__", case)):
                self.setUp()
                if callable(case):
                    case(files := self.files("new", 2))
                    self.publish(files)
                elif case is None:
                    self.publish()
                self.assertIn("::warning::Published without the places near other DC chargers", self.daily())
                self.assertFalse((self.work / "public" / "amenities").exists())


if __name__ == "__main__":
    unittest.main()
