"""mTLS certificate helpers backing `kioku-mesh tls` (CSR-based enrollment).

The mesh's transport-level trust is a small private PKI you run yourself:

  * one CA (``ca.key`` + ``ca.crt``) — the CA private key never leaves the host
    that created it, and is the only secret that must be guarded long-term;
  * one key pair per peer — the **private key is generated on the peer and never
    travels**. The peer emits a CSR (public information) that the CA signs.

This module is the pure, side-effect-light core: it generates keys/CSRs, signs
CSRs, and inspects certificates. The CLI layer in ``__main__`` wires these into
``tls init-ca`` / ``tls request`` / ``tls sign`` / ``tls install`` / ``tls info``
and decides what to print. Everything here is stdlib + ``cryptography`` only, so
it is unit-testable without a network or a zenohd binary.

Why CSR-based rather than "CA mints everything and scps it": keeping each peer's
private key on the peer that owns it means the only thing ever copied between
hosts is non-secret (the CSR going to the CA, the signed cert + CA cert coming
back). That is the same trust shape as ``ssh-copy-id`` pushing a public key.
"""

from __future__ import annotations

import base64
from dataclasses import dataclass
from datetime import datetime
from datetime import timedelta
from datetime import timezone
import fnmatch
import ipaddress
import json
import os
from pathlib import Path
import re
import textwrap

from cryptography import x509
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import ExtendedKeyUsageOID
from cryptography.x509.oid import NameOID

from .paths import resolve_app_dir

# Default validity windows. The CA outlives peer certs by a wide margin so a
# routine peer-cert rotation never forces a CA rebuild (which would invalidate
# every peer at once). 825 days is the CABForum cap browsers enforce; we are not
# bound by it but it is a sane, well-trodden default for leaf certs.
DEFAULT_CA_DAYS = 3650
DEFAULT_CERT_DAYS = 825
# Upper bound for --days (100 years): far beyond any sane lifetime, well below datetime overflow.
MAX_DAYS = 36500

# Elliptic-curve keys (P-256) over RSA: smaller files, faster handshakes, and
# fully supported by zenoh's rustls-based TLS stack. No tunable knob here on
# purpose — one good default keeps every peer's key interoperable.
_CURVE = ec.SECP256R1()


def tls_dir() -> Path:
    """Return ``~/.config/kioku-mesh/tls`` (XDG- and legacy-path aware).

    Mirrors how ``config`` / ``init`` resolve the config dir so the certificate
    store sits next to the generated ``zenohd.json5`` the mesh config points at.
    """
    base = os.environ.get('XDG_CONFIG_HOME') or str(Path.home() / '.config')
    return resolve_app_dir(Path(base)) / 'tls'


def ca_cert_path() -> Path:
    return tls_dir() / 'ca.crt'


def ca_key_path() -> Path:
    return tls_dir() / 'ca.key'


def peer_key_path() -> Path:
    return tls_dir() / 'peer.key'


def peer_csr_path() -> Path:
    return tls_dir() / 'peer.csr'


def peer_cert_path() -> Path:
    return tls_dir() / 'peer.crt'


# -- low-level IO --------------------------------------------------------------


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _cert_not_after_utc(cert: x509.Certificate) -> datetime:
    """Return the certificate's notAfter as a UTC-aware datetime.

    ``not_valid_after_utc`` exists only in cryptography >= 42; the declared floor
    is 41, where only the naive ``not_valid_after`` is available.
    """
    try:
        return cert.not_valid_after_utc
    except AttributeError:
        return cert.not_valid_after.replace(tzinfo=timezone.utc)


def _check_days(days: int) -> None:
    if not 1 <= days <= MAX_DAYS:
        raise ValueError(f'days must be between 1 and {MAX_DAYS}, got {days}')


def _refuse_symlink(path: Path) -> None:
    if path.is_symlink():
        raise ValueError(f'refusing to write {path}: it is a symlink (remove it and retry)')


def _atomic_write(path: Path, data: bytes, mode: int) -> None:
    """Write ``data`` to ``path`` via tmp file + ``os.replace`` with ``mode`` perms.

    Refuses when ``path`` itself is a symlink: a planted link (``peer.key -> ~/.ssh/...``)
    would otherwise make us overwrite whatever it points at. A symlinked *parent*
    directory is followed and allowed (dotfiles-managed layouts). The tmp file is
    created ``O_EXCL | O_NOFOLLOW`` with the final mode, so a secret is never
    briefly world-readable and a half-written file never replaces a good one.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    _refuse_symlink(path)
    tmp = path.with_name(f'.{path.name}.{os.getpid()}.tmp')
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, 'O_NOFOLLOW', 0)
    try:
        fd = os.open(str(tmp), flags, mode)
    except FileExistsError:  # stale tmp from a crashed run; it is ours (pid-scoped), replace it
        tmp.unlink()
        fd = os.open(str(tmp), flags, mode)
    try:
        try:
            os.write(fd, data)
            os.fchmod(fd, mode)  # umask may have narrowed the mode on create
        finally:
            os.close(fd)
        os.replace(tmp, path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def _write_secret(path: Path, data: bytes) -> None:
    """Write a private key with 0600 perms (atomic, symlink-refusing)."""
    _atomic_write(path, data, 0o600)


def _write_public(path: Path, data: bytes) -> None:
    """Write a cert / CSR (non-secret) with ordinary 0644 perms (atomic, symlink-refusing)."""
    _atomic_write(path, data, 0o644)


def _build_san(values: list[str]) -> x509.SubjectAlternativeName:
    """Turn ``--san`` strings into a SubjectAlternativeName extension.

    Each value is classified as an IP address (``IPAddress`` general name) or a
    hostname (``DNSName``). ``verify_name_on_connect`` checks the endpoint a peer
    dials against these names, so a hub's cert must carry every address spokes
    use to reach it (e.g. its Tailscale IP and its LAN IP).
    """
    if not values:
        raise ValueError('at least one --san (the address peers dial this host on) is required')
    names: list[x509.GeneralName] = []
    for raw in values:
        v = raw.strip()
        if not v:
            continue
        try:
            names.append(x509.IPAddress(ipaddress.ip_address(v)))
        except ValueError:
            names.append(x509.DNSName(v))
    if not names:
        raise ValueError('no usable SAN values supplied')
    return x509.SubjectAlternativeName(names)


# -- CA ------------------------------------------------------------------------


def create_ca(common_name: str = 'kioku-mesh-ca', days: int = DEFAULT_CA_DAYS) -> tuple[bytes, bytes]:
    """Create a self-signed CA, write ``ca.key`` (0600) + ``ca.crt``, return their PEMs.

    The CA can sign peer certs (``key_cert_sign``) but is explicitly not usable
    as a TLS endpoint itself (``basic_constraints`` CA:TRUE, no EKU).
    """
    _check_days(days)
    key = ec.generate_private_key(_CURVE)
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, common_name)])
    now = _utcnow()
    cert = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(subject)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(minutes=5))  # tolerate small peer clock skew
        .not_valid_after(now + timedelta(days=days))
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
        .add_extension(x509.SubjectKeyIdentifier.from_public_key(key.public_key()), critical=False)
        .sign(key, hashes.SHA256())
    )
    key_pem = key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    )
    cert_pem = cert.public_bytes(serialization.Encoding.PEM)
    _write_secret(ca_key_path(), key_pem)
    _write_public(ca_cert_path(), cert_pem)
    return key_pem, cert_pem


# -- peer key + CSR ------------------------------------------------------------


def build_key_and_csr(sans: list[str], common_name: str | None = None) -> tuple[bytes, bytes]:
    """Build a peer private key + CSR in memory, returning their PEMs (no disk writes).

    ``tls enroll`` builds here first and only commits the key to disk (via
    ``write_peer_material``) once the CA has actually signed it — so a failed
    enrollment (unreachable CA host, timeout, remote error, malformed bundle)
    can never overwrite an already-enrolled peer's key with one that no longer
    matches its installed cert. ``common_name`` defaults to the first SAN.
    """
    san_ext = _build_san(sans)
    cn = common_name or sans[0]
    key = ec.generate_private_key(_CURVE)
    csr = (
        x509.CertificateSigningRequestBuilder()
        .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, cn)]))
        .add_extension(san_ext, critical=False)
        .sign(key, hashes.SHA256())
    )
    key_pem = key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    )
    csr_pem = csr.public_bytes(serialization.Encoding.PEM)
    return key_pem, csr_pem


def write_peer_material(key_pem: bytes, csr_pem: bytes) -> None:
    """Commit a peer key (0600) + CSR (0644) to the local TLS store."""
    _write_secret(peer_key_path(), key_pem)
    _write_public(peer_csr_path(), csr_pem)


def generate_key_and_csr(sans: list[str], common_name: str | None = None) -> tuple[bytes, bytes]:
    """Generate this peer's private key + CSR and write them to the TLS store.

    The convenience wrapper used by ``tls request``: builds the material and
    commits it immediately (``peer.key`` 0600, ``peer.csr``). The private key
    stays here; only the returned CSR PEM should travel to the CA host.
    """
    key_pem, csr_pem = build_key_and_csr(sans, common_name)
    write_peer_material(key_pem, csr_pem)
    return key_pem, csr_pem


# -- signing -------------------------------------------------------------------


def _san_strings(san_ext: x509.SubjectAlternativeName) -> list[str]:
    out: list[str] = []
    for gn in san_ext:
        if isinstance(gn, x509.DNSName):
            out.append(gn.value)
        elif isinstance(gn, x509.IPAddress):
            out.append(str(gn.value))
        else:
            out.append(f'<unsupported:{type(gn).__name__}>')
    return out


def csr_sans(csr_pem: bytes) -> list[str]:
    """Return the SAN entries a CSR asks for (for showing to the CA operator)."""
    csr = x509.load_pem_x509_csr(csr_pem)
    try:
        return _san_strings(csr.extensions.get_extension_for_class(x509.SubjectAlternativeName).value)
    except x509.ExtensionNotFound:
        return []


def check_sans(sans: list[str], allow_sans: list[str] | None = None, allow_wildcard: bool = False) -> None:
    """Refuse SANs the CA operator has not allowed; raise ``ValueError`` naming the offenders.

    Wildcards and non-DNS/IP entries are refused unless ``allow_wildcard`` is set
    (the latter never). When ``allow_sans`` is given, every SAN must also match
    one of its entries (case-insensitive ``fnmatch`` patterns; IPs compare as text).
    """
    bad: list[str] = []
    for san in sans:
        if san.startswith('<unsupported:') or ('*' in san and not allow_wildcard):
            bad.append(f'{san} (wildcard / unsupported name; pass --allow-wildcard to permit wildcards)')
        elif allow_sans is not None and not any(fnmatch.fnmatchcase(san.lower(), p.lower()) for p in allow_sans):
            bad.append(f'{san} (not in --allow-san)')
    if bad:
        raise ValueError('refusing to sign, SAN not permitted: ' + '; '.join(bad))


def sign_csr(
    csr_pem: bytes,
    days: int = DEFAULT_CERT_DAYS,
    allow_sans: list[str] | None = None,
    allow_wildcard: bool = False,
) -> bytes:
    """Sign a CSR with the on-disk CA and return the issued certificate PEM.

    The SAN is copied from the CSR after :func:`check_sans` — the requesting
    peer declares the addresses it will be reached on, the CA vouches for them,
    and wildcards / names outside ``allow_sans`` are refused. The issued
    cert is valid for both ``serverAuth`` and ``clientAuth`` because every zenoh
    peer both listens (server) and dials (client) over the same identity.
    """
    _check_days(days)
    csr = x509.load_pem_x509_csr(csr_pem)
    if not csr.is_signature_valid:
        raise ValueError('CSR signature is invalid (corrupt or tampered request)')
    ca_cert = x509.load_pem_x509_certificate(ca_cert_path().read_bytes())
    ca_key = serialization.load_pem_private_key(ca_key_path().read_bytes(), password=None)

    try:
        san_ext = csr.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
    except x509.ExtensionNotFound as e:
        raise ValueError(
            'CSR has no SubjectAlternativeName; regenerate it with `kioku-mesh tls request --san ...`'
        ) from e
    check_sans(_san_strings(san_ext), allow_sans, allow_wildcard)

    now = _utcnow()
    ca_not_after = _cert_not_after_utc(ca_cert)
    if now >= ca_not_after:
        raise ValueError(f'the CA certificate expired on {ca_not_after:%Y-%m-%d}; create a new CA before signing')
    # A leaf must not outlive its issuer: cap at the CA's notAfter.
    not_after = min(now + timedelta(days=days), ca_not_after)
    cert = (
        x509.CertificateBuilder()
        .subject_name(csr.subject)
        .issuer_name(ca_cert.subject)
        .public_key(csr.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(minutes=5))
        .not_valid_after(not_after)
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .add_extension(san_ext, critical=False)
        .add_extension(
            x509.KeyUsage(
                digital_signature=True,
                content_commitment=False,
                key_encipherment=True,
                data_encipherment=False,
                key_agreement=False,
                key_cert_sign=False,
                crl_sign=False,
                encipher_only=False,
                decipher_only=False,
            ),
            critical=True,
        )
        .add_extension(
            x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH, ExtendedKeyUsageOID.CLIENT_AUTH]),
            critical=False,
        )
        .sign(ca_key, hashes.SHA256())
    )
    return cert.public_bytes(serialization.Encoding.PEM)


# -- install -------------------------------------------------------------------


def _verify_issued_by(cert: x509.Certificate, ca_cert: x509.Certificate) -> None:
    """Raise ValueError unless ``cert`` carries a valid signature from ``ca_cert``."""
    try:
        ca_cert.public_key().verify(
            cert.signature,
            cert.tbs_certificate_bytes,
            ec.ECDSA(cert.signature_hash_algorithm),  # type: ignore[arg-type]
        )
    except Exception as e:  # noqa: BLE001 - any verify failure means the pair does not match
        raise ValueError('peer certificate was not issued by the supplied CA certificate') from e


def _same_public_key(cert: x509.Certificate, key: ec.EllipticCurvePrivateKey) -> bool:
    """Whether ``cert`` and ``key`` are two halves of the same key pair."""
    spki = serialization.PublicFormat.SubjectPublicKeyInfo
    cert_pub = cert.public_key().public_bytes(serialization.Encoding.PEM, spki)
    key_pub = key.public_key().public_bytes(serialization.Encoding.PEM, spki)
    return cert_pub == key_pub


def validate_bundle(cert_pem: bytes, ca_pem: bytes, key_pem: bytes) -> None:
    """Verify a signed bundle against a private key fully in memory (no disk).

    Raises ValueError if the cert was not issued by the bundled CA, or does not
    match ``key_pem``. ``tls enroll`` runs this on the freshly built key *before*
    committing anything to disk, so a bad/failed enrollment can't clobber an
    already-enrolled peer's key or cert.
    """
    cert = x509.load_pem_x509_certificate(cert_pem)
    ca_cert = load_single_ca(ca_pem)
    _verify_issued_by(cert, ca_cert)
    key = serialization.load_pem_private_key(key_pem, password=None)
    if not _same_public_key(cert, key):  # type: ignore[arg-type]
        raise ValueError('signed certificate does not match the generated private key')


def load_single_ca(ca_pem: bytes) -> x509.Certificate:
    """Parse ``ca_pem`` and return its certificate, requiring exactly one.

    The trust store holds a single CA (ADR-0014). A PEM carrying zero, several or
    unparseable certificates is refused, so no certificate that was never
    checked can ride along into ``ca.crt``.
    """
    try:
        certs = x509.load_pem_x509_certificates(ca_pem)
    except ValueError as e:
        raise ValueError(f'the supplied CA is not a valid PEM certificate: {e}') from e
    if len(certs) != 1:
        raise ValueError(f'the supplied CA must contain exactly one certificate (found {len(certs)}); refusing it')
    return certs[0]


def ca_fingerprint(ca_pem: bytes) -> str:
    """SHA-256 fingerprint of a CA certificate (colon-separated hex, upper case)."""
    digest = load_single_ca(ca_pem).fingerprint(hashes.SHA256()).hex().upper()
    return ':'.join(digest[i : i + 2] for i in range(0, len(digest), 2))


def check_ca_replacement(ca_pem: bytes, force: bool = False) -> None:
    """Raise ValueError if ``ca_pem`` would replace a *different* CA already installed.

    The CA certificate is the trust anchor, so swapping it must be an explicit
    decision: without ``force`` a differing CA is refused and both fingerprints
    are reported so they can be compared out of band.
    """
    path = ca_cert_path()
    if force or not path.is_file():
        return
    try:
        installed = x509.load_pem_x509_certificates(path.read_bytes())
    except ValueError:
        return  # unreadable existing file is not a trusted anchor; allow replacing it
    if len(installed) != 1:
        raise ValueError(
            f'the CA file at {path} holds {len(installed)} certificates, not exactly one; '
            'refusing to replace it. Inspect it, then re-run with --force to install the supplied CA.'
        )
    current = ca_fingerprint(path.read_bytes())
    new = ca_fingerprint(ca_pem)
    if current != new:
        raise ValueError(
            f'the supplied CA differs from the CA already installed at {path}; refusing to replace it.\n'
            f'  installed CA SHA-256: {current}\n'
            f'  supplied  CA SHA-256: {new}\n'
            'Verify the new fingerprint out of band, then re-run with --force to replace the trust anchor.'
        )


def install(cert_pem: bytes, ca_pem: bytes, force: bool = False) -> None:
    """Place a signed peer cert + the CA cert into the local TLS store.

    Verifies the cert was issued by the supplied CA before writing, so a
    mismatched pair (wrong CA cert, stale peer cert) fails loudly here rather
    than as an opaque zenohd handshake error later. A CA that differs from the
    one already installed is refused unless ``force`` is set.
    """
    cert = x509.load_pem_x509_certificate(cert_pem)
    ca_cert = load_single_ca(ca_pem)
    _verify_issued_by(cert, ca_cert)
    cert_not_after = _cert_not_after_utc(cert)
    if cert_not_after <= _utcnow():
        raise ValueError(
            f'signed certificate expired on {cert_not_after:%Y-%m-%d}; '
            'ask the CA host to sign a fresh one (--force does not override this)'
        )
    check_ca_replacement(ca_pem, force)
    # The cert must also match the private key that stays on this host. A cert
    # minted from another peer's CSR is still validly CA-signed, so the check
    # above would pass it — but zenohd would then load a cert/key pair whose
    # halves don't correspond and fail at handshake. Compare public keys so that
    # "wrong peer's cert" fails loudly here instead.
    key_path = peer_key_path()
    if key_path.is_file():
        local_key = serialization.load_pem_private_key(key_path.read_bytes(), password=None)
        if not _same_public_key(cert, local_key):  # type: ignore[arg-type]
            raise ValueError(
                f'signed certificate does not match the local private key at {key_path}; '
                'it appears to have been issued for a different peer'
            )
    # Check both destinations before writing either, so a symlinked ca.crt cannot
    # leave peer.crt replaced and the store half-updated.
    _refuse_symlink(peer_cert_path())
    _refuse_symlink(ca_cert_path())
    _write_public(peer_cert_path(), cert_pem)
    # Write the single parsed certificate, not the caller's bytes, so nothing else rides along.
    _write_public(ca_cert_path(), ca_cert.public_bytes(serialization.Encoding.PEM))


# -- inspection ----------------------------------------------------------------


@dataclass(frozen=True)
class CertInfo:
    subject: str
    issuer: str
    sans: list[str]
    not_valid_after: datetime
    is_ca: bool

    @property
    def days_remaining(self) -> int:
        return (self.not_valid_after - _utcnow()).days

    @property
    def expired(self) -> bool:
        return _utcnow() >= self.not_valid_after


def inspect_cert(cert_pem: bytes) -> CertInfo:
    """Summarize a certificate PEM for `tls info` / doctor."""
    cert = x509.load_pem_x509_certificate(cert_pem)
    sans: list[str] = []
    try:
        san_ext = cert.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
        sans = [str(n.value) for n in san_ext]
    except x509.ExtensionNotFound:
        pass
    is_ca = False
    try:
        bc = cert.extensions.get_extension_for_class(x509.BasicConstraints).value
        is_ca = bool(bc.ca)
    except x509.ExtensionNotFound:
        pass
    not_after = _cert_not_after_utc(cert)
    return CertInfo(
        subject=cert.subject.rfc4514_string(),
        issuer=cert.issuer.rfc4514_string(),
        sans=sans,
        not_valid_after=not_after,
        is_ca=is_ca,
    )


# -- copy-paste enrollment blobs ----------------------------------------------
#
# scp'ing files between hosts (request -> scp -> sign -> scp -> install) is the
# part of enrollment that proved fiddly in practice: paths to track, an SSH path
# that has to exist. These helpers replace it with a single armored, copy-paste
# blob per hop — the same UX as pasting an auth code between terminals, working
# over any channel (Slack, a chat, a sticky note) with no added dependency.
#
# Only ever *non-secret* material is wrapped: a CSR (public) on the way to the
# CA, and the signed cert + CA cert (both public) on the way back. The two
# secrets — ``ca.key`` and each ``peer.key`` — are never encoded into a blob.

# Armor labels. The PEM-style ``-----BEGIN <label>-----`` framing gives the user
# one obviously-delimited block to select, and a label the decoder can demand so
# a CSR pasted where a bundle was expected fails with a clear message.
CSR_LABEL = 'KIOKU-MESH CSR'
BUNDLE_LABEL = 'KIOKU-MESH CERT BUNDLE'


def _armor(label: str, payload: bytes) -> str:
    """Wrap bytes in a base64, ``-----BEGIN <label>-----`` framed block.

    base64 (not the raw PEM) is what goes inside so the envelope's own
    ``-----BEGIN-----`` markers are the only ones present — a nested cert PEM
    can't be mistaken for the frame — and the whole thing is a clean, 64-column
    block that survives copy-paste and email/chat reflow.
    """
    b64 = base64.b64encode(payload).decode('ascii')
    body = '\n'.join(textwrap.wrap(b64, 64))
    return f'-----BEGIN {label}-----\n{body}\n-----END {label}-----'


def _dearmor(text: str, label: str) -> bytes:
    """Extract and base64-decode the payload of a ``-----BEGIN <label>-----`` block.

    Tolerant of surrounding noise (a shell prompt, a "paste this:" line, leading
    whitespace) so a sloppy copy still decodes. Raises ``ValueError`` with an
    actionable message when the block is missing or corrupt.
    """
    pattern = re.compile(
        r'-----BEGIN ' + re.escape(label) + r'-----(.*?)-----END ' + re.escape(label) + r'-----',
        re.DOTALL,
    )
    match = pattern.search(text)
    if match is None:
        raise ValueError(
            f'no "{label}" block found in the pasted text — copy the whole block, '
            'including the -----BEGIN and -----END lines'
        )
    b64 = ''.join(match.group(1).split())
    try:
        return base64.b64decode(b64, validate=True)
    except Exception as e:  # noqa: BLE001 - any decode failure means a mangled paste
        raise ValueError(f'the "{label}" block is corrupt (a truncated or mangled paste)') from e


def encode_csr_blob(csr_pem: bytes) -> str:
    """Encode a CSR PEM as a copy-pasteable blob to hand to the CA host."""
    return _armor(CSR_LABEL, csr_pem)


def decode_csr_blob(text: str) -> bytes:
    """Return CSR PEM bytes from either an armored blob or a raw CSR PEM.

    ``tls sign`` feeds whatever it was given (a pasted blob, or a ``.csr`` file
    from the older scp flow) through here so both reach one signing path.
    """
    if CSR_LABEL in text:
        return _dearmor(text, CSR_LABEL)
    if 'BEGIN CERTIFICATE REQUEST' in text:
        return text.encode()
    raise ValueError(
        'input is neither a KIOKU-MESH CSR block nor a PEM certificate request; '
        'paste the block printed by `kioku-mesh tls request`, or pass a .csr file'
    )


def encode_cert_bundle(cert_pem: bytes, ca_pem: bytes) -> str:
    """Encode the signed peer cert + the CA cert as one copy-pasteable blob.

    Both are public. Bundling them means the peer pastes a single block and
    gets everything ``tls install`` needs — its own cert *and* the CA cert to
    trust — instead of shuttling two files back.
    """
    payload = json.dumps({'v': 1, 'cert': cert_pem.decode(), 'ca': ca_pem.decode()}).encode()
    return _armor(BUNDLE_LABEL, payload)


def decode_cert_bundle(text: str) -> tuple[bytes, bytes]:
    """Return ``(cert_pem, ca_pem)`` from an armored cert-bundle blob."""
    payload = _dearmor(text, BUNDLE_LABEL)
    try:
        obj = json.loads(payload)
        return obj['cert'].encode(), obj['ca'].encode()
    except (ValueError, KeyError, AttributeError, TypeError) as e:
        raise ValueError('the cert bundle decoded but is not the expected cert+ca structure') from e
