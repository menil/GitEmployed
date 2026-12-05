"""Stale job search issue sweeper and cleaner.

Identifies open, inactive 'ready-to-apply' issues that have had no user
activity since triage, evaluates whether their job posting has closed,
and archives them by transitioning to 'Mismatched/Closed' with an 'expired'
reason label.
"""

from __future__ import annotations

import datetime
import logging
import random
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

import requests

from gitemployed.github_client import GitHubClient, extract_label_names
from gitemployed.liveness import JobLivenessStatus, LivenessResult, check_job_liveness
from gitemployed.schema import DEFAULT_ROTATION_DAYS
from gitemployed.scraper import extract_apply_url
from gitemployed.status_model import (
    EXPIRED_LABEL,
    LABEL_TO_STATUS,
    WANT_TO_APPLY_LABEL,
    sync_lifecycle_label,
)

logger = logging.getLogger(__name__)

DEFAULT_BOT_LOGINS: frozenset[str] = frozenset(
    {
        "github-actions[bot]",
        "github-actions",
    }
)

# Pacing after HTTP 429. Kept small because a sweep makes hundreds of checks
# inside a job with a hard timeout.
BACKOFF_BASE_SECONDS = 1.0
BACKOFF_MAX_SECONDS = 8.0
# Stop the sweep once throttling is clearly sustained...
MAX_CONSECUTIVE_RATE_LIMITED = 5
# ...or once backing off has cost this much of the job's time budget.
MAX_TOTAL_BACKOFF_SECONDS = 300.0


class RateLimitPacer:
    """Adapt the delay between liveness checks to HTTP 429 responses.

    The delay doubles after a throttled check and halves after a clean one, so
    one stray 429 does not slow the rest of the sweep.
    """

    def __init__(self, request_delay: float = 0.0) -> None:
        self.request_delay = request_delay
        self.backoff = 0.0
        self.total_backoff = 0.0
        self.consecutive_exhausted = 0

    @property
    def tripped(self) -> bool:
        return (
            self.consecutive_exhausted >= MAX_CONSECUTIVE_RATE_LIMITED
            or self.total_backoff >= MAX_TOTAL_BACKOFF_SECONDS
        )

    def wait(self) -> None:
        """Sleep for the configured delay or the backoff, whichever is longer."""
        delay = max(self.request_delay, self.backoff)
        if delay > 0:
            time.sleep(delay)
        # Only time beyond the user's own pacing counts against the budget.
        self.total_backoff += max(0.0, self.backoff - self.request_delay)

    def record(self, result: LivenessResult) -> None:
        """Update the backoff from the outcome of one check."""
        if result.rate_limited:
            self.backoff = min(
                BACKOFF_MAX_SECONDS, max(BACKOFF_BASE_SECONDS, self.backoff * 2)
            )
        else:
            halved = self.backoff / 2
            self.backoff = halved if halved >= BACKOFF_BASE_SECONDS else 0.0

        # "Exhausted" means the retry was throttled too, so nothing was learned.
        exhausted = result.rate_limited and result.http_status == 429
        self.consecutive_exhausted = self.consecutive_exhausted + 1 if exhausted else 0


def is_bot_comment(
    comment: dict[str, Any], bot_logins: set[str] | frozenset[str] | None = None
) -> bool:
    """Return True if a comment was authored by a bot or automated workflow."""
    user = comment.get("user") or {}
    if user.get("type") == "Bot":
        return True
    login = (user.get("login") or "").strip().lower()
    active_bot_logins = bot_logins if bot_logins is not None else DEFAULT_BOT_LOGINS
    if login in active_bot_logins:
        return True
    body = comment.get("body") or ""
    # Automation comment markers used in GitEmployed
    return (
        "<!-- gitemployed:status-update -->" in body
        or "<!-- gitemployed:gmail-notice -->" in body
    )


def has_human_activity(
    comments: list[dict[str, Any]],
    bot_logins: set[str] | frozenset[str] | None = None,
) -> bool:
    """Check if any comments were posted by a non-bot human user."""
    return any(not is_bot_comment(c, bot_logins=bot_logins) for c in comments)


@dataclass
class StaleJobEvaluation:
    """Per-issue evaluation record during a stale cleanup sweep."""

    issue_number: int
    title: str
    apply_url: str | None
    liveness: LivenessResult | None
    action_taken: str
    details: str = ""


@dataclass
class StaleCleanupSummary:
    """Aggregated results from a stale cleanup execution."""

    inspected_count: int = 0
    closed_count: int = 0
    skipped_active_count: int = 0
    skipped_inconclusive_count: int = 0
    skipped_human_activity_count: int = 0
    skipped_bookmarked_count: int = 0
    skipped_no_url_count: int = 0
    skipped_rate_limited_count: int = 0
    evaluations: list[StaleJobEvaluation] = field(default_factory=list)


def calculate_cutoff_date(
    days: int, now: datetime.datetime | None = None
) -> datetime.date:
    """Calculate the ISO cutoff date (YYYY-MM-DD) for inactivity."""
    current_time = now or datetime.datetime.now(datetime.UTC)
    cutoff = current_time - datetime.timedelta(days=max(0, days))
    return cutoff.date()


def fetch_stale_candidate_issues(
    gh_client: GitHubClient,
    days_inactive: int = 30,
    limit: int | None = None,
    now: datetime.datetime | None = None,
) -> list[dict[str, Any]]:
    """Query GitHub API for open ready-to-apply issues updated before cutoff date.

    Args:
        gh_client: Initialized GitHub client.
        days_inactive: Number of days without updates required to qualify.
        limit: Maximum number of issues to return (None for all).
        now: Optional injected current datetime.

    Returns:
        List of matching issue dictionaries.
    """
    cutoff_date = calculate_cutoff_date(days_inactive, now=now).isoformat()
    query = (
        f"repo:{gh_client.repo} is:issue is:open label:ready-to-apply "
        f"updated:<{cutoff_date}"
    )
    logger.info("Searching stale issues with query: '%s'", query)

    candidates: list[dict[str, Any]] = []
    page = 1
    per_page = 100

    while True:
        issues = gh_client.search_issues(query, per_page=per_page, page=page)
        if not issues:
            break

        for issue in issues:
            candidates.append(issue)
            if limit is not None and len(candidates) >= limit:
                return candidates

        if len(issues) < per_page:
            break
        page += 1

    return candidates


def select_rotation_group(
    candidates: list[dict[str, Any]],
    rotation_days: int,
    now: datetime.datetime | None = None,
) -> list[dict[str, Any]]:
    """Pick the candidates whose turn it is to be checked today.

    Grouping by issue number needs no stored state, and an issue keeps its day
    however many other issues are opened or closed.

    Args:
        candidates: All stale candidate issues.
        rotation_days: Number of daily groups; 1 selects every candidate.
        now: Optional injected current datetime.

    Returns:
        The candidates in today's group.
    """
    if rotation_days <= 1:
        return candidates
    today = (now or datetime.datetime.now(datetime.UTC)).date().toordinal()
    return [
        issue
        for issue in candidates
        if (issue.get("number") or 0) % rotation_days == today % rotation_days
    ]


def clean_stale_issues(
    gh_client: GitHubClient,
    days_inactive: int = 30,
    dry_run: bool = False,
    limit: int | None = None,
    include_bookmarked: bool = False,
    session: requests.Session | None = None,
    now: datetime.datetime | None = None,
    request_delay: float = 0.0,
    shuffle_fn: Callable[[list[dict[str, Any]]], None] | None = None,
    rotation_days: int = DEFAULT_ROTATION_DAYS,
) -> StaleCleanupSummary:
    """Find and clean up stale, expired job search issues.

    Args:
        gh_client: Initialized GitHubClient instance.
        days_inactive: Days of inactivity before an issue is eligible.
        dry_run: If True, evaluate without mutating GitHub issues or board.
        limit: Maximum number of issues to evaluate.
        include_bookmarked: Whether to inspect 'want-to-apply' bookmarked roles.
        session: Optional injected requests.Session for URL inspection.
        now: Optional injected current datetime for testing.
        request_delay: Minimum delay in seconds between liveness checks; it
            grows automatically while the job board returns HTTP 429.
        shuffle_fn: In-place shuffle of the candidates, injectable for tests.
        rotation_days: Split candidates into this many daily groups and check
            only today's; 1 checks them all.

    Returns:
        StaleCleanupSummary object.
    """
    rotating = rotation_days > 1
    # When rotating, the cap applies to today's group, not to the search.
    candidates = fetch_stale_candidate_issues(
        gh_client,
        days_inactive=days_inactive,
        limit=None if rotating else limit,
        now=now,
    )
    if rotating:
        total = len(candidates)
        candidates = select_rotation_group(candidates, rotation_days, now=now)
        logger.info(
            "Rotation over %d days: checking %d of %d stale issues today",
            rotation_days,
            len(candidates),
            total,
        )
    summary = StaleCleanupSummary(inspected_count=len(candidates))

    # A sweep can stop early, so vary the order to keep the same issues from
    # being left unchecked run after run.
    (shuffle_fn or random.shuffle)(candidates)
    if rotating and limit is not None:
        candidates = candidates[:limit]
        summary.inspected_count = len(candidates)

    req_session = session or requests.Session()
    close_session = session is None
    evaluated_url_count = 0
    pacer = RateLimitPacer(request_delay)

    try:
        for index, issue in enumerate(candidates):
            if pacer.tripped:
                summary.skipped_rate_limited_count = len(candidates) - index
                logger.warning(
                    "Stopping stale cleanup due to rate limiting; "
                    "%d issues left unchecked.",
                    summary.skipped_rate_limited_count,
                )
                break

            num = issue.get("number") or 0
            title = issue.get("title") or ""
            node_id = issue.get("node_id") or ""
            body = issue.get("body") or ""
            labels = set(extract_label_names(issue.get("labels", [])))

            # Guard 1: Skip bookmarked 'want-to-apply' unless explicitly included
            if WANT_TO_APPLY_LABEL in labels and not include_bookmarked:
                logger.info(
                    "Skipping issue #%d '%s': bookmarked with '%s'",
                    num,
                    title,
                    WANT_TO_APPLY_LABEL,
                )
                summary.skipped_bookmarked_count += 1
                summary.evaluations.append(
                    StaleJobEvaluation(
                        issue_number=num,
                        title=title,
                        apply_url=None,
                        liveness=None,
                        action_taken="skipped_bookmarked",
                        details=f"Tagged with {WANT_TO_APPLY_LABEL}",
                    )
                )
                continue

            # Guard 2: Skip issues with human interaction/comments
            try:
                comments = gh_client.list_comments(num)
                if has_human_activity(comments):
                    logger.info(
                        "Skipping issue #%d '%s': contains human activity/comments",
                        num,
                        title,
                    )
                    summary.skipped_human_activity_count += 1
                    summary.evaluations.append(
                        StaleJobEvaluation(
                            issue_number=num,
                            title=title,
                            apply_url=None,
                            liveness=None,
                            action_taken="skipped_human_activity",
                            details="Contains non-bot user comments",
                        )
                    )
                    continue
            except Exception as ce:
                logger.warning("Failed to fetch comments for issue #%d: %s", num, ce)

            # Guard 3: Extract Apply URL
            apply_url = extract_apply_url(body)
            if not apply_url:
                logger.warning(
                    "Skipping issue #%d '%s': no Apply URL found in body",
                    num,
                    title,
                )
                summary.skipped_no_url_count += 1
                summary.evaluations.append(
                    StaleJobEvaluation(
                        issue_number=num,
                        title=title,
                        apply_url=None,
                        liveness=None,
                        action_taken="skipped_no_url",
                        details="No apply URL found in body",
                    )
                )
                continue

            # Pacing delay between HTTP liveness checks to prevent rate limits
            if evaluated_url_count > 0:
                pacer.wait()
            evaluated_url_count += 1

            # Evaluate Liveness
            logger.info("Checking liveness for issue #%d: %s", num, apply_url)
            try:
                liveness = check_job_liveness(apply_url, session=req_session)
            except Exception as le:
                logger.error("Failed to evaluate liveness for issue #%d: %s", num, le)
                summary.skipped_inconclusive_count += 1
                summary.evaluations.append(
                    StaleJobEvaluation(
                        issue_number=num,
                        title=title,
                        apply_url=apply_url,
                        liveness=None,
                        action_taken="skipped_inconclusive",
                        details=f"Unexpected error: {le}",
                    )
                )
                continue

            pacer.record(liveness)

            if liveness.status == JobLivenessStatus.OPEN:
                logger.info("Issue #%d is still open: %s", num, liveness.reason)
                summary.skipped_active_count += 1
                summary.evaluations.append(
                    StaleJobEvaluation(
                        issue_number=num,
                        title=title,
                        apply_url=apply_url,
                        liveness=liveness,
                        action_taken="skipped_active",
                        details=liveness.reason,
                    )
                )
                continue

            if liveness.status == JobLivenessStatus.INCONCLUSIVE:
                logger.info(
                    "Issue #%d liveness is inconclusive: %s",
                    num,
                    liveness.reason,
                )
                summary.skipped_inconclusive_count += 1
                summary.evaluations.append(
                    StaleJobEvaluation(
                        issue_number=num,
                        title=title,
                        apply_url=apply_url,
                        liveness=liveness,
                        action_taken="skipped_inconclusive",
                        details=liveness.reason,
                    )
                )
                continue

            # Liveness is CLOSED -> Execute closure action
            if dry_run:
                logger.info(
                    "[DRY RUN] Would close issue #%d '%s': %s",
                    num,
                    title,
                    liveness.reason,
                )
                summary.closed_count += 1
                summary.evaluations.append(
                    StaleJobEvaluation(
                        issue_number=num,
                        title=title,
                        apply_url=apply_url,
                        liveness=liveness,
                        action_taken="dry_run_closed",
                        details=liveness.reason,
                    )
                )
                continue

            logger.info(
                "Closing expired issue #%d '%s': %s", num, title, liveness.reason
            )
            try:
                # 1. Add expired label and sync lifecycle to triage-mismatched
                if EXPIRED_LABEL not in labels:
                    gh_client.add_labels(num, [EXPIRED_LABEL])
                    labels.add(EXPIRED_LABEL)
                sync_lifecycle_label(gh_client, num, "triage-mismatched", labels)

                # 2. Update Projects V2 column if configured
                if gh_client.project_id and node_id:
                    status_name = LABEL_TO_STATUS["triage-mismatched"]
                    try:
                        gh_client.update_project_status(node_id, status_name)
                    except Exception as pe:
                        logger.warning(
                            "Failed to update Projects V2 status for #%d: %s",
                            num,
                            pe,
                        )

                # 3. Close the GitHub issue
                gh_client.close_issue(num)

                # 4. Re-assert the column once GitHub's "closed -> Done"
                # automation has settled
                if gh_client.project_id and node_id:
                    gh_client.ensure_project_status(node_id, status_name)

                summary.closed_count += 1
                summary.evaluations.append(
                    StaleJobEvaluation(
                        issue_number=num,
                        title=title,
                        apply_url=apply_url,
                        liveness=liveness,
                        action_taken="closed",
                        details=liveness.reason,
                    )
                )
            except Exception as ie:
                logger.error("Failed to close issue #%d: %s", num, ie)

    finally:
        if close_session:
            req_session.close()

    logger.info(
        "Stale cleanup completed: %d inspected, %d closed, %d active, "
        "%d inconclusive, %d unchecked (rate limited)",
        summary.inspected_count,
        summary.closed_count,
        summary.skipped_active_count,
        summary.skipped_inconclusive_count,
        summary.skipped_rate_limited_count,
    )
    return summary
