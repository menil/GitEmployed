"""Tests for resuming LinkedIn searches that were cut short by HTTP 429."""

import logging
from unittest.mock import patch

import pandas as pd
import pytest
import requests
from jobspy import scrape_jobs

from gitemployed.search_backoff import (
    JOBSPY_LINKEDIN_LOGGER,
    search_with_backoff,
)


def _jobs(*ids: int, site: str = "linkedin") -> pd.DataFrame:
    return pd.DataFrame(
        [{"site": site, "job_url": f"https://example.com/{i}"} for i in ids]
    )


class FakeSearch:
    """Scripted scrape function: each step is (result, throttled)."""

    def __init__(self, *steps: tuple) -> None:
        self.steps = list(steps)
        self.calls: list[dict] = []

    def __call__(self, **kwargs):
        self.calls.append(kwargs)
        result, throttled = self.steps.pop(0)
        if throttled:
            logging.getLogger(JOBSPY_LINKEDIN_LOGGER).error(
                "LinkedIn response status code 429"
            )
        if isinstance(result, Exception):
            raise result
        return result


def _run(fake: FakeSearch, wanted: int = 20, sites: list[str] | None = None):
    waits: list[float] = []
    result = search_with_backoff(
        fake,
        sleep_fn=waits.append,
        site_name=sites or ["linkedin"],
        results_wanted=wanted,
    )
    return result.jobs, waits


def test_unthrottled_short_result_is_not_retried(caplog) -> None:
    fake = FakeSearch((_jobs(1), False))
    with caplog.at_level(logging.INFO, logger="job_scraper"):
        jobs, waits = _run(fake)
    # Running out of matches is normal and must not be reported as a problem.
    assert caplog.text == ""
    assert len(jobs) == 1
    assert waits == []
    assert len(fake.calls) == 1


def test_resume_that_ends_short_without_429_is_logged(caplog) -> None:
    fake = FakeSearch((_jobs(1), True), (_jobs(2), False))
    with caplog.at_level(logging.INFO, logger="job_scraper"):
        _run(fake)
    assert "ended at 2 of 20 results without another 429" in caplog.text
    assert "cut short" not in caplog.text


def test_none_result_becomes_empty_frame() -> None:
    jobs, waits = _run(FakeSearch((None, False)))
    assert jobs.empty
    assert waits == []


def test_resumes_from_collected_offset_and_drops_overlap() -> None:
    fake = FakeSearch((_jobs(1, 2), True), (_jobs(2, 3), False))
    jobs, waits = _run(fake)
    assert list(jobs["job_url"]) == [f"https://example.com/{i}" for i in (1, 2, 3)]
    assert waits == [15.0]
    assert fake.calls[1]["offset"] == 2
    assert fake.calls[1]["results_wanted"] == 18


def test_waits_grow_exponentially_then_warns(caplog) -> None:
    empty = (pd.DataFrame(), True)
    fake = FakeSearch(empty, empty, empty, empty)
    with caplog.at_level(logging.WARNING, logger="job_scraper"):
        jobs, waits = _run(fake)
    assert jobs.empty
    assert waits == [15.0, 30.0, 60.0]
    assert "Search cut short by LinkedIn rate limiting" in caplog.text


def test_throttle_after_all_results_does_not_retry() -> None:
    fake = FakeSearch((_jobs(1, 2), True))
    _, waits = _run(fake, wanted=2)
    assert waits == []


@pytest.mark.parametrize(("collected", "retried"), [(10, True), (11, False)])
def test_retries_only_while_a_full_page_is_missing(
    collected: int, retried: bool
) -> None:
    fake = FakeSearch((_jobs(*range(collected)), True), (_jobs(99), False))
    _, waits = _run(fake, wanted=20)
    assert bool(waits) is retried


def test_empty_result_is_retried_even_when_few_are_wanted() -> None:
    fake = FakeSearch((pd.DataFrame(), True), (_jobs(1), False))
    jobs, waits = _run(fake, wanted=5)
    assert len(jobs) == 1
    assert waits == [15.0]


def test_only_linkedin_is_resumed_and_counted() -> None:
    first = pd.concat([_jobs(1), _jobs(9, site="indeed")], ignore_index=True)
    fake = FakeSearch((first, True), (_jobs(2), False))
    jobs, _ = _run(fake, sites=["linkedin", "indeed"])
    assert len(jobs) == 3
    assert fake.calls[1]["site_name"] == ["linkedin"]
    assert fake.calls[1]["offset"] == 1


def test_failed_resume_keeps_collected_results() -> None:
    fake = FakeSearch((_jobs(1), True), (RuntimeError("boom"), False))
    jobs, _ = _run(fake)
    assert len(jobs) == 1


def test_detector_is_removed_when_search_raises() -> None:
    jobspy_logger = logging.getLogger(JOBSPY_LINKEDIN_LOGGER)
    before = list(jobspy_logger.handlers)
    with pytest.raises(RuntimeError):
        _run(FakeSearch((RuntimeError("boom"), False)))
    assert jobspy_logger.handlers == before


def _result(fake: FakeSearch, wanted: int = 20):
    return search_with_backoff(
        fake,
        sleep_fn=lambda _s: None,
        site_name=["linkedin"],
        results_wanted=wanted,
    )


def test_status_complete_when_short_without_rate_limit() -> None:
    result = _result(FakeSearch((_jobs(1), False)))
    assert (result.status, result.rate_limit_retries) == ("complete", 0)


def test_status_complete_after_resume_ends_short() -> None:
    result = _result(FakeSearch((_jobs(1), True), (_jobs(2), False)))
    assert (result.status, result.rate_limit_retries) == ("complete", 1)


def test_status_capped_when_all_wanted_results_returned() -> None:
    result = _result(FakeSearch((_jobs(1, 2), False)), wanted=2)
    assert result.status == "capped"


def test_status_capped_after_resume_fills_the_window() -> None:
    fake = FakeSearch((_jobs(*range(10)), True), (_jobs(*range(10, 20)), False))
    result = _result(fake)
    assert (result.status, result.rate_limit_retries) == ("capped", 1)


def test_status_throttled_when_retries_exhausted() -> None:
    empty = (pd.DataFrame(), True)
    result = _result(FakeSearch(empty, empty, empty, empty))
    assert (result.status, result.rate_limit_retries) == ("throttled", 3)


def _response(status: int, ids: range = range(0)) -> requests.Response:
    cards = "".join(
        f'<div class="base-search-card" data-entity-urn="urn:li:jobPosting:{i}">'
        f'<h3 class="base-search-card__title">Engineer {i}</h3>'
        '<h4 class="base-search-card__subtitle">Acme</h4>'
        '<span class="job-search-card__location">Springfield, IL</span></div>'
        for i in ids
    )
    response = requests.Response()
    response.status_code = status
    response._content = cards.encode()
    return response


def test_real_jobspy_429_is_detected_and_resumed() -> None:
    """Contract test: fails if JobSpy changes how it reports throttling."""
    pages = [_response(200, range(10)), _response(429), _response(200, range(10, 15))]
    with (
        patch.object(requests.Session, "request", side_effect=pages) as request,
        patch("jobspy.linkedin.time.sleep"),
    ):
        waits: list[float] = []
        result = search_with_backoff(
            scrape_jobs,
            sleep_fn=waits.append,
            site_name=["linkedin"],
            search_term="engineer",
            results_wanted=20,
        )
    assert len(result.jobs) == 15
    assert result.status == "complete"
    assert result.rate_limit_retries == 1
    assert waits == [15.0]
    assert request.call_args_list[-1].kwargs["params"]["start"] == 10
