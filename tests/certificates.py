"""Certificates minted for a run: a CA of its own, and a server certificate it signs for one host.

The suite's Postgres serves TLS under such a CA, so every connection a test opens verifies its server as a pod verifies
the platform's (`verify-full`), and a test that needs a server its client must refuse mints a second CA.
"""

import datetime
import ipaddress
import os
import pathlib

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID
from pydantic import BaseModel, ConfigDict


#: Long past any run, short of a certificate anyone would keep.
_LIFETIME = datetime.timedelta(days=2)


class CertificateAuthority(BaseModel):
    """A CA minted for the run: the certificate file a client trusts, and the key that signs a server's certificate."""

    model_config = ConfigDict(arbitrary_types_allowed=True, frozen=True)

    certificate_file: pathlib.Path
    certificate: x509.Certificate
    key: ec.EllipticCurvePrivateKey


def mint_ca(directory: pathlib.Path, name: str) -> CertificateAuthority:
    """A new CA named ``name``, its certificate written to ``directory``."""
    key = ec.generate_private_key(ec.SECP256R1())
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, name)])
    now = datetime.datetime.now(datetime.UTC)
    certificate = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(subject)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(minutes=5))
        .not_valid_after(now + _LIFETIME)
        .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
        .add_extension(
            x509.KeyUsage(
                digital_signature=False,
                content_commitment=False,
                key_encipherment=False,
                data_encipherment=False,
                key_agreement=False,
                key_cert_sign=True,
                crl_sign=True,
                encipher_only=False,
                decipher_only=False,
            ),
            critical=True,
        )
        .sign(key, hashes.SHA256())
    )
    certificate_file = directory / f"{name}.crt"
    certificate_file.write_bytes(certificate.public_bytes(serialization.Encoding.PEM))
    return CertificateAuthority(certificate_file=certificate_file, certificate=certificate, key=key)


def mint_server_certificate(ca: CertificateAuthority, directory: pathlib.Path, *, host: str, owner: tuple[int, int] | None = None) -> None:
    """A certificate ``ca`` signs for ``host``, an IP address, written to ``directory`` as `server.crt` and `server.key`,
    the key readable by its owner alone, as a server refuses one others may read; ``owner`` is the ``(uid, gid)`` the server
    runs as, when another account writes the files."""
    key = ec.generate_private_key(ec.SECP256R1())
    now = datetime.datetime.now(datetime.UTC)
    certificate = (
        x509.CertificateBuilder()
        .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, host)]))
        .issuer_name(ca.certificate.subject)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(minutes=5))
        .not_valid_after(now + _LIFETIME)
        .add_extension(x509.SubjectAlternativeName([x509.IPAddress(ipaddress.ip_address(host))]), critical=False)
        .sign(ca.key, hashes.SHA256())
    )
    certificate_file, key_file = directory / "server.crt", directory / "server.key"
    certificate_file.write_bytes(certificate.public_bytes(serialization.Encoding.PEM))
    key_file.write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
    key_file.chmod(0o600)
    if owner is not None:
        for written in (certificate_file, key_file):
            os.chown(written, *owner)
