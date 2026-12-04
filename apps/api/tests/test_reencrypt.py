"""The credential re-encryption job: report-only, --apply, and rows that cannot be decrypted."""

from __future__ import annotations

import pytest
import sqlalchemy as sa
from visionpilot_core import crypto
from visionpilot_core.crypto import decrypt_secret, encrypt_secret

from app.models import CameraSource, User
from app.reencrypt import encrypted_columns, format_report, run

OLD_KEY = "00112233445566778899aabbccddeeff00112233445566778899aabbccddeeff"
NEW_KEY = "ff" * 32


@pytest.fixture(autouse=True)
def _keyring():  # noqa: ANN202
    yield
    crypto.configure_keyring(crypto.DEFAULT_KEY_ID, {})


async def _totp_values(session_factory) -> dict[str, str | None]:  # noqa: ANN001
    async with session_factory() as session:
        rows = (await session.execute(sa.select(User.email, User.totp_secret_encrypted))).all()
    return {email: value for email, value in rows}


async def _camera_urls(session_factory) -> list[str]:  # noqa: ANN001
    async with session_factory() as session:
        return list((await session.execute(sa.select(CameraSource.encrypted_url))).scalars())


async def _seed_rows(session_factory, seeded) -> tuple[str, str]:  # noqa: ANN001
    """Owner on retired key k1, member untagged (legacy rows are under the current key)."""
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    iv = b"\x02" * 12
    legacy = f"{iv.hex()}:{AESGCM(bytes.fromhex(NEW_KEY)).encrypt(iv, b'legacy', None).hex()}"
    k1 = encrypt_secret("owner-secret", OLD_KEY)
    async with session_factory() as session:
        await session.execute(
            sa.update(User)
            .where(User.email == seeded["owner_email"])
            .values(totp_secret_encrypted=k1)
        )
        await session.execute(
            sa.update(User)
            .where(User.email == seeded["member_email"])
            .values(totp_secret_encrypted=legacy)
        )
        await session.commit()
    return k1, legacy


def test_columns_are_discovered_from_the_models() -> None:
    found = {(m.__tablename__, name) for m, name in encrypted_columns()}  # type: ignore[attr-defined]
    assert ("users", "totp_secret_encrypted") in found
    assert ("camera_sources", "encrypted_url") in found


class TestReencrypt:
    async def test_report_only_changes_nothing(self, session_factory, seeded) -> None:  # noqa: ANN001
        k1, legacy = await _seed_rows(session_factory, seeded)
        crypto.configure_keyring("k2", {"k1": OLD_KEY})
        before = await _totp_values(session_factory)
        async with session_factory() as session:
            reports = await run(session, apply=False, key_hex=NEW_KEY)
        assert await _totp_values(session_factory) == before
        users = next(r for r in reports if r.column == "totp_secret_encrypted")
        assert users.rewritten == 0
        assert users.remaining == {"k1": 1, "legacy": 1}
        assert "need re-encryption" in format_report(reports, apply=False)
        assert "--apply" in format_report(reports, apply=False)

    async def test_apply_rewrites_rows_across_key_ids(self, session_factory, seeded) -> None:  # noqa: ANN001
        await _seed_rows(session_factory, seeded)
        crypto.configure_keyring("k2", {"k1": OLD_KEY})
        async with session_factory() as session:
            reports = await run(session, apply=True, key_hex=NEW_KEY)
        users = next(r for r in reports if r.column == "totp_secret_encrypted")
        assert users.rewritten == 2 and users.failed == 0 and not users.remaining
        values = await _totp_values(session_factory)
        assert crypto.key_id_of(values[seeded["owner_email"]] or "") == "k2"
        assert decrypt_secret(values[seeded["owner_email"]] or "", NEW_KEY) == "owner-secret"
        assert decrypt_secret(values[seeded["member_email"]] or "", NEW_KEY) == "legacy"
        # Rows without a value (NULL) are skipped, not counted as work.
        assert any(v is None for v in values.values())

    async def test_second_run_is_a_noop(self, session_factory, seeded) -> None:  # noqa: ANN001
        await _seed_rows(session_factory, seeded)
        crypto.configure_keyring("k2", {"k1": OLD_KEY})
        async with session_factory() as session:
            await run(session, apply=True, key_hex=NEW_KEY)
        settled = await _totp_values(session_factory)
        async with session_factory() as session:
            reports = await run(session, apply=True, key_hex=NEW_KEY)
        assert await _totp_values(session_factory) == settled
        assert all(r.rewritten == 0 for r in reports)
        assert "Retired keys can be removed" in format_report(reports, apply=True).splitlines()[-1]

    async def test_row_that_cannot_be_decrypted_is_left_untouched(
        self,
        session_factory,
        seeded,  # noqa: ANN001
    ) -> None:
        k1, _ = await _seed_rows(session_factory, seeded)
        # k1 is not in the keyring: the owner's row is unreadable, the legacy row still works
        # only because the legacy form uses the key passed in, so make that one the active key.
        crypto.configure_keyring("k2", {})
        async with session_factory() as session:
            await session.execute(
                sa.update(User)
                .where(User.email == seeded["member_email"])
                .values(totp_secret_encrypted=encrypt_secret("fine", NEW_KEY))
            )
            await session.commit()
        crypto.configure_keyring("k3", {"k2": NEW_KEY})
        async with session_factory() as session:
            reports = await run(session, apply=True, key_hex="ee" * 32)
        users = next(r for r in reports if r.column == "totp_secret_encrypted")
        # Owner row (k1, not in keyring) failed; member row (k2, retired) was rewritten.
        assert users.failed == 1 and users.rewritten == 1
        assert users.remaining == {"k1": 1}
        values = await _totp_values(session_factory)
        assert values[seeded["owner_email"]] == k1
        assert crypto.key_id_of(values[seeded["member_email"]] or "") == "k3"
        assert "Do not remove a retired key yet" in format_report(reports, apply=True)


class TestConcurrentWrite:
    async def test_row_changed_between_read_and_write_is_skipped(
        self, session_factory, seeded
    ) -> None:  # noqa: ANN001
        await _seed_rows(session_factory, seeded)
        crypto.configure_keyring("k2", {"k1": OLD_KEY})
        racing = encrypt_secret("rotated-meanwhile", OLD_KEY)

        async with session_factory() as session:
            real_execute = session.execute
            raced: list[bool] = []

            async def execute(stmt, *args, **kwargs):  # noqa: ANN001, ANN002, ANN003, ANN202
                # A rotation lands after the job read its batch, before its first write.
                if getattr(stmt, "is_update", False) and stmt.table.name == "users" and not raced:
                    raced.append(True)
                    async with session_factory() as other:
                        await other.execute(
                            sa.update(User)
                            .where(User.email == seeded["owner_email"])
                            .values(totp_secret_encrypted=racing)
                        )
                        await other.commit()
                return await real_execute(stmt, *args, **kwargs)

            session.execute = execute  # type: ignore[method-assign]
            reports = await run(session, apply=True, key_hex=NEW_KEY)
        users = next(r for r in reports if r.column == "totp_secret_encrypted")
        assert users.skipped == 1 and users.rewritten == 1
        assert users.remaining == {"k1": 1}
        assert (await _totp_values(session_factory))[seeded["owner_email"]] == racing
        assert "1 row(s) still need re-encryption" in format_report(reports, apply=True)
