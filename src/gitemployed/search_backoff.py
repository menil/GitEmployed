"""Exponential backoff for job searches that LinkedIn cuts short with HTTP 429.

JobSpy pages through LinkedIn results and, on any non-200 response, logs an
error and returns whatever it has collected so far. Nothing is raised and the
result looks like an ordinary short list, so the only way to tell a throttled
search from an exhausted one is to watch JobSpy's own logger.
"""

import logging
import time
from collections.abc import Callable
from typing import Any

import pandas as pd

logger = logging.getLogger("job_scraper")

JOBSPY_LINKEDIN_LOGGER = "jobspy.linkedin"
# Coupled to JobSpy's wording; a contract test runs the real library against it.
RATE_LIMIT_MESSAGE = "response status code 429"

SEARCH_MAX_RETRIES = 3
SEARCH_BACKOFF_BASE_SECONDS = 15.0
# LinkedIn's guest search returns 10 postings per request.
LINKEDIN_PAGE_SIZE = 10


class _RateLimitDetector(logging.Handler):
    """Record whether JobSpy reported an HTTP 429 while attached."""

    def __init__(self) -> None:
        super().__init__()
        self.rate_limited = False

    def emit(self, record: logging.LogRecord) -> None:
        if RATE_LIMIT_MESSAGE in record.getMessage():
            self.rate_limited = True


def _search_once(
    scrape_fn: Callable[..., pd.DataFrame | None], **search_kwargs: Any
) -> tuple[pd.DataFrame, bool]:
    """Run one search and report whether LinkedIn throttled it."""
    detector = _RateLimitDetector()
    jobspy_logger = logging.getLogger(JOBSPY_LINKEDIN_LOGGER)
    jobspy_logger.addHandler(detector)
    try:
        jobs = scrape_fn(**search_kwargs)
    finally:
        jobspy_logger.removeHandler(detector)
    return (pd.DataFrame() if jobs is None else jobs), detector.rate_limited


def _linkedin_count(jobs: pd.DataFrame) -> int:
    """Count LinkedIn rows, which is where a resumed search has to start."""
    if "site" not in jobs.columns:
        return len(jobs)
    return int((jobs["site"] == "linkedin").sum())


def _merge(collected: pd.DataFrame, extra: pd.DataFrame) -> pd.DataFrame:
    """Append resumed results, dropping postings that were already returned."""
    frames = [frame for frame in (collected, extra) if not frame.empty]
    if not frames:
        return collected
    merged = pd.concat(frames, ignore_index=True)
    if "job_url" in merged.columns:
        merged = merged.drop_duplicates(subset="job_url", ignore_index=True)
    return merged


def search_with_backoff(
    scrape_fn: Callable[..., pd.DataFrame | None],
    sleep_fn: Callable[[float], None] | None = None,
    *,
    results_wanted: int,
    **search_kwargs: Any,
) -> pd.DataFrame:
    """Search, then resume with exponential backoff while LinkedIn throttles.

    Args:
        scrape_fn: JobSpy's ``scrape_jobs`` or a compatible callable.
        sleep_fn: Wait function, injectable for tests. Defaults to time.sleep.
        results_wanted: Number of results to collect per site.
        **search_kwargs: Other arguments for ``scrape_fn``.

    Returns:
        All results collected, which may still be short if throttling persists.
    """
    sleep = sleep_fn or time.sleep
    jobs, rate_limited = _search_once(
        scrape_fn, results_wanted=results_wanted, **search_kwargs
    )

    retries = 0
    while rate_limited and retries < SEARCH_MAX_RETRIES:
        collected = _linkedin_count(jobs)
        remaining = results_wanted - collected
        # Less than a page short is not worth another long wait. A search that
        # returned nothing is always retried, however few results were wanted.
        if remaining <= 0 or (collected and remaining < LINKEDIN_PAGE_SIZE):
            break
        delay = SEARCH_BACKOFF_BASE_SECONDS * (2**retries)
        retries += 1
        logger.info(
            "LinkedIn rate-limited the search at %d/%d results; "
            "resuming in %.0fs (%d/%d)",
            collected,
            results_wanted,
            delay,
            retries,
            SEARCH_MAX_RETRIES,
        )
        sleep(delay)

        # Only LinkedIn is resumed: other boards already returned their results.
        resume_kwargs = {
            **search_kwargs,
            "site_name": ["linkedin"],
            "results_wanted": remaining,
            "offset": collected,
        }
        try:
            extra, rate_limited = _search_once(scrape_fn, **resume_kwargs)
        except Exception as e:
            # Keep what we already have rather than losing the whole query.
            logger.warning("Resuming the rate-limited search failed: %s", e)
            break
        jobs = _merge(jobs, extra)

    if rate_limited and _linkedin_count(jobs) < results_wanted:
        logger.warning(
            "Search cut short by LinkedIn rate limiting: got %d of %d results "
            "after %d retries; some postings may be missing.",
            _linkedin_count(jobs),
            results_wanted,
            retries,
        )
    elif retries and _linkedin_count(jobs) < results_wanted:
        # Usually the end of the matches, so not a warning; but JobSpy can also
        # stop for other reasons, which its own log lines will show.
        logger.info(
            "Resumed search ended at %d of %d results without another 429.",
            _linkedin_count(jobs),
            results_wanted,
        )
    return jobs
