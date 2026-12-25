"""Downloads for all source adapters: one request at a time, with a pause where the server asks for one."""

import time
from collections.abc import Callable
from datetime import UTC, datetime
from email.message import Message
from email.utils import parsedate_to_datetime
from http.client import HTTPException
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen

USER_AGENT = "Python-urllib"
TIMEOUT_SECONDS = 180
"""For connecting and for each read, not for the whole download. A query service sends nothing until it has
run the query, which can take as long as the time limit stated in the query."""
ATTEMPTS = 4
LONGEST_PAUSE_SECONDS = 300
_CHUNK = 1 << 20


class DownloadError(Exception):
    """The file could not be downloaded, even after repeating the request."""

    def __init__(self, message: str, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status
        """The status of the server's last answer, None if there was none."""


def download(
    url: str,
    target: Path,
    *,
    data: bytes | None = None,
    user_agent: str = USER_AGENT,
    attempts: int = ATTEMPTS,
    sleep: Callable[[float], None] = time.sleep,
) -> Message:
    """Writes the content of `url` to `target`, which is replaced only by a complete file.

    Returns the headers of the response. With `data`, a form in URL encoding, the request is a POST.

    The request is repeated after 429, server errors and broken connections, up to
    `attempts` requests in total. If the server asks for
    a pause longer than `LONGEST_PAUSE_SECONDS`, it is not asked again.
    """
    part = target.with_name(target.name + ".part")
    try:
        for attempt in range(1, attempts + 1):
            try:
                headers = _fetch(Request(url, data, {"User-Agent": user_agent}), part)
            # An HTTPError is an OSError as well, so it has to come first.
            except HTTPError as error:
                error.close()
                pause = _requested_pause(error.headers.get("Retry-After"))
                if error.code != 429 and error.code < 500:
                    raise DownloadError(f"{url}: status {error.code}", error.code) from error
                problem: Exception = error
            except (OSError, HTTPException) as error:
                pause, problem = None, error
            else:
                part.replace(target)
                return headers
            if pause is None:
                pause = 5 * 2 ** (attempt - 1)
            if attempt == attempts or pause > LONGEST_PAUSE_SECONDS:
                status = problem.code if isinstance(problem, HTTPError) else None
                raise DownloadError(f"{url}: {problem} (attempt {attempt})", status) from problem
            sleep(pause)
    finally:
        part.unlink(missing_ok=True)


def _fetch(request: Request, target: Path) -> Message:
    with urlopen(request, timeout=TIMEOUT_SECONDS) as response, target.open("wb") as file:
        size = 0
        while chunk := response.read(_CHUNK):
            file.write(chunk)
            size += len(chunk)
        # Reading in chunks does not report a connection that ends too early.
        expected = response.headers.get("Content-Length")
        if expected is not None and size != int(expected):
            raise ConnectionError(f"{size} of {expected} bytes received")
        return response.headers


def _requested_pause(retry_after: str | None) -> float | None:
    """Seconds from a Retry-After header, which contains either seconds or a date."""
    if retry_after is None:
        return None
    if retry_after.strip().isdecimal():
        return int(retry_after)
    try:
        moment = parsedate_to_datetime(retry_after)
    except ValueError:
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    return max(0.0, (moment - datetime.now(UTC)).total_seconds())
