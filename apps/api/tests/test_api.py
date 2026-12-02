"""API behaviour: authentication, authorisation, tenant isolation, and business rules.

Weighted toward the things that would be genuinely damaging if wrong — a tenant reading another
tenant's cameras, a stream password leaking into a response, a client downgrading a
high-consequence action's tier — rather than toward coverage of happy paths.
"""

from __future__ import annotations

import pytest
from httpx import AsyncClient, Response


class TestHealth:
    async def test_liveness_is_public(self, client: AsyncClient) -> None:
        response = await client.get("/api/health")
        assert response.status_code == 200
        assert response.json()["status"] == "ok"

    async def test_readiness_reports_degraded_without_redis(self, client: AsyncClient) -> None:
        """Readiness must distinguish "up" from "able to work"."""
        response = await client.get("/api/health/ready")
        assert response.status_code == 200
        body = response.json()
        assert body["checks"]["database"]["ok"] is True
        # Redis is not running in the test environment.
        assert body["status"] == "degraded"


class TestAuth:
    async def test_login_returns_tokens_and_user(self, client: AsyncClient, seeded: dict) -> None:
        response = await client.post(
            "/api/auth/login",
            json={"email": seeded["owner_email"], "password": seeded["password"]},
        )
        assert response.status_code == 200
        body = response.json()
        assert body["accessToken"] and body["refreshToken"]
        assert body["user"]["role"] == "OWNER"
        # camelCase on the wire, so the existing frontend client works unchanged.
        assert "expiresIn" in body

    async def test_wrong_password_and_unknown_email_are_indistinguishable(
        self, client: AsyncClient, seeded: dict
    ) -> None:
        """Different messages here would let anyone enumerate registered addresses."""
        wrong = await client.post(
            "/api/auth/login",
            json={"email": seeded["owner_email"], "password": "nope"},
        )
        missing = await client.post(
            "/api/auth/login",
            json={"email": "nobody@nowhere.test", "password": "nope"},
        )
        assert wrong.status_code == missing.status_code == 401
        assert wrong.json()["detail"] == missing.json()["detail"]

    async def test_me_requires_a_token(self, client: AsyncClient) -> None:
        assert (await client.get("/api/auth/me")).status_code == 401

    async def test_garbage_token_rejected(self, client: AsyncClient) -> None:
        response = await client.get("/api/auth/me", headers={"Authorization": "Bearer not-a-jwt"})
        assert response.status_code == 401

    async def test_refresh_rotates_and_invalidates_the_old_token(
        self, client: AsyncClient, seeded: dict, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Single-use refresh tokens are what make theft detectable."""
        # An instant replay would otherwise fall in the benign-race grace window.
        from app.config import get_settings

        monkeypatch.setattr(get_settings(), "REFRESH_REUSE_GRACE_SECONDS", 0)
        login = await client.post(
            "/api/auth/login",
            json={"email": seeded["owner_email"], "password": seeded["password"]},
        )
        first = login.json()["refreshToken"]

        rotated = await client.post("/api/auth/refresh", json={"refreshToken": first})
        assert rotated.status_code == 200
        assert rotated.json()["refreshToken"] != first

        reused = await client.post("/api/auth/refresh", json={"refreshToken": first})
        assert reused.status_code == 401

    async def test_logout_revokes(self, client: AsyncClient, seeded: dict) -> None:
        login = await client.post(
            "/api/auth/login",
            json={"email": seeded["owner_email"], "password": seeded["password"]},
        )
        token = login.json()["refreshToken"]

        assert (
            await client.post("/api/auth/logout", json={"refreshToken": token})
        ).status_code == 200
        assert (
            await client.post("/api/auth/refresh", json={"refreshToken": token})
        ).status_code == 401


class TestCatalog:
    async def test_lists_presets_and_actions(self, client: AsyncClient, seeded: dict, auth) -> None:
        headers = await auth(seeded["member_email"])
        response = await client.get("/api/catalog", headers=headers)
        assert response.status_code == 200

        body = response.json()
        preset_ids = {p["id"] for p in body["presets"]}
        assert preset_ids == {"person_in_zone", "loitering", "fall_detected"}

        actions = {a["type"]: a for a in body["actions"]}
        assert actions["EMAIL"]["available"] is True
        assert actions["RELAY"]["available"] is True
        assert actions["VOICE"]["available"] is True

    async def test_config_schema_drives_the_form(
        self, client: AsyncClient, seeded: dict, auth
    ) -> None:
        """A preset with no renderable schema would ship a blank config step."""
        headers = await auth(seeded["member_email"])
        body = (await client.get("/api/catalog/presets", headers=headers)).json()

        loitering = next(p for p in body["presets"] if p["id"] == "loitering")
        properties = loitering["configJsonSchema"]["properties"]
        assert "dwellSeconds" in properties
        # Pre-filled values must use the same spelling as the schema, or every field looks
        # untouched in the UI.
        assert set(loitering["defaultConfig"]) <= set(properties)

    async def test_requires_auth(self, client: AsyncClient) -> None:
        assert (await client.get("/api/catalog")).status_code == 401


class TestSources:
    async def test_never_returns_the_stream_password(
        self, client: AsyncClient, seeded: dict, auth
    ) -> None:
        """The single most important response assertion in the suite."""
        headers = await auth(seeded["owner_email"])
        response = await client.get("/api/sources", headers=headers)
        assert response.status_code == 200

        raw = response.text
        assert "secret" not in raw, "stream credentials leaked into the response"
        assert "encryptedUrl" not in raw
        assert "10.0.0.64" in raw, "the redacted host should still be shown"

    async def test_member_cannot_create(self, client: AsyncClient, seeded: dict, auth) -> None:
        headers = await auth(seeded["member_email"])
        response = await client.post(
            "/api/sources",
            headers=headers,
            json={"name": "New", "streamUrl": "rtsp://10.0.0.9:554/s"},
        )
        assert response.status_code == 403

    async def test_owner_can_create(self, client: AsyncClient, seeded: dict, auth) -> None:
        headers = await auth(seeded["owner_email"])
        response = await client.post(
            "/api/sources",
            headers=headers,
            json={
                "name": "Loading Bay",
                "streamUrl": "rtsp://admin:hunter2@10.0.0.70:554/s",
                "location": "Rear",
            },
        )
        assert response.status_code == 201
        body = response.json()
        assert body["name"] == "Loading Bay"
        assert "hunter2" not in response.text
        assert body["status"] == "PENDING"

    @pytest.mark.parametrize(
        "bad_url",
        [
            "file:///etc/passwd",
            "http://169.254.169.254/latest/meta-data/",
            "https://example.com/stream",
            "rtsp://",
        ],
    )
    async def test_rejects_non_rtsp_urls(
        self, client: AsyncClient, seeded: dict, auth, bad_url: str
    ) -> None:
        """Scheme allow-listing is an SSRF control, not cosmetic validation."""
        headers = await auth(seeded["owner_email"])
        response = await client.post(
            "/api/sources", headers=headers, json={"name": "x", "streamUrl": bad_url}
        )
        assert response.status_code == 422

    async def test_tenant_isolation(self, client: AsyncClient, seeded: dict, auth) -> None:
        """Another tenant's camera must be indistinguishable from one that does not exist."""
        headers = await auth(seeded["intruder_email"])

        listed = await client.get("/api/sources", headers=headers)
        assert listed.status_code == 200
        assert listed.json() == {"items": [], "nextCursor": None}

        fetched = await client.get(f"/api/sources/{seeded['source_id']}", headers=headers)
        assert fetched.status_code == 404

    async def test_camera_limit_enforced(self, client: AsyncClient, seeded: dict, auth) -> None:
        headers = await auth(seeded["owner_email"])
        # The org allows 5 and one already exists.
        for index in range(4):
            created = await client.post(
                "/api/sources",
                headers=headers,
                json={"name": f"Cam {index}", "streamUrl": f"rtsp://10.0.0.{index}/s"},
            )
            assert created.status_code == 201

        over = await client.post(
            "/api/sources",
            headers=headers,
            json={"name": "One too many", "streamUrl": "rtsp://10.0.0.99/s"},
        )
        assert over.status_code == 403
        assert "limit" in over.json()["detail"].lower()


class TestZones:
    async def test_rejects_degenerate_polygon(
        self, client: AsyncClient, seeded: dict, auth
    ) -> None:
        """A hairline sliver matches nothing and is always a drawing mistake."""
        headers = await auth(seeded["owner_email"])
        response = await client.post(
            f"/api/sources/{seeded['source_id']}/zones",
            headers=headers,
            json={
                "name": "Sliver",
                "polygon": [
                    {"x": 0.5, "y": 0.5},
                    {"x": 0.501, "y": 0.5},
                    {"x": 0.5, "y": 0.501},
                ],
            },
        )
        assert response.status_code == 422

    async def test_requires_three_points(self, client: AsyncClient, seeded: dict, auth) -> None:
        headers = await auth(seeded["owner_email"])
        response = await client.post(
            f"/api/sources/{seeded['source_id']}/zones",
            headers=headers,
            json={"name": "Line", "polygon": [{"x": 0.1, "y": 0.1}, {"x": 0.9, "y": 0.9}]},
        )
        assert response.status_code == 422

    async def test_create_and_delete(self, client: AsyncClient, seeded: dict, auth) -> None:
        headers = await auth(seeded["owner_email"])
        created = await client.post(
            f"/api/sources/{seeded['source_id']}/zones",
            headers=headers,
            json={
                "name": "Loading area",
                "polygon": [
                    {"x": 0.1, "y": 0.1},
                    {"x": 0.9, "y": 0.1},
                    {"x": 0.9, "y": 0.9},
                ],
            },
        )
        assert created.status_code == 201
        zone_id = created.json()["id"]

        deleted = await client.delete(
            f"/api/sources/{seeded['source_id']}/zones/{zone_id}", headers=headers
        )
        assert deleted.status_code == 200


class TestTriggers:
    async def _create(self, client: AsyncClient, headers: dict, **overrides) -> Response:
        payload = {
            "sourceId": overrides.pop("source_id"),
            "name": "After-hours intrusion",
            "presetId": "person_in_zone",
            "zoneIds": [],
            **overrides,
        }
        return await client.post("/api/triggers", headers=headers, json=payload)

    async def test_create_adopts_preset_defaults(
        self, client: AsyncClient, seeded: dict, auth
    ) -> None:
        """A fall detector and an intrusion rule want very different bars."""
        headers = await auth(seeded["owner_email"])
        response = await self._create(client, headers, source_id=seeded["source_id"])
        assert response.status_code == 201

        body = response.json()
        assert body["confidenceThreshold"] == 0.6
        assert body["cooldownSeconds"] == 180
        # Config is stored complete, so a later default change cannot alter this trigger.
        assert body["config"]["minZoneOverlap"] == 0.2

    async def test_fall_detection_gets_recall_biased_defaults(
        self, client: AsyncClient, seeded: dict, auth
    ) -> None:
        headers = await auth(seeded["owner_email"])
        response = await self._create(
            client,
            headers,
            source_id=seeded["source_id"],
            presetId="fall_detected",
            name="Person down",
        )
        assert response.status_code == 201
        assert response.json()["confidenceThreshold"] == 0.45

    async def test_loitering_requires_a_zone(self, client: AsyncClient, seeded: dict, auth) -> None:
        """Saved without a zone it becomes a whole-frame rule that fires constantly."""
        headers = await auth(seeded["owner_email"])
        response = await self._create(
            client,
            headers,
            source_id=seeded["source_id"],
            presetId="loitering",
            name="Lingering",
        )
        assert response.status_code == 400
        assert "zone" in response.json()["detail"].lower()

    async def test_loitering_accepts_a_zone(self, client: AsyncClient, seeded: dict, auth) -> None:
        headers = await auth(seeded["owner_email"])
        response = await self._create(
            client,
            headers,
            source_id=seeded["source_id"],
            presetId="loitering",
            name="Lingering",
            zoneIds=[seeded["zone_id"]],
        )
        assert response.status_code == 201

    async def test_rejects_unknown_preset(self, client: AsyncClient, seeded: dict, auth) -> None:
        headers = await auth(seeded["owner_email"])
        response = await self._create(
            client, headers, source_id=seeded["source_id"], presetId="does_not_exist"
        )
        assert response.status_code == 400

    async def test_rejects_invalid_config_with_field_errors(
        self, client: AsyncClient, seeded: dict, auth
    ) -> None:
        """The web form maps these onto individual inputs."""
        headers = await auth(seeded["owner_email"])
        response = await self._create(
            client,
            headers,
            source_id=seeded["source_id"],
            config={"minZoneOverlap": 5.0},
        )
        assert response.status_code == 422
        detail = response.json()["detail"]
        assert detail["errors"], detail

    async def test_rejects_zone_from_another_camera(
        self, client: AsyncClient, seeded: dict, auth
    ) -> None:
        headers = await auth(seeded["owner_email"])
        other = await client.post(
            "/api/sources",
            headers=headers,
            json={"name": "Second", "streamUrl": "rtsp://10.0.0.80/s"},
        )
        response = await self._create(
            client,
            headers,
            source_id=other.json()["id"],
            zoneIds=[seeded["zone_id"]],
        )
        assert response.status_code == 400

    async def test_cannot_attach_to_another_tenants_camera(
        self, client: AsyncClient, seeded: dict, auth
    ) -> None:
        headers = await auth(seeded["intruder_email"])
        response = await self._create(client, headers, source_id=seeded["source_id"])
        assert response.status_code == 404

    async def test_schedule_round_trips_and_can_be_cleared(
        self, client: AsyncClient, seeded: dict, auth
    ) -> None:
        """Clearing requires distinguishing "absent" from "null" in the payload."""
        headers = await auth(seeded["owner_email"])
        created = await self._create(
            client,
            headers,
            source_id=seeded["source_id"],
            schedule={"tz": "UTC", "ranges": [{"from": "22:00", "to": "06:00"}]},
        )
        trigger_id = created.json()["id"]
        assert created.json()["schedule"]["ranges"][0]["from"] == "22:00"

        cleared = await client.patch(
            f"/api/triggers/{trigger_id}", headers=headers, json={"schedule": None}
        )
        assert cleared.status_code == 200
        assert cleared.json()["schedule"] is None


class TestTriggerActions:
    @pytest.fixture
    async def trigger_id(self, client: AsyncClient, seeded: dict, auth) -> str:
        headers = await auth(seeded["owner_email"])
        created = await client.post(
            "/api/triggers",
            headers=headers,
            json={
                "sourceId": seeded["source_id"],
                "name": "Intrusion",
                "presetId": "person_in_zone",
                "zoneIds": [],
            },
        )
        return created.json()["id"]

    async def test_client_cannot_set_the_tier(
        self, client: AsyncClient, seeded: dict, auth, trigger_id: str
    ) -> None:
        """A client must not be able to downgrade a lock action and skip confirmation.

        The request schema forbids unknown fields, so an attempt is rejected outright rather
        than silently ignored — which is the stronger of the two behaviours.
        """
        headers = await auth(seeded["owner_email"])
        response = await client.post(
            f"/api/triggers/{trigger_id}/actions",
            headers=headers,
            json={
                "type": "EMAIL",
                "config": {"recipients": ["a@example.com"]},
                # A hostile client attempting to set its own tier.
                "tier": "HIGH_CONSEQUENCE",
            },
        )
        assert response.status_code == 422

    async def test_tier_is_taken_from_the_handler(
        self, client: AsyncClient, seeded: dict, auth, trigger_id: str
    ) -> None:
        headers = await auth(seeded["owner_email"])
        response = await client.post(
            f"/api/triggers/{trigger_id}/actions",
            headers=headers,
            json={"type": "EMAIL", "config": {"recipients": ["a@example.com"]}},
        )
        assert response.status_code == 201
        assert response.json()["tier"] == "NOTIFY"

    async def test_rejects_action_whose_flag_is_off(
        self, client: AsyncClient, seeded: dict, auth, trigger_id: str
    ) -> None:
        headers = await auth(seeded["owner_email"])
        response = await client.post(
            f"/api/triggers/{trigger_id}/actions",
            headers=headers,
            json={"type": "VOICE", "config": {}},
        )
        assert response.status_code == 400
        assert "not enabled" in response.json()["detail"]

    async def test_rejects_invalid_recipient(
        self, client: AsyncClient, seeded: dict, auth, trigger_id: str
    ) -> None:
        headers = await auth(seeded["owner_email"])
        response = await client.post(
            f"/api/triggers/{trigger_id}/actions",
            headers=headers,
            json={"type": "SMS", "config": {"recipients": ["0801234567"]}},
        )
        assert response.status_code == 422

    async def test_sms_cannot_carry_a_clip(
        self, client: AsyncClient, seeded: dict, auth, trigger_id: str
    ) -> None:
        headers = await auth(seeded["owner_email"])
        response = await client.post(
            f"/api/triggers/{trigger_id}/actions",
            headers=headers,
            json={
                "type": "SMS",
                "config": {"recipients": ["+2348012345678"]},
                "includeClip": True,
                "includeThumbnail": False,
            },
        )
        assert response.status_code == 400

    async def test_positions_increment(
        self, client: AsyncClient, seeded: dict, auth, trigger_id: str
    ) -> None:
        """Position decides escalation order, so collisions would scramble the chain."""
        headers = await auth(seeded["owner_email"])
        first = await client.post(
            f"/api/triggers/{trigger_id}/actions",
            headers=headers,
            json={"type": "EMAIL", "config": {"recipients": ["a@example.com"]}},
        )
        second = await client.post(
            f"/api/triggers/{trigger_id}/actions",
            headers=headers,
            json={
                "type": "SMS",
                "config": {"recipients": ["+2348012345678"]},
                "includeThumbnail": False,
            },
        )
        assert first.json()["position"] == 0
        assert second.json()["position"] == 1


class TestEvents:
    async def test_empty_feed(self, client: AsyncClient, seeded: dict, auth) -> None:
        headers = await auth(seeded["member_email"])
        response = await client.get("/api/events", headers=headers)
        assert response.status_code == 200
        assert response.json() == {"items": [], "nextCursor": None}

    async def test_stats_on_empty_data(self, client: AsyncClient, seeded: dict, auth) -> None:
        headers = await auth(seeded["member_email"])
        response = await client.get("/api/events/stats?days=7", headers=headers)
        assert response.status_code == 200
        body = response.json()
        assert body["total"] == 0
        # No events means precision is unknown, not 100%.
        assert body["precisionEstimate"] is None

    async def test_unknown_event_is_404(self, client: AsyncClient, seeded: dict, auth) -> None:
        headers = await auth(seeded["member_email"])
        response = await client.get("/api/events/evt_nonexistent", headers=headers)
        assert response.status_code == 404


class TestAdminBindings:
    async def test_tenant_owner_cannot_reach_model_bindings(
        self, client: AsyncClient, seeded: dict, auth
    ) -> None:
        """Platform capability is deliberately not a higher tenant role."""
        headers = await auth(seeded["owner_email"])
        response = await client.get("/api/admin/model-bindings", headers=headers)
        assert response.status_code == 403

    async def test_platform_admin_can(self, client: AsyncClient, seeded: dict, auth) -> None:
        headers = await auth(seeded["staff_email"])
        response = await client.get("/api/admin/model-bindings", headers=headers)
        assert response.status_code == 200

    async def test_resolved_flags_unbound_presets(
        self, client: AsyncClient, seeded: dict, auth
    ) -> None:
        """An unbound preset cannot run; the symptom would otherwise be silence."""
        headers = await auth(seeded["staff_email"])
        response = await client.get("/api/admin/model-bindings/resolved", headers=headers)
        assert response.status_code == 200

        rows = response.json()
        assert len(rows) == 3
        assert all(row["healthy"] is False for row in rows)
        assert all(row["source"] == "UNBOUND" for row in rows)

    async def test_create_then_activate_binding(
        self, client: AsyncClient, seeded: dict, auth
    ) -> None:
        headers = await auth(seeded["staff_email"])
        created = await client.post(
            "/api/admin/model-bindings",
            headers=headers,
            json={
                "capability": "VISION_LANGUAGE",
                "provider": "VLM_ANTHROPIC",
                "modelRef": "general-model",
                "activate": True,
            },
        )
        assert created.status_code == 201
        assert created.json()["version"] == 1
        assert created.json()["scope"] == "CAPABILITY_DEFAULT"

        resolved = await client.get("/api/admin/model-bindings/resolved", headers=headers)
        vlm_rows = [r for r in resolved.json() if r["capability"] == "VISION_LANGUAGE"]
        assert vlm_rows and all(r["source"] == "DEFAULT" for r in vlm_rows)

    async def test_activating_a_new_version_deactivates_the_old(
        self, client: AsyncClient, seeded: dict, auth
    ) -> None:
        """Exactly one active binding per (preset, capability)."""
        headers = await auth(seeded["staff_email"])
        payload = {
            "capability": "OBJECT_DETECTION",
            "provider": "INTERNAL_YOLO",
            "modelRef": "yolo11n.pt",
            "activate": True,
        }
        first = await client.post("/api/admin/model-bindings", headers=headers, json=payload)
        second = await client.post(
            "/api/admin/model-bindings",
            headers=headers,
            json={**payload, "modelRef": "yolo11s.pt"},
        )
        assert second.json()["version"] == 2

        listed = (await client.get("/api/admin/model-bindings", headers=headers)).json()
        active = [b for b in listed if b["isActive"]]
        assert len(active) == 1
        assert active[0]["modelRef"] == "yolo11s.pt"
        assert first.json()["id"] != active[0]["id"]

    async def test_preset_override_beats_default(
        self, client: AsyncClient, seeded: dict, auth
    ) -> None:
        """Lets an admin promote a fine-tuned checkpoint for one preset only."""
        headers = await auth(seeded["staff_email"])
        await client.post(
            "/api/admin/model-bindings",
            headers=headers,
            json={
                "capability": "VISION_LANGUAGE",
                "provider": "VLM_ANTHROPIC",
                "modelRef": "general-model",
                "activate": True,
            },
        )
        await client.post(
            "/api/admin/model-bindings",
            headers=headers,
            json={
                "capability": "VISION_LANGUAGE",
                "provider": "VLM_ANTHROPIC",
                "modelRef": "fall-tuned",
                "presetId": "fall_detected",
                "activate": True,
            },
        )

        rows = {
            r["presetId"]: r
            for r in (
                await client.get("/api/admin/model-bindings/resolved", headers=headers)
            ).json()
        }
        assert rows["fall_detected"]["modelRef"] == "fall-tuned"
        assert rows["fall_detected"]["source"] == "PRESET_OVERRIDE"
        assert rows["person_in_zone"]["modelRef"] == "general-model"
        assert rows["person_in_zone"]["source"] == "DEFAULT"

    async def test_rejects_unknown_preset(self, client: AsyncClient, seeded: dict, auth) -> None:
        headers = await auth(seeded["staff_email"])
        response = await client.post(
            "/api/admin/model-bindings",
            headers=headers,
            json={
                "capability": "VISION_LANGUAGE",
                "provider": "VLM_ANTHROPIC",
                "modelRef": "x",
                "presetId": "not_a_preset",
            },
        )
        assert response.status_code == 400


class TestDeliveries:
    async def test_list_requires_auth(self, client: AsyncClient) -> None:
        assert (await client.get("/api/deliveries")).status_code == 401

    async def test_ack_is_public(self, client: AsyncClient, seeded: dict) -> None:
        """The link is opened from an email on a phone that may have no session."""
        response = await client.post("/api/deliveries/dlv_unknown/ack")
        # Unauthenticated reaches the handler; the unknown id simply does not match.
        assert response.status_code == 200
        assert response.json()["ok"] is False
