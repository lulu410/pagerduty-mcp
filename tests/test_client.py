import httpx
import pytest

from pagerduty_mcp.client import NotFoundError, PagerDutyAPIError


async def test_paginate_follows_offsets_until_more_is_false(client, api):
    route = api.get("/services")
    route.side_effect = [
        httpx.Response(200, json={"services": [{"id": "A"}, {"id": "B"}], "more": True}),
        httpx.Response(200, json={"services": [{"id": "C"}], "more": False}),
    ]
    items, truncated = await client.paginate("/services", "services", page_size=2)
    assert [i["id"] for i in items] == ["A", "B", "C"]
    assert truncated is False
    offsets = [c.request.url.params["offset"] for c in route.calls]
    assert offsets == ["0", "2"]


async def test_paginate_stops_at_max_items_and_reports_truncation(client, api):
    api.get("/services").mock(
        return_value=httpx.Response(200, json={"services": [{"id": "X"}] * 2, "more": True})
    )
    items, truncated = await client.paginate("/services", "services", page_size=2, max_items=4)
    assert len(items) == 4
    assert truncated is True


async def test_429_waits_for_ratelimit_reset_then_succeeds(client, api, sleeper):
    api.get("/incidents").side_effect = [
        httpx.Response(429, headers={"ratelimit-reset": "3"}, json={"error": {"message": "slow down"}}),
        httpx.Response(200, json={"incidents": []}),
    ]
    assert await client.get("/incidents") == {"incidents": []}
    assert len(sleeper.calls) == 1
    assert 3 <= sleeper.calls[0] <= 3.25  # server-provided reset + small jitter


async def test_429_with_long_reset_fails_fast_as_retryable(client, api, sleeper):
    api.get("/incidents").mock(return_value=httpx.Response(429, headers={"retry-after": "55"}, json={}))
    with pytest.raises(PagerDutyAPIError) as exc:
        await client.get("/incidents")
    assert exc.value.retryable is True
    assert exc.value.retry_after == 55
    assert "Retry after about 56 seconds" in str(exc.value)
    assert sleeper.calls == []  # didn't block the agent


async def test_5xx_retried_with_backoff_then_gives_up(client, api, sleeper):
    route = api.get("/incidents").mock(return_value=httpx.Response(503, json={}))
    with pytest.raises(PagerDutyAPIError) as exc:
        await client.get("/incidents")
    assert route.call_count == 4  # 1 try + 3 retries
    assert exc.value.retryable is True
    assert sleeper.calls == sorted(sleeper.calls)  # exponential growth


async def test_transport_errors_are_retried(client, api, sleeper):
    api.get("/services").side_effect = [httpx.ConnectTimeout("boom"), httpx.Response(200, json={"ok": 1})]
    assert await client.get("/services") == {"ok": 1}
    assert len(sleeper.calls) == 1


async def test_401_is_not_retried_and_says_its_config(client, api, sleeper):
    route = api.get("/services").mock(return_value=httpx.Response(401, json={}))
    with pytest.raises(PagerDutyAPIError) as exc:
        await client.get("/services")
    assert route.call_count == 1
    assert exc.value.retryable is False
    assert "token" in str(exc.value)


async def test_404_raises_not_found(client, api):
    api.get("/incidents/NOPE").mock(
        return_value=httpx.Response(404, json={"error": {"message": "Incident Not Found", "code": 5001}})
    )
    with pytest.raises(NotFoundError):
        await client.get("/incidents/NOPE")


async def test_400_surfaces_api_validation_errors(client, api):
    api.get("/incidents").mock(
        return_value=httpx.Response(
            400, json={"error": {"message": "Invalid Input Provided", "errors": ["Sort by must be ..."]}}
        )
    )
    with pytest.raises(PagerDutyAPIError, match="Sort by must be"):
        await client.get("/incidents")
