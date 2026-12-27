#!/usr/bin/env python3
"""Starts the GitHub Actions workflows on time, because GitHub drops most scheduled runs.

Self-contained: needs only Python 3.13 or later. All times are UTC.

Without options it runs forever. With --once it checks one workflow and exits:
0 = started or nothing to do, 1 = failed, 2 = wrong configuration, 3 = GitHub refused the request.
"""

import argparse
import http.client
import json
import logging
import os
import signal
import sys
import threading
import time
import urllib.error
import urllib.request
from datetime import UTC, datetime, timedelta
from pathlib import Path

DEFAULT_REPOSITORY = "NikolayShaparin/ev-price-data"
USER_AGENT = "workflow-trigger"
API = "https://api.github.com"
API_VERSION = "2026-03-10"
TIMEOUT = 30
# Pauses before the retries. The first one gives a started run the time to appear in the list.
PAUSES = (30, 120, 300)
# A longer pause that GitHub asks for is not waited for; the next slot tries again.
MAX_WAIT = 900

# (hour, minute) of each day
SLOTS = {
    "status-fr": tuple((hour, minute) for hour in range(24) for minute in range(7, 60, 10)),
    "daily": ((3, 17), (9, 17), (15, 17)),
    "amenities": ((1, 47),),
}
# Data that was created this long before the first daily slot, or later, counts for that day. It must be
# less than 12 h, so that data of the retry at 15:17 does not count for the next day.
EARLY = timedelta(hours=6)
# amenities runs weekly: it is started if its newest successful run was created longer ago than this. So a
# failed or missed week is tried again the next day. It is half a day less than a week, so that a run that
# was started some hours late does not move the next one to the day after.
AMENITIES_AGE = timedelta(days=6.5)

OK, FAILED, CONFIG, REFUSED = 0, 1, 2, 3

log = logging.getLogger("trigger")


class Retry(Exception):
    """A failure that can pass. `wait` is the pause in seconds that GitHub asks for."""

    def __init__(self, reason: str, wait: float = 0) -> None:
        super().__init__(reason)
        self.wait = wait


class Refused(Exception):
    """GitHub refused the request; repeating it does not help."""


def next_slot(name: str, now: datetime) -> datetime:
    """The first slot after `now`."""
    midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)
    for day in (0, 1):
        for hour, minute in SLOTS[name]:
            slot = midnight + timedelta(days=day, hours=hour, minutes=minute)
            if slot > now:
                return slot
    raise AssertionError("no slot within two days")


def data_is_due_after(now: datetime) -> datetime:
    """Published data that was created before this moment is out of date."""
    hour, minute = SLOTS["daily"][0]
    first = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if first > now:
        first -= timedelta(days=1)
    return first - EARLY


class _Redirects(urllib.request.HTTPRedirectHandler):
    """Does not follow a redirect of a request with the token, so that it never reaches another address."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if req.has_header("Authorization"):
            return None
        return super().redirect_request(req, fp, code, msg, headers, newurl)


_opener = urllib.request.build_opener(_Redirects)


def send(method: str, url: str, headers: dict[str, str], body: bytes | None) -> tuple[int, dict[str, str], bytes]:
    """One request. Returns status, headers with lower-case names, and body."""
    request = urllib.request.Request(url, data=body, headers=headers, method=method)
    try:
        response = _opener.open(request, timeout=TIMEOUT)
    except urllib.error.HTTPError as error:
        response = error
    with response:
        return response.status, {name.lower(): value for name, value in response.headers.items()}, response.read()


class Trigger:
    def __init__(self, repository: str, token: str, *, dry_run: bool = False, send=send,
                 now=lambda: datetime.now(UTC), sleep=time.sleep) -> None:
        owner, name = repository.split("/")
        self.repository = repository
        self.index_url = f"https://{owner.lower()}.github.io/{name}/index.json"
        self.dry_run = dry_run
        self._token = token
        self._send = send
        self._now = now
        self._sleep = sleep

    def check(self, name: str) -> int:
        """Starts the workflow if that is needed, with retries. Returns an exit code."""
        for pause in (*PAUSES, None):
            try:
                self._attempt(name)
                return OK
            except Refused as error:
                log.error("%s: %s", name, error)
                return REFUSED
            except Retry as error:
                if pause is None or error.wait > MAX_WAIT:
                    log.error("%s: %s. Giving up until the next slot.", name, error)
                    return FAILED
                wait = max(pause, error.wait)
                log.warning("%s: %s. Next try in %.0f s.", name, error, wait)
                self._sleep(wait)
        raise AssertionError("unreachable")

    def run_forever(self, name: str) -> None:
        while True:
            slot = next_slot(name, self._now())
            log.info("%s: next check at %s", name, slot.strftime("%Y-%m-%d %H:%M UTC"))
            # In short steps, because the clock can jump, for example after the host has slept.
            while (left := (slot - self._now()).total_seconds()) > 0:
                self._sleep(min(left, 60))
            try:
                self.check(name)
            except Exception:
                log.exception("%s: unexpected error", name)

    def _attempt(self, name: str) -> None:
        """One try. It looks for an active run first, so a lost answer does not start a second run."""
        workflow = f"/repos/{self.repository}/actions/workflows/{name}.yml"
        answer = self._api("GET", f"{workflow}/runs?per_page=30")
        try:
            listed = json.loads(answer)["workflow_runs"]
            active = any(run["status"] != "completed" for run in listed)
            recent = name == "amenities" and not active and self._succeeded_recently(listed)
        except (ValueError, KeyError, TypeError):
            raise Retry("the list of runs is unreadable") from None
        if active:
            log.info("%s: a run is active, nothing to do", name)
        elif name == "daily" and self._is_published():
            return
        elif recent:
            log.info("%s: the newest successful run is recent, nothing to do", name)
        elif self.dry_run:
            log.info("%s: dry run, would start the workflow", name)
        else:
            self._api("POST", f"{workflow}/dispatches", json.dumps({"ref": "main"}).encode())
            log.info("%s: workflow started", name)

    def _succeeded_recently(self, runs: list) -> bool:
        """Whether a successful run is young enough. A time that cannot be read raises ValueError or TypeError."""
        times = [datetime.fromisoformat(run["created_at"]) for run in runs if run["conclusion"] == "success"]
        # A time without time zone cannot be subtracted and raises TypeError.
        return any(self._now() - created <= AMENITIES_AGE for created in times)

    def _is_published(self) -> bool:
        """Whether the data of today is published already. If in doubt it is not."""
        try:
            status, _, body = self._send("GET", self.index_url, {"User-Agent": USER_AGENT}, None)
            if status == 404:
                log.info("daily: nothing is published")
                return False
            if status != 200:
                raise ValueError(f"status {status}")
            created = datetime.fromisoformat(json.loads(body)["created"])
            if created.tzinfo is None:
                raise ValueError("time without time zone")
        except (OSError, http.client.HTTPException, ValueError, KeyError, TypeError) as error:
            log.warning("daily: index.json is unreadable (%s: %s)", type(error).__name__, error)
            return False
        published = created >= data_is_due_after(self._now())
        log.info("daily: published data is from %s, %s", created.isoformat(),
                 "nothing to do" if published else "out of date")
        return published

    def _api(self, method: str, path: str, body: bytes | None = None) -> bytes:
        headers = {
            "Accept": "application/vnd.github+json",
            "Authorization": f"Bearer {self._token}",
            "User-Agent": USER_AGENT,
            "X-GitHub-Api-Version": API_VERSION,
        }
        try:
            status, answer_headers, answer = self._send(method, API + path, headers, body)
        except (OSError, http.client.HTTPException) as error:
            raise Retry(f"{method} failed ({type(error).__name__}: {error})") from None
        if 200 <= status < 300:
            return answer
        remaining = answer_headers.get("x-ratelimit-remaining")
        retry_after = answer_headers.get("retry-after")
        if status == 429 or (status == 403 and (retry_after or remaining == "0" or b"rate limit" in answer.lower())):
            wait = 60.0
            if retry_after and retry_after.isdigit():
                wait = float(retry_after)
            elif remaining == "0" and answer_headers.get("x-ratelimit-reset", "").isdigit():
                wait = max(wait, int(answer_headers["x-ratelimit-reset"]) - self._now().timestamp())
            raise Retry(f"rate limit ({method}, status {status})", wait)
        if status >= 500:
            raise Retry(f"{method} failed with status {status}")
        if status in (401, 403, 404):
            raise Refused(
                f"{method} was refused with status {status}. Check that the token has not expired, is for "
                f"{self.repository} and has the permission 'Actions: read and write'."
            )
        raise Refused(f"{method} was refused with status {status}")


def read_token() -> str:
    """From the file named by GITHUB_TOKEN_FILE, or from GITHUB_TOKEN. Errors never contain the token."""
    path = os.environ.get("GITHUB_TOKEN_FILE")
    token = (Path(path).read_text(encoding="utf-8-sig") if path else os.environ.get("GITHUB_TOKEN", "")).strip()
    if not token:
        raise ValueError("no token: set GITHUB_TOKEN_FILE or GITHUB_TOKEN")
    # Other characters would make the HTTP library fail with a message that shows the token.
    if not all("!" <= character <= "~" for character in token):
        raise ValueError("the token contains characters that a token cannot have")
    return token


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Starts the GitHub Actions workflows on time.")
    parser.add_argument("--once", choices=sorted(SLOTS), help="check this workflow once and exit")
    parser.add_argument("--dry-run", action="store_true", help="only read, never start a workflow")
    args = parser.parse_args(argv)

    logging.Formatter.converter = time.gmtime
    logging.basicConfig(stream=sys.stdout, level=logging.INFO, datefmt="%Y-%m-%dT%H:%M:%SZ",
                        format="%(asctime)s %(levelname)s %(message)s")
    repository = os.environ.get("GITHUB_REPOSITORY") or DEFAULT_REPOSITORY
    try:
        trigger = Trigger(repository, read_token(), dry_run=args.dry_run)
    except (OSError, ValueError) as error:
        log.error("wrong configuration: %s", error)
        return CONFIG

    # Ends the program at once, also during a pause. The other threads are daemons.
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(OK if args.once is None else 128 + signal.SIGTERM))
    if args.once:
        return trigger.check(args.once)
    log.info("started for %s%s", repository, " (dry run)" if args.dry_run else "")
    # One thread per workflow, so that the retries of one do not delay the others.
    threads = [threading.Thread(target=trigger.run_forever, args=(name,), daemon=True) for name in SLOTS]
    for thread in threads:
        thread.start()
    while all(thread.is_alive() for thread in threads):
        time.sleep(5)
    return FAILED


if __name__ == "__main__":
    sys.exit(main())
