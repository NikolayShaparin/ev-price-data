"""Downloads for all source adapters: one request at a time, with a pause where the server asks for one."""

import logging
import time
from collections.abc import Callable
from datetime import UTC, datetime
from email.message import Message
from email.utils import parsedate_to_datetime
from http.client import HTTPException
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import Request, urlopen

USER_AGENT = "Python-urllib"
TIMEOUT_SECONDS = 180
"""For connecting and for each read, not for the whole download. A query service sends nothing until it has
run the query, which can take as long as the time limit stated in the query."""
ATTEMPTS = 4
LONGEST_PAUSE_SECONDS = 300
_CHUNK = 1 << 20
_ERROR_BYTES = 4096
_LOG = logging.getLogger("ev_price_data.download")


class DownloadError(Exception):
    """The file could not be downloaded, even after repeating the request."""

    def __init__(
        self, message: str, status: int | None = None, body: str = "", requested_pause: float | None = None
    ) -> None:
        super().__init__(message)
        self.status = status
        """The status of the server's last answer, None if there was none."""
        self.body = body
        """The beginning of the body of that answer, empty if there is none."""
        self.requested_pause = requested_pause
        """The pause in seconds that the server asked for in that answer, None if it asked for none."""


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
    # Without the query, which is long and could name a key.
    address = urlsplit(url)
    name = f"{address.hostname}{address.path}"
    try:
        for attempt in range(1, attempts + 1):
            started = time.monotonic()
            try:
                headers = _fetch(Request(url, data, {"User-Agent": user_agent}), part)
            # An HTTPError is an OSError as well, so it has to come first.
            except HTTPError as error:
                body = _error_body(error)
                pause = requested = _requested_pause(error.headers.get("Retry-After"))
                if error.code != 429 and error.code < 500:
                    raise DownloadError(f"{url}: status {error.code}", error.code, body, requested) from error
                problem: Exception = error
            except (OSError, HTTPException) as error:
                pause, requested, body, problem = None, None, "", error
            else:
                part.replace(target)
                megabytes = target.stat().st_size / 1e6
                _LOG.info("%s: %.2f MB in %.1f s", name, megabytes, time.monotonic() - started)
                return headers
            if pause is None:
                pause = 5 * 2 ** (attempt - 1)
            if attempt == attempts or pause > LONGEST_PAUSE_SECONDS:
                status = problem.code if isinstance(problem, HTTPError) else None
                raise DownloadError(f"{url}: {problem} (attempt {attempt})", status, body, requested) from problem
            status = problem.code if isinstance(problem, HTTPError) else "none"
            _LOG.info("%s: retry in %.0f s, status %s, %s", name, pause, status, problem)
            sleep(pause)
    finally:
        part.unlink(missing_ok=True)


def _error_body(error: HTTPError) -> str:
    """The beginning of the body of an error answer, which is closed. Empty if it cannot be read."""
    try:
        return error.read(_ERROR_BYTES).decode("utf-8", errors="replace")
    except (OSError, HTTPException, ValueError):
        return ""
    finally:
        error.close()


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
