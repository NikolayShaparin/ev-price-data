"""Shows how far a run is: log lines on stdout, a summary table, and a check run on GitHub.

GitHub does not give out the log of a job that is still running. The output of a check run on the
commit can be read at any time, so it is updated while the run goes on. Nothing here may fail or
slow down a build.
"""

import json
import logging
import sys
import threading
import time
from collections import deque
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any
from urllib.request import Request, urlopen

CHECK_NAME = "Dataset progress"
UPDATE_SECONDS = 30
"""At most one update in this time, apart from the last one."""
HEARTBEAT_SECONDS = 120
"""An update at least this often, so that a wait can be told from a run that hangs."""
_TIMEOUT_SECONDS = 30
_CLOSE_SECONDS = 60
_LINES = 30
_CELL_CHARACTERS = 200
_SUMMARY_CHARACTERS = 65000
"""GitHub rejects a longer summary."""
_ROOT = "ev_price_data."

_LOG = logging.getLogger("ev_price_data.progress")


def source_of(record: logging.LogRecord) -> str:
    """Which source or part of the pipeline a record is about."""
    name = record.name.removeprefix(_ROOT)
    # A source is read in a thread with its name, and its downloads are logged by the download helper.
    if name == "download" and record.threadName != "MainThread":
        return record.threadName or name
    return name


def _duration(seconds: float) -> str:
    minutes, seconds = divmod(int(seconds), 60)
    hours, minutes = divmod(minutes, 60)
    return f"{hours}:{minutes:02d}:{seconds:02d}"


def _one_line(text: str) -> str:
    # GitHub Actions reads commands at the start of a line, so there must be no line break, and
    # those that start with "##[" also anywhere in a line.
    return " ".join(text.split()).replace("##[", "## [")


class LineFormatter(logging.Formatter):
    """One line per record: UTC time, time since the start, source, message."""

    def __init__(self, start: float) -> None:
        super().__init__()
        self.start = start

    def format(self, record: logging.LogRecord) -> str:
        moment = datetime.fromtimestamp(record.created, UTC)
        elapsed = _duration(max(0.0, record.created - self.start))
        return f"{moment:%Y-%m-%dT%H:%M:%SZ} +{elapsed} [{source_of(record)}] {_one_line(record.getMessage())}"


@dataclass
class _Source:
    state: str = "waiting"
    started: float | None = None
    seconds: float | None = None
    points: int | None = None
    priced: int | None = None
    reason: str = ""
    message: str = ""


class Progress(logging.Handler):
    """Collects from the log records what each source and stage is doing.

    A record can carry `state` (running, done, partial, failed, kept), `seconds`, `points`, `priced` and `reason` of
    its source, or `stage` and `seconds` of a stage.
    """

    def __init__(self, sources: Sequence[str], *, clock: Callable[[], float] = time.time) -> None:
        super().__init__()
        self._clock = clock
        self.start = clock()
        self.setFormatter(LineFormatter(self.start))
        self.sources = {name: _Source() for name in sources}
        self.stages: dict[str, tuple[float, float | None]] = {}
        """By name, when it has started and how long it took, None while it runs."""
        self.lines: deque[str] = deque(maxlen=_LINES)
        self.changes = 0

    def emit(self, record: logging.LogRecord) -> None:
        try:
            self.lines.append(self.format(record))
            self.changes += 1
            values = record.__dict__
            if "stage" in values:
                started = self.stages.get(values["stage"], (record.created, None))[0]
                self.stages[values["stage"]] = started, values.get("seconds")
                return
            source = self.sources.get(source_of(record))
            if source is None:
                return
            source.message = _one_line(record.getMessage())
            if values.get("state") == "running":
                source.started = record.created
            for name in ("state", "seconds", "points", "priced", "reason"):
                if name in values:
                    setattr(source, name, values[name])
        except Exception:
            self.handleError(record)

    def title(self, conclusion: str | None = None) -> str:
        with self.lock:
            elapsed = _duration(self._clock() - self.start)
            # A workflow run can have two builds, which differ in the sources that they keep.
            names = ", ".join(name for name, s in self.sources.items() if s.state == "kept")
            kept = f", kept: {names}" if names else ""
            if conclusion is not None:
                return f"{conclusion} after {elapsed}{kept}"
            done = sum(s.state in ("done", "partial", "failed") for s in self.sources.values())
            running = ", ".join(name for name, s in self.sources.items() if s.state == "running")
            stage = next((name for name, (_, seconds) in reversed(self.stages.items()) if seconds is None), "")
            now = f"reading {running}" if running else stage or "running"
            to_read = sum(s.state != "kept" for s in self.sources.values())
            return f"{done} of {to_read} sources read, {now}, {elapsed}{kept}"

    def table(self, *, live: bool = False) -> str:
        """Markdown. With `live`, also the latest message of each source and the last log lines."""

        def row(*cells: object) -> str:
            texts = ("-" if c is None or c == "" else str(c) for c in cells)
            return "| " + " | ".join(t[:_CELL_CHARACTERS].replace("|", "\\|") for t in texts) + " |"

        with self.lock:
            now = self._clock()
            columns = ["source", "state", "duration", "points", "priced points", "reason"]
            if live:
                columns.append("latest message")
            result = [row(*columns), row(*["---"] * len(columns))]
            for name, source in self.sources.items():
                seconds = source.seconds
                if seconds is None and source.started is not None:
                    seconds = now - source.started
                duration = None if seconds is None else _duration(seconds)
                cells = [name, source.state, duration, source.points, source.priced, source.reason]
                if live:
                    cells.append(source.message)
                result.append(row(*cells))
            result += ["", row("stage", "duration"), row("---", "---")]
            for name, (started, seconds) in self.stages.items():
                text = f"{_duration(now - started)} so far" if seconds is None else _duration(seconds)
                result.append(row(name, text))
            if live:
                result += ["", "Last log lines:", "", "```"]
                result += [line.replace("```", "'''") for line in self.lines]
                result.append("```")
        return "\n".join(result) + "\n"


def _send(token: str) -> Callable[[str, str, Mapping[str, Any]], Any]:
    def send(method: str, url: str, body: Mapping[str, Any]) -> Any:
        headers = {
            "Accept": "application/vnd.github+json",
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
            "User-Agent": "Python-urllib",
        }
        request = Request(url, json.dumps(body).encode("utf-8"), headers, method=method)
        with urlopen(request, timeout=_TIMEOUT_SECONDS) as response:
            return json.load(response)

    return send


class CheckRun:
    """Publishes the progress as the output of a check run, from a thread of its own."""

    def __init__(
        self,
        progress: Progress,
        send: Callable[[str, str, Mapping[str, Any]], Any],
        *,
        url: str,
        sha: str,
        run_id: str,
        output_file: str | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        """`url` is the one of the check runs of the repository. The ID is added to `output_file`."""
        self._progress = progress
        self._send = send
        self._url = url
        self._sha = sha
        self._run_id = run_id
        self._output_file = output_file
        self._clock = clock
        self._id: int | None = None
        self._sent_at: float | None = None
        self._sent_changes = 0
        self._failed = False
        self._conclusion = "failure"
        self._closing = threading.Event()
        self._thread = threading.Thread(target=self._run, name="progress", daemon=True)

    def start(self) -> None:
        self._thread.start()

    def close(self, conclusion: str) -> None:
        """Completes the check run. Waits for that only a limited time."""
        self._conclusion = conclusion
        self._closing.set()
        self._thread.join(_CLOSE_SECONDS)

    def _run(self) -> None:
        self.tick()
        while not self._closing.wait(1):
            self.tick()
        self._publish(self._conclusion)

    def tick(self) -> None:
        """Sends an update if one is due."""
        if self._sent_at is not None:
            since = self._clock() - self._sent_at
            changed = self._progress.changes != self._sent_changes
            if since < (UPDATE_SECONDS if changed else HEARTBEAT_SECONDS):
                return
        self._publish()

    def _publish(self, conclusion: str | None = None) -> None:
        try:
            self._sent_changes = self._progress.changes
            head = f"Updated {datetime.now(UTC):%Y-%m-%d %H:%M:%S} UTC, run {self._run_id}.\n\n"
            summary = head + self._progress.table(live=True)
            if len(summary) > _SUMMARY_CHARACTERS:
                summary = summary[:_SUMMARY_CHARACTERS] + "\n```\n"
            body: dict[str, Any] = {"output": {"title": self._progress.title(conclusion), "summary": summary}}
            if conclusion is not None:
                body |= {"status": "completed", "conclusion": conclusion}
            if self._id is None:
                body |= {"name": CHECK_NAME, "head_sha": self._sha, "external_id": self._run_id}
                body.setdefault("status", "in_progress")
                self._id = int(self._send("POST", self._url, body)["id"])
                if self._output_file:
                    # For the step of the workflow that completes the check run if this process is killed.
                    with open(self._output_file, "a", encoding="utf-8") as file:
                        file.write(f"check_run_id={self._id}\n")
            else:
                self._send("PATCH", f"{self._url}/{self._id}", body)
        except Exception as error:  # Progress must never fail a build.
            if not self._failed:
                self._failed = True
                # Not the text of the error: it can contain the request's headers and so the token.
                status = getattr(error, "code", None)
                _LOG.warning(
                    "progress cannot be published (%s%s), further failures are not logged",
                    type(error).__name__,
                    "" if status is None else f", status {status}",
                )
        finally:
            # Counted from the end of the request, so that a slow one does not shorten the pause.
            self._sent_at = self._clock()


def check_run(progress: Progress, environment: Mapping[str, str]) -> CheckRun | None:
    """The check run of the current GitHub Actions run, None if the environment does not describe one."""
    names = ("GITHUB_TOKEN", "GITHUB_REPOSITORY", "GITHUB_SHA", "GITHUB_RUN_ID")
    if not all(environment.get(name) for name in names):
        return None
    token, repository, sha, run_id = (environment[name] for name in names)
    api = environment.get("GITHUB_API_URL") or "https://api.github.com"
    return CheckRun(
        progress,
        _send(token),
        url=f"{api}/repos/{repository}/check-runs",
        sha=sha,
        run_id=run_id,
        output_file=environment.get("GITHUB_OUTPUT"),
    )


def console_handler(start: float) -> logging.Handler:
    """Writes each record to stdout at once."""
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(LineFormatter(start))
    return handler
