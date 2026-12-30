"""ARQ ends a job on any exception other than ``Retry``, ``RetryJob`` or ``CancelledError``.

A job that wants another attempt therefore has to ask for it.
"""

from collections.abc import Sequence

from arq import Retry


def retry_unless_exhausted(
    job_try: int, delays: Sequence[float], cause: BaseException | None = None
) -> None:
    """Raise ``Retry`` while attempts remain; return on the last one.

    ``delays`` holds the wait after each failed attempt, so a job runs at most
    ``len(delays) + 1`` times. The caller does its terminal handling after this call.
    """
    if job_try <= len(delays):
        raise Retry(defer=delays[job_try - 1]) from cause
