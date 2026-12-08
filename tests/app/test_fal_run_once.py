"""`run_once`: one call is one request, and a failure says whether it was billed."""

from __future__ import annotations

import httpx
import pytest

from app.providers.fal import run_once
from app.providers.types import ProviderError, ProviderRefused

ROOT = "https://queue.test"
SUBMITTED = {
    "request_id": "req-9",
    "status_url": f"{ROOT}/m/requests/req-9/status",
    "response_url": f"{ROOT}/m/requests/req-9",
}


def _client(handler: object) -> httpx.Client:
    return httpx.Client(transport=httpx.MockTransport(handler))  # type: ignore[arg-type]


def test_it_submits_exactly_once_and_returns_the_request_id() -> None:
    posts: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            posts.append(str(request.url))
            return httpx.Response(200, json=SUBMITTED)
        if request.url.path.endswith("/status"):
            return httpx.Response(200, json={"status": "COMPLETED"})
        return httpx.Response(200, json={"video": {"url": "https://cdn/x.mp4"}})

    run = run_once(_client(handler), "m", {"prompt": "p"}, queue_root=ROOT, poll_interval_s=0)
    assert posts == [f"{ROOT}/m"]
    assert run.request_id == "req-9"
    assert run.result["video"]["url"] == "https://cdn/x.mp4"


def test_a_rejection_at_submission_is_free() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(422, json={"detail": "bad field"})

    with pytest.raises(ProviderRefused) as exc:
        run_once(_client(handler), "m", {}, queue_root=ROOT)
    assert exc.value.billed is False


def test_a_failure_after_acceptance_is_billed_and_is_not_retried() -> None:
    """The old lip sync helper resubmitted here. That is a second paid job."""
    posts = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal posts
        if request.method == "POST":
            posts += 1
            return httpx.Response(200, json=SUBMITTED)
        if request.url.path.endswith("/status"):
            return httpx.Response(200, json={"status": "COMPLETED"})
        return httpx.Response(422, json={"msg": "Failed to download the file"})

    with pytest.raises(ProviderError) as exc:
        run_once(_client(handler), "m", {}, queue_root=ROOT, poll_interval_s=0)
    assert posts == 1
    assert exc.value.billed is True
    assert exc.value.request_id == "req-9"


def test_a_timeout_is_billed_and_carries_the_request_id() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            return httpx.Response(200, json=SUBMITTED)
        return httpx.Response(200, json={"status": "IN_PROGRESS"})

    with pytest.raises(ProviderError, match="did not finish") as exc:
        run_once(_client(handler), "m", {}, queue_root=ROOT, poll_interval_s=0, timeout_s=0)
    assert exc.value.billed is True and exc.value.request_id == "req-9"
