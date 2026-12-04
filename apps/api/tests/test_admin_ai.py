"""Admin AI view, per-org disable and monthly spend cap (X-15, FEAT-008)."""

from __future__ import annotations

import sqlalchemy as sa
from test_admin_security import _audit, _flags, _make_user
from test_eval_and_detectors import FLAGS as EVAL_FLAGS
from test_eval_and_detectors import make_detector, make_set
from test_incidents_alarm import FLAGS as INCIDENT_FLAGS
from test_incidents_alarm import make_incident, seed_event
from test_nl_and_search import SEARCH_FLAGS, index, make_events
from test_notifications import set_flags
from visionpilot_core.enums import FeedbackVerdict, PlatformRole

from app.config import get_settings
from app.models import CustomDetector, Feedback, ModelCost, Organization, User

VIEW = "feature.admin_activity_views"


async def _seed_activity(session_factory, seeded) -> None:  # noqa: ANN001
    ids = await make_events(session_factory, seeded["org_id"], seeded["source_id"], ["a", "b"])
    async with session_factory() as session:
        uid = (
            await session.execute(sa.select(User.id).where(User.email == seeded["owner_email"]))
        ).scalar_one()
        session.add(Feedback(event_id=ids[0], user_id=uid, verdict=FeedbackVerdict.FALSE_POSITIVE))
        session.add(
            CustomDetector(org_id=seeded["org_id"], name="d", prompt="p", status="published")
        )
        session.add(CustomDetector(org_id=seeded["other_org_id"], name="x", prompt="p"))
        session.add(ModelCost(org_id=seeded["org_id"], kind="vlm", calls=2, cost_micros=700))
        await session.commit()


class TestAdminAi:
    async def test_flag_and_authorisation(self, client, seeded, auth, session_factory) -> None:  # noqa: ANN001
        staff = await auth(seeded["staff_email"])
        assert (await client.get("/api/admin/ai/orgs", headers=staff)).status_code == 404
        await _flags(client, session_factory, [VIEW])
        assert (await client.get("/api/admin/ai/orgs", headers=staff)).status_code == 200
        for email in (seeded["owner_email"], seeded["member_email"]):
            headers = await auth(email)
            assert (await client.get("/api/admin/ai/orgs", headers=headers)).status_code == 403
        await _make_user(
            session_factory, seeded["org_id"], "support@demo.test", PlatformRole.SUPPORT
        )
        support = await auth("support@demo.test")
        assert (await client.get("/api/admin/ai/orgs", headers=support)).status_code == 200
        body = {"reason": "abuse report"}
        for path in ("disable", "enable"):
            url = f"/api/admin/ai/orgs/{seeded['org_id']}/{path}"
            assert (await client.post(url, headers=support, json=body)).status_code == 403

    async def test_rows_counts_isolation_and_pagination(
        self, client, seeded, auth, session_factory
    ) -> None:  # noqa: ANN001
        await _flags(client, session_factory, [VIEW])
        await _seed_activity(session_factory, seeded)
        staff = await auth(seeded["staff_email"])
        page = await client.get("/api/admin/ai/orgs?limit=1", headers=staff)
        assert page.json()["nextCursor"]
        nxt = await client.get(
            f"/api/admin/ai/orgs?limit=1&cursor={page.json()['nextCursor']}", headers=staff
        )
        assert nxt.json()["items"][0]["orgId"] != page.json()["items"][0]["orgId"]
        rows = {
            r["orgId"]: r
            for r in (await client.get("/api/admin/ai/orgs", headers=staff)).json()["items"]
        }
        mine, other = rows[seeded["org_id"]], rows[seeded["other_org_id"]]
        assert (mine["feedbackCount"], mine["detectors"], mine["publishedDetectors"]) == (1, 1, 1)
        assert mine["modelCostMicros"] == 700 and mine["spendMicros"] == 700
        assert (other["feedbackCount"], other["detectors"], other["modelCostMicros"]) == (0, 1, 0)
        found = await client.get("/api/admin/ai/orgs?q=oth", headers=staff)
        assert [r["orgId"] for r in found.json()["items"]] == [seeded["other_org_id"]]
        assert "prompt" not in (await client.get("/api/admin/ai/orgs", headers=staff)).text

    async def test_cap_and_disable_are_audited_and_validated(
        self, client, seeded, auth, session_factory
    ) -> None:  # noqa: ANN001
        await _flags(client, session_factory, [VIEW])
        staff = await auth(seeded["staff_email"])
        org = seeded["org_id"]
        cap = f"/api/admin/ai/orgs/{org}/spend-cap"
        bad = await client.put(cap, headers=staff, json={"spendCapMicros": -1, "reason": "why"})
        assert bad.status_code == 422
        no_reason = await client.put(cap, headers=staff, json={"spendCapMicros": 5})
        assert no_reason.status_code == 422
        ok = await client.put(cap, headers=staff, json={"spendCapMicros": 500, "reason": "budget"})
        assert ok.json()["spendCapMicros"] == 500
        missing = await client.put(
            "/api/admin/ai/orgs/org_nope/spend-cap",
            headers=staff,
            json={"spendCapMicros": 5, "reason": "budget"},
        )
        assert missing.status_code == 404
        off = await client.post(
            f"/api/admin/ai/orgs/{org}/disable", headers=staff, json={"reason": "abuse"}
        )
        assert off.json()["aiDisabled"] is True
        capped = await client.get("/api/admin/ai/orgs?capped=true&disabled=true", headers=staff)
        assert [r["orgId"] for r in capped.json()["items"]] == [org]
        rows = await _audit(session_factory, "ai.spend_cap_changed")
        assert rows[0].org_id == org and rows[0].metadata_json["new"] == {"spendCapMicros": 500}
        assert rows[0].metadata_json["reason"] == "budget"
        disabled = await _audit(session_factory, "ai.disabled")
        assert disabled[0].metadata_json["old"] == {"aiDisabled": False}

    async def test_disable_blocks_ai_entry_points_for_that_org_only(
        self, client, seeded, auth, session_factory
    ) -> None:  # noqa: ANN001
        await _flags(client, session_factory, [VIEW])
        await set_flags(client, session_factory, [*SEARCH_FLAGS, "feature.nl_triggers"])
        await make_events(session_factory, seeded["org_id"], seeded["source_id"], ["red car"])
        staff = await auth(seeded["staff_email"])
        owner = await auth(seeded["owner_email"])
        intruder = await auth(seeded["intruder_email"])
        assert (await client.get("/api/search/events?q=car", headers=owner)).status_code == 200
        await client.post(
            f"/api/admin/ai/orgs/{seeded['org_id']}/disable",
            headers=staff,
            json={"reason": "abuse"},
        )
        assert (await client.get("/api/search/events?q=car", headers=owner)).status_code == 403
        draft = await client.post("/api/nl/drafts", headers=owner, json={"text": "watch gate"})
        assert draft.status_code == 403
        assert await index(session_factory, seeded["org_id"]) == 0
        assert (await client.get("/api/search/events?q=car", headers=intruder)).status_code == 200
        await client.post(
            f"/api/admin/ai/orgs/{seeded['org_id']}/enable",
            headers=staff,
            json={"reason": "resolved"},
        )
        assert (await client.get("/api/search/events?q=car", headers=owner)).status_code == 200
        assert await _audit(session_factory, "ai.enabled")

    async def test_spend_cap_blocks_when_reached(
        self, client, seeded, auth, session_factory, monkeypatch
    ) -> None:  # noqa: ANN001
        await _flags(client, session_factory, [VIEW])
        await set_flags(client, session_factory, SEARCH_FLAGS)
        monkeypatch.setattr(get_settings(), "EMBEDDING_COST_MICROS", 100)
        await make_events(session_factory, seeded["org_id"], seeded["source_id"], ["a", "b", "c"])
        async with session_factory() as session:
            org = await session.get(Organization, seeded["org_id"])
            org.ai_spend_cap_micros = 250
            await session.commit()
        assert await index(session_factory, seeded["org_id"]) == 3
        staff = await auth(seeded["staff_email"])
        row = next(
            r
            for r in (await client.get("/api/admin/ai/orgs", headers=staff)).json()["items"]
            if r["orgId"] == seeded["org_id"]
        )
        assert row["embeddings"] == 3 and row["embeddingCostMicros"] == 300
        assert row["overCap"] is True
        owner = await auth(seeded["owner_email"])
        blocked = await client.get("/api/search/events?q=a", headers=owner)
        assert blocked.status_code == 403 and "spend cap" in blocked.json()["detail"]
        await make_events(session_factory, seeded["org_id"], seeded["source_id"], ["d"])
        assert await index(session_factory, seeded["org_id"]) == 0


class TestDetectorAndSummaryControls:
    async def test_disabled_org_blocked_on_detector_validation_and_summary(
        self, client, seeded, auth, session_factory
    ) -> None:  # noqa: ANN001
        await set_flags(client, session_factory, [*EVAL_FLAGS, *INCIDENT_FLAGS])
        owner = await auth(seeded["owner_email"])
        set_id = await make_set(client, owner)
        did = await make_detector(client, owner)
        ev = await seed_event(session_factory, seeded["org_id"], seeded["source_id"])
        iid = await make_incident(client, owner, [ev])
        validate = f"/api/detectors/{did}/validate"
        summary = f"/api/incidents/{iid}/summary"
        for cap in (None, 0):
            async with session_factory() as session:
                org = await session.get(Organization, seeded["org_id"])
                org.ai_disabled = cap is None
                org.ai_spend_cap_micros = cap
                await session.commit()
            r = await client.post(validate, headers=owner, json={"evalSetId": set_id})
            assert r.status_code == 403, r.text
            assert (await client.post(summary, headers=owner)).status_code == 403
        async with session_factory() as session:
            org = await session.get(Organization, seeded["org_id"])
            org.ai_spend_cap_micros = None
            await session.commit()
        r = await client.post(validate, headers=owner, json={"evalSetId": set_id})
        assert r.status_code in (200, 201), r.text
        assert (await client.post(summary, headers=owner)).status_code == 200
