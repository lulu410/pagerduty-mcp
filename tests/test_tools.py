import httpx
import pytest

from pagerduty_mcp import tools
from pagerduty_mcp.tools import ToolInputError

from .conftest import oncall, service, user


# ------------------------------------------------------------ name handling


@pytest.mark.parametrize(
    "full,expected",
    [("Kyle Martinez", ("Kyle", "Martinez")), ("Mary Jo Van Dyke", ("Mary", "Jo Van Dyke")), ("Cher", ("Cher", "")), ("", ("", ""))],
)
def test_split_name(full, expected):
    assert tools.split_name(full) == expected


# ------------------------------------------------------- service resolution


async def test_resolve_service_prefers_exact_name_over_partial_matches(client, api):
    api.get("/services").mock(
        return_value=httpx.Response(
            200, json={"services": [service("P1", "Payments API"), service("P2", "Payments")], "more": False}
        )
    )
    svc = await tools.resolve_service(client, "payments")
    assert svc["id"] == "P2"


async def test_resolve_service_ambiguous_lists_candidates(client, api):
    api.get("/services").mock(
        return_value=httpx.Response(
            200, json={"services": [service("P1", "Payments API"), service("P2", "Payments Worker")], "more": False}
        )
    )
    with pytest.raises(ToolInputError) as exc:
        await tools.resolve_service(client, "pay")
    assert "Payments API (P1)" in str(exc.value) and "Payments Worker (P2)" in str(exc.value)


async def test_resolve_service_no_match_points_to_list_services(client, api):
    api.get("/services").mock(return_value=httpx.Response(200, json={"services": [], "more": False}))
    with pytest.raises(ToolInputError, match="list_services"):
        await tools.resolve_service(client, "nope")


async def test_resolve_service_by_id_skips_search(client, api):
    api.get("/services/PG6HW8H").mock(return_value=httpx.Response(200, json={"service": service("PG6HW8H")}))
    search = api.get("/services")
    svc = await tools.resolve_service(client, "PG6HW8H")
    assert svc["id"] == "PG6HW8H"
    assert not search.called


# ------------------------------------------------------------------ on-call


async def test_oncall_groups_people_formats_contacts_and_sorts_by_level(client, api):
    alice = user("PALICE1", "Alice Smith", push=True, sms_enabled=False)
    bob = user("PBOB001", "Bob Jones")
    api.get("/services").mock(return_value=httpx.Response(200, json={"services": [service()], "more": False}))
    route = api.get("/oncalls").mock(
        return_value=httpx.Response(
            200,
            json={
                "oncalls": [
                    oncall(bob, 2, schedule="Secondary"),
                    oncall(alice, 1, schedule="Primary", end="2026-12-08T17:00:00Z"),
                    oncall(alice, 3, schedule="Primary"),  # same person, another level
                ],
                "more": False,
            },
        )
    )

    result = await tools.get_oncall_for_service(client, "Payments")

    params = route.calls.last.request.url.params
    assert params.get_list("escalation_policy_ids[]") == ["PEP0001"]
    assert set(params.get_list("include[]")) == {"users", "contact_methods"}

    people = result["on_call"]
    assert [p["first_name"] for p in people] == ["Alice", "Bob"]  # level 1 first
    alice_out = people[0]
    assert alice_out["last_name"] == "Smith"
    assert alice_out["escalation_levels"] == [1, 3]
    assert alice_out["on_call_until"] == "2026-12-08T17:00:00Z"
    cm = alice_out["contact_methods"]
    assert set(cm) == {"email", "phone", "sms"}  # push dropped
    assert cm["phone"][0]["address"] == "+1 4155550000"
    assert cm["sms"][0]["enabled"] is False
    assert "enabled" not in cm["email"][0]


async def test_oncall_empty_is_reported_as_coverage_gap(client, api):
    api.get("/services").mock(return_value=httpx.Response(200, json={"services": [service()], "more": False}))
    api.get("/oncalls").mock(return_value=httpx.Response(200, json={"oncalls": [], "more": False}))
    result = await tools.get_oncall_for_service(client, "Payments")
    assert result["on_call"] == []
    assert "coverage gap" in result["note"]


async def test_oncall_fetches_contact_methods_when_only_references_returned(client, api):
    u = {
        "id": "PREF001",
        "name": "Ref User",
        "contact_methods": [{"id": "C1", "type": "email_contact_method_reference", "summary": "Default"}],
    }
    api.get("/services").mock(return_value=httpx.Response(200, json={"services": [service()], "more": False}))
    api.get("/oncalls").mock(return_value=httpx.Response(200, json={"oncalls": [oncall(u, 1)], "more": False}))
    cm_route = api.get("/users/PREF001/contact_methods").mock(
        return_value=httpx.Response(
            200, json={"contact_methods": [{"type": "email_contact_method", "label": "Default", "address": "r@ex.com"}]}
        )
    )
    result = await tools.get_oncall_for_service(client, "Payments")
    assert cm_route.called
    assert result["on_call"][0]["contact_methods"]["email"][0]["address"] == "r@ex.com"


# ---------------------------------------------------------------- incidents


def incident(iid, num, status="triggered", urgency="high", acks=None):
    return {
        "id": iid,
        "incident_number": num,
        "title": f"Incident {num}",
        "description": f"Incident {num}",
        "status": status,
        "urgency": urgency,
        "priority": {"summary": "P1"},
        "service": {"id": "PSVC001", "summary": "Payments"},
        "escalation_policy": {"id": "PEP0001", "summary": "Payments EP"},
        "created_at": "2026-12-01T00:00:00Z",
        "assignments": [{"assignee": {"id": "PALICE1", "summary": "Alice Smith"}}],
        "acknowledgements": acks or [],
        "teams": [{"summary": "Core"}],
        "html_url": f"https://x.pagerduty.com/incidents/{iid}",
    }


async def test_list_open_incidents_queries_all_time_and_summarizes(client, api):
    api.get("/services").mock(return_value=httpx.Response(200, json={"services": [service()], "more": False}))
    route = api.get("/incidents").mock(
        return_value=httpx.Response(
            200,
            json={
                "incidents": [
                    incident("I1", 1),
                    incident("I2", 2, status="acknowledged", acks=[{"acknowledger": {"summary": "Bob Jones"}, "at": "t"}]),
                    incident("I3", 3, urgency="low"),
                ],
                "more": True,
                "total": 7,
            },
        )
    )

    result = await tools.list_open_incidents(client, service="Payments", urgency=None, limit=3)

    params = route.calls.last.request.url.params
    assert params["date_range"] == "all"  # otherwise long-open incidents are silently missed
    assert params.get_list("statuses[]") == ["triggered", "acknowledged"]
    assert params.get_list("service_ids[]") == ["PSVC001"]
    assert params["total"] == "true"

    assert result["total_matching"] == 7
    assert result["has_more"] is True and result["next_offset"] == 3
    s = result["summary"]
    assert (s["high_urgency"], s["high_urgency_unacknowledged"], s["acknowledged"]) == (2, 1, 1)
    assert s["covers_all_matching"] is False
    assert result["incidents"][1]["acknowledged_by"] == [{"name": "Bob Jones", "at": "t"}]


async def test_list_open_incidents_clamps_limit_and_passes_filters(client, api):
    route = api.get("/incidents").mock(return_value=httpx.Response(200, json={"incidents": [], "more": False}))
    result = await tools.list_open_incidents(client, urgency="high", status="triggered", limit=500)
    params = route.calls.last.request.url.params
    assert params["limit"] == "100"
    assert params.get_list("urgencies[]") == ["high"]
    assert params.get_list("statuses[]") == ["triggered"]
    assert result["note"] == "No open incidents match these filters."


async def test_incident_context_assembles_sections(client, api):
    api.get("/incidents/42").mock(return_value=httpx.Response(200, json={"incident": incident("I42", 42)}))
    api.get("/incidents/I42/alerts").mock(
        return_value=httpx.Response(
            200,
            json={
                "alerts": [
                    {
                        "id": "A1",
                        "status": "triggered",
                        "severity": "critical",
                        "summary": "p99 latency > 2s",
                        "body": {"details": {"host": "pay-1", "blob": "x" * 5000}},
                    }
                ],
                "total": 1,
            },
        )
    )
    api.get("/incidents/I42/notes").mock(
        return_value=httpx.Response(200, json={"notes": [{"content": "rolling back", "user": {"summary": "Bob"}}]})
    )
    api.get("/incidents/I42/log_entries").mock(
        return_value=httpx.Response(
            200,
            json={
                "log_entries": [  # API returns newest first
                    {"created_at": "2026-12-01T00:05:00Z", "type": "acknowledge_log_entry", "summary": "Ack"},
                    {"created_at": "2026-12-01T00:00:00Z", "type": "trigger_log_entry", "summary": "Trig"},
                ]
            },
        )
    )
    api.get("/services/PSVC001").mock(
        return_value=httpx.Response(200, json={"service": {**service(), "description": "Card payments"}})
    )
    api.get("/oncalls").mock(
        return_value=httpx.Response(200, json={"oncalls": [oncall(user("PALICE1", "Alice Smith"), 1)], "more": False})
    )

    result = await tools.get_incident_context(client, "#42")

    assert result["incident"]["number"] == 42
    assert result["incident"]["service"]["description"] == "Card payments"
    assert result["alerts"]["items"][0]["severity"] == "critical"
    assert len(result["alerts"]["items"][0]["details"]) <= 1500  # huge payloads clipped
    assert result["notes"][0]["content"] == "rolling back"
    assert [e["event"] for e in result["timeline"]] == ["trigger", "acknowledge"]  # oldest first
    assert result["on_call_now"][0]["first_name"] == "Alice"
    assert "warnings" not in result


async def test_incident_context_partial_failure_still_returns_rest(client, api):
    api.get("/incidents/I42").mock(return_value=httpx.Response(200, json={"incident": incident("I42", 42)}))
    api.get("/incidents/I42/alerts").mock(return_value=httpx.Response(403, json={}))
    api.get("/incidents/I42/notes").mock(return_value=httpx.Response(200, json={"notes": []}))
    api.get("/incidents/I42/log_entries").mock(return_value=httpx.Response(200, json={"log_entries": []}))
    api.get("/services/PSVC001").mock(return_value=httpx.Response(200, json={"service": service()}))
    api.get("/oncalls").mock(return_value=httpx.Response(200, json={"oncalls": [], "more": False}))

    result = await tools.get_incident_context(client, "I42")

    assert "alerts" not in result
    assert result["notes"] == []
    assert any("alerts" in w for w in result["warnings"])


async def test_incident_context_unknown_incident_is_actionable(client, api):
    api.get("/incidents/999").mock(return_value=httpx.Response(404, json={"error": {"message": "Incident Not Found"}}))
    with pytest.raises(ToolInputError, match="list_open_incidents"):
        await tools.get_incident_context(client, "999")
