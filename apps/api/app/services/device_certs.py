"""Per-device client certificates for the self-hosted broker.

The API signs a certificate for a device (CN = device id) with a dedicated device CA, hands the
certificate and private key to the caller once, and stores only the SHA-256 fingerprint, serial
and expiry. Mosquitto's cert listener maps the CN to the username (``use_identity_as_username``)
so the same per-device ACL applies. Revocation has two parts: the serial goes into a CRL that the
broker reads (``crlfile``), and the device row loses its ACL entry.

Mosquitto checks the chain and the CRL, not a fingerprint list, so the fingerprint is kept for
audit and for matching a certificate to a device. The device CA key must be readable by the API
replica that runs the broker sync, because it signs the CRL. Keep that CA separate from the one
that signs the broker's server certificate.
"""

from __future__ import annotations

import hashlib
import secrets
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Protocol

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec, rsa
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

CERT_VALID_DAYS = 365
CRL_VALID_DAYS = 8
#: Rebuild the CRL when it is this close to expiring, even if nothing changed.
CRL_REFRESH_MARGIN = timedelta(days=2)


class CertError(Exception):
    """Certificate issuing is unavailable or was refused."""


@dataclass(frozen=True, slots=True)
class IssuedCertificate:
    """The private key is returned once and never stored."""

    certificate_pem: str
    private_key_pem: str
    ca_pem: str
    fingerprint: str
    serial: str
    expires_at: datetime


class CertIssuer(Protocol):
    def issue(self, device_id: str, *, now: datetime | None = None) -> IssuedCertificate: ...

    def build_crl(self, serials: list[str], *, now: datetime | None = None) -> bytes: ...


def fingerprint_of(cert: x509.Certificate) -> str:
    return hashlib.sha256(cert.public_bytes(serialization.Encoding.DER)).hexdigest()


def serial_hex(serial: int) -> str:
    return format(serial, "x")


class FileCaIssuer:
    """Signs with a CA certificate and key read from files."""

    def __init__(self, ca_cert_file: str, ca_key_file: str) -> None:
        try:
            self._ca_pem = Path(ca_cert_file).read_bytes()
            self._ca = x509.load_pem_x509_certificate(self._ca_pem)
            key = serialization.load_pem_private_key(Path(ca_key_file).read_bytes(), None)
        except (OSError, ValueError) as exc:
            raise CertError("Device CA files cannot be read") from exc
        if not isinstance(key, rsa.RSAPrivateKey | ec.EllipticCurvePrivateKey):
            raise CertError("Unsupported device CA key type")
        self._key = key

    def _sign_algorithm(self) -> hashes.SHA256:
        return hashes.SHA256()

    def issue(self, device_id: str, *, now: datetime | None = None) -> IssuedCertificate:
        now = now or datetime.now(UTC)
        device_key = ec.generate_private_key(ec.SECP256R1())
        serial = secrets.randbits(159) | 1
        expires = now + timedelta(days=CERT_VALID_DAYS)
        cert = (
            x509.CertificateBuilder()
            .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, device_id)]))
            .issuer_name(self._ca.subject)
            .public_key(device_key.public_key())
            .serial_number(serial)
            .not_valid_before(now - timedelta(minutes=5))
            .not_valid_after(expires)
            .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
            .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.CLIENT_AUTH]), critical=False)
            .sign(self._key, self._sign_algorithm())
        )
        return IssuedCertificate(
            certificate_pem=cert.public_bytes(serialization.Encoding.PEM).decode(),
            private_key_pem=device_key.private_bytes(
                serialization.Encoding.PEM,
                serialization.PrivateFormat.PKCS8,
                serialization.NoEncryption(),
            ).decode(),
            ca_pem=self._ca_pem.decode(),
            fingerprint=fingerprint_of(cert),
            serial=serial_hex(serial),
            expires_at=expires,
        )

    def build_crl(self, serials: list[str], *, now: datetime | None = None) -> bytes:
        now = now or datetime.now(UTC)
        builder = (
            x509.CertificateRevocationListBuilder()
            .issuer_name(self._ca.subject)
            .last_update(now - timedelta(minutes=5))
            .next_update(now + timedelta(days=CRL_VALID_DAYS))
        )
        for serial in sorted(set(serials)):
            builder = builder.add_revoked_certificate(
                x509.RevokedCertificateBuilder()
                .serial_number(int(serial, 16))
                .revocation_date(now)
                .build()
            )
        return builder.sign(self._key, self._sign_algorithm()).public_bytes(
            serialization.Encoding.PEM
        )


#: A revoked serial stays on the CRL this long past the certificate's own expiry, for clock skew.
REVOKED_PRUNE_GRACE = timedelta(days=1)


def revoked_entry(serial: str, expires_at: datetime | None) -> str:
    """``serial@unix_expiry``. Without an expiry the bare serial is kept (never pruned)."""
    if expires_at is None:
        return serial
    return f"{serial}@{int(expires_at.timestamp())}"


def parse_revoked_entry(entry: str) -> tuple[str, datetime | None]:
    serial, _, raw = entry.partition("@")
    try:
        return serial, datetime.fromtimestamp(int(raw), UTC) if raw else None
    except (ValueError, OverflowError, OSError):
        return serial, None


def revoked_entry_expired(entry: str, now: datetime) -> bool:
    """True once the certificate has expired, so the broker rejects it without the CRL."""
    _, expires = parse_revoked_entry(entry)
    return expires is not None and expires + REVOKED_PRUNE_GRACE < now


def crl_is_current(path: Path, serials: list[str], *, now: datetime | None = None) -> bool:
    """True when the CRL on disk lists exactly ``serials`` and is not close to expiring."""
    now = now or datetime.now(UTC)
    try:
        crl = x509.load_pem_x509_crl(path.read_bytes())
    except (OSError, ValueError):
        return False
    on_disk = {serial_hex(entry.serial_number) for entry in crl}
    next_update = crl.next_update_utc
    if next_update is None or next_update - now < CRL_REFRESH_MARGIN:
        return False
    return on_disk == set(serials)
