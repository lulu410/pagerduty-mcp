import pytest
import respx

from pagerduty_mcp.client import PagerDutyClient

BASE = "https://api.pagerduty.com"


class FakeSleep:
    """Records requested delays instead of actually sleeping."""

    def __init__(self):
        self.calls: list[float] = []

    async def __call__(self, seconds: float) -> None:
        self.calls.append(seconds)


@pytest.fixture
def sleeper():
    return FakeSleep()


@pytest.fixture
async def client(sleeper):
    c = PagerDutyClient("test-token", sleep=sleeper, max_retries=3, max_retry_wait=20)
    yield c
    await c.aclose()


@pytest.fixture
def api():
    with respx.mock(base_url=BASE, assert_all_called=False) as router:
        yield router


def user(uid, name, *, email=True, phone=True, sms_enabled=True, push=False):
    methods = []
    if email:
        methods.append({"type": "email_contact_method", "label": "Default", "address": f"{uid.lower()}@ex.com"})
    if phone:
        methods.append({"type": "phone_contact_method", "label": "Work", "address": "4155550000", "country_code": 1})
    methods.append(
        {"type": "sms_contact_method", "label": "Mobile", "address": "4155550001", "country_code": 1, "enabled": sms_enabled}
    )
    if push:
        methods.append({"type": "push_notification_contact_method", "label": "iPhone", "address": "tok"})
    return {"id": uid, "name": name, "time_zone": "UTC", "contact_methods": methods}


def oncall(u, level, schedule=None, end=None):
    return {
        "user": u,
        "escalation_level": level,
        "schedule": {"id": "S1", "summary": schedule} if schedule else None,
        "end": end,
    }


def service(sid="PSVC001", name="Payments", ep_id="PEP0001"):
    return {
        "id": sid,
        "name": name,
        "status": "active",
        "escalation_policy": {"id": ep_id, "summary": f"{name} EP"} if ep_id else None,
    }
