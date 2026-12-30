"""Cryptographic verification for inbound Amazon Alexa Custom Skill requests.

Implements Amazon's official Alexa request verification contract:
1. Validate SignatureCertChainUrl (HTTPS, s3.amazonaws.com, port 443/default,
   normalized path under /echo.api/).
2. Fetch and cache the PEM certificate chain (HTTPS only, no redirects, bounded size).
3. Verify leaf certificate validity window, SAN == echo-api.amazon.com, and
   cryptographic chain trust against system root CAs (or injected roots for tests).
4. Verify Signature-256 (RSA-SHA256) or legacy Signature (RSA-SHA1) over the
   exact raw HTTP POST body bytes.
5. Verify request.timestamp freshness (within 150 seconds, anti-replay).

Uses the industry-standard `cryptography` library (no homemade crypto).
Fails closed if `cryptography` is missing while verification is enabled.
"""

from __future__ import annotations

import base64
import datetime as dt
import posixpath
import ssl
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Mapping

try:
    from cryptography import x509
    from cryptography.exceptions import InvalidSignature
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric import padding, rsa
    from cryptography.x509.oid import ExtensionOID

    HAS_CRYPTOGRAPHY = True
except ImportError:  # pragma: no cover - tested via explicit fail-closed check
    HAS_CRYPTOGRAPHY = False

ALLOWED_CERT_HOST = "s3.amazonaws.com"
ALLOWED_CERT_PATH_PREFIX = "/echo.api/"
EXPECTED_SAN_DNS = "echo-api.amazon.com"
MAX_CERT_BYTES = 64 * 1024
CERT_CACHE_TTL_SECONDS = 3600.0
MAX_TIMESTAMP_SKEW_SECONDS = 150.0


class AlexaVerificationError(ValueError):
    """Raised when an inbound Alexa request fails security verification."""


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req: Any, fp: Any, code: int, msg: str, headers: Any, newurl: str) -> None:
        raise AlexaVerificationError(f"Certificate URL must not redirect (HTTP {code}).")


_cert_cache: dict[str, tuple[float, list[Any]]] = {}
_cert_cache_lock = threading.Lock()
_system_roots_cache: list[Any] | None = None
_system_roots_lock = threading.Lock()


def clear_cert_cache() -> None:
    with _cert_cache_lock:
        _cert_cache.clear()


def validate_cert_chain_url(url: str) -> str:
    """Validate SignatureCertChainUrl against Amazon's strict rules (SSRF defense)."""
    raw = str(url or "").strip()
    if not raw:
        raise AlexaVerificationError("Missing SignatureCertChainUrl header.")
    parsed = urllib.parse.urlparse(raw)
    if parsed.scheme.lower() != "https":
        raise AlexaVerificationError("SignatureCertChainUrl must use HTTPS.")
    if (parsed.hostname or "").lower() != ALLOWED_CERT_HOST:
        raise AlexaVerificationError("SignatureCertChainUrl host must be s3.amazonaws.com.")
    try:
        port = parsed.port
    except ValueError as exc:
        raise AlexaVerificationError("Invalid port in SignatureCertChainUrl.") from exc
    if port not in (None, 443):
        raise AlexaVerificationError("SignatureCertChainUrl port must be 443.")
    if parsed.username or parsed.password:
        raise AlexaVerificationError("SignatureCertChainUrl must not contain credentials.")

    unquoted = urllib.parse.unquote(parsed.path or "")
    normalized = posixpath.normpath(unquoted)
    if not normalized.startswith(ALLOWED_CERT_PATH_PREFIX) or normalized == "/echo.api":
        raise AlexaVerificationError("SignatureCertChainUrl path must start with /echo.api/.")
    return raw


def _load_system_root_certs() -> list[Any]:
    global _system_roots_cache
    with _system_roots_lock:
        if _system_roots_cache is not None:
            return _system_roots_cache

        roots: list[Any] = []
        ctx = ssl.create_default_context()
        # Python stdlib exposes DER-encoded CA certs loaded into the default SSL context.
        for der in ctx.get_ca_certs(binary_form=True):
            try:
                roots.append(x509.load_der_x509_certificate(der))
            except Exception:
                continue
        _system_roots_cache = roots
        return roots


def _verify_cert_signed_by(child: Any, issuer: Any) -> bool:
    try:
        pub = issuer.public_key()
        hash_alg = child.signature_hash_algorithm
        if isinstance(pub, rsa.RSAPublicKey):
            pub.verify(child.signature, child.tbs_certificate_bytes, padding.PKCS1v15(), hash_alg)
        else:
            child.verify_directly_issued_by(issuer)
        return True
    except Exception:
        return False


def _validate_certificate_chain(
    certs: list[Any],
    now: dt.datetime,
    trusted_roots: list[Any] | None = None,
) -> Any:
    if not certs:
        raise AlexaVerificationError("Certificate chain is empty.")

    leaf = certs[0]
    # Check leaf validity window
    if now < leaf.not_valid_before_utc or now > leaf.not_valid_after_utc:
        raise AlexaVerificationError("Signing certificate is expired or not yet valid.")

    # Check SAN contains echo-api.amazon.com
    try:
        san = leaf.extensions.get_extension_for_oid(ExtensionOID.SUBJECT_ALTERNATIVE_NAME).value
        dns_names = [n.lower() for n in san.get_values_for_type(x509.DNSName)]
    except x509.ExtensionNotFound as exc:
        raise AlexaVerificationError("Signing certificate is missing Subject Alternative Name.") from exc

    if EXPECTED_SAN_DNS not in dns_names:
        raise AlexaVerificationError(f"Signing certificate SAN must include {EXPECTED_SAN_DNS}.")

    # Check every link in the chain (validity + signature)
    for idx in range(len(certs) - 1):
        child = certs[idx]
        issuer = certs[idx + 1]
        if now < issuer.not_valid_before_utc or now > issuer.not_valid_after_utc:
            raise AlexaVerificationError("Intermediate certificate is expired or not yet valid.")
        if child.issuer != issuer.subject:
            raise AlexaVerificationError("Certificate chain issuer mismatch.")
        if not _verify_cert_signed_by(child, issuer):
            raise AlexaVerificationError("Certificate chain signature verification failed.")

    # Check chain anchors to a trusted root CA
    roots = trusted_roots if trusted_roots is not None else _load_system_root_certs()
    if not roots:
        raise AlexaVerificationError("No trusted root CA certificates available.")

    top = certs[-1]
    trusted = False
    for root in roots:
        if now < root.not_valid_before_utc or now > root.not_valid_after_utc:
            continue
        if top.subject == root.subject and top.fingerprint(hashes.SHA256()) == root.fingerprint(hashes.SHA256()):
            trusted = True
            break
        if top.issuer == root.subject and _verify_cert_signed_by(top, root):
            trusted = True
            break
    if not trusted:
        raise AlexaVerificationError("Certificate chain does not terminate at a trusted root CA.")

    return leaf


def _fetch_cert_chain(url: str) -> list[Any]:
    now_mono = time.monotonic()
    with _cert_cache_lock:
        cached = _cert_cache.get(url)
        if cached and (now_mono - cached[0]) < CERT_CACHE_TTL_SECONDS:
            return cached[1]

    opener = urllib.request.build_opener(_NoRedirectHandler())
    req = urllib.request.Request(url, headers={"User-Agent": "AlexaAgentBridge/1.2"}, method="GET")
    try:
        with opener.open(req, timeout=5.0) as resp:
            status = getattr(resp, "status", 200)
            if status != 200:
                raise AlexaVerificationError(f"Failed to download signing certificate (HTTP {status}).")
            pem_bytes = resp.read(MAX_CERT_BYTES + 1)
    except AlexaVerificationError:
        raise
    except (urllib.error.URLError, OSError) as exc:
        raise AlexaVerificationError(f"Could not download signing certificate: {exc}") from exc

    if len(pem_bytes) > MAX_CERT_BYTES:
        raise AlexaVerificationError("Signing certificate chain exceeds maximum allowed size.")

    try:
        certs = x509.load_pem_x509_certificates(pem_bytes)
    except Exception as exc:
        raise AlexaVerificationError(f"Invalid PEM certificate chain: {exc}") from exc

    if not certs:
        raise AlexaVerificationError("No certificates found at SignatureCertChainUrl.")

    with _cert_cache_lock:
        if len(_cert_cache) > 64:
            _cert_cache.clear()
        _cert_cache[url] = (now_mono, certs)
    return certs


def validate_request_timestamp(data: dict[str, Any], now: dt.datetime | None = None) -> None:
    """Validate Alexa request.timestamp is within +/- 150 seconds (anti-replay)."""
    req = data.get("request")
    raw_ts = str((req or {}).get("timestamp", "") or "").strip() if isinstance(req, dict) else ""
    if not raw_ts:
        raise AlexaVerificationError("Missing request.timestamp.")

    normalized = raw_ts[:-1] + "+00:00" if raw_ts.endswith("Z") else raw_ts
    try:
        parsed = dt.datetime.fromisoformat(normalized)
    except ValueError as exc:
        raise AlexaVerificationError("Invalid ISO-8601 request.timestamp.") from exc
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=dt.timezone.utc)

    ref_now = now or dt.datetime.now(dt.timezone.utc)
    skew = abs((ref_now - parsed.astimezone(dt.timezone.utc)).total_seconds())
    if skew > MAX_TIMESTAMP_SKEW_SECONDS:
        raise AlexaVerificationError(f"Request timestamp outside {int(MAX_TIMESTAMP_SKEW_SECONDS)}s tolerance window.")


def _get_header_ci(headers: Mapping[str, str], name: str) -> str:
    target = name.lower()
    for k, v in headers.items():
        if k.lower() == target:
            return str(v or "").strip()
    return ""


def verify_alexa_request(
    raw_body: bytes,
    headers: Mapping[str, str],
    data: dict[str, Any],
    *,
    now: dt.datetime | None = None,
    cert_fetcher: Any = None,
    trusted_roots: list[Any] | None = None,
) -> None:
    """Verify Amazon Alexa request signature, certificate chain, and timestamp.

    Raises AlexaVerificationError on any failure (fail-closed).
    """
    if not HAS_CRYPTOGRAPHY:
        raise AlexaVerificationError(
            "cryptography library is required for Alexa signature verification. "
            "Install with: pip install -r bridge/requirements-security.txt"
        )

    # 1. Timestamp freshness (anti-replay)
    ref_now = now or dt.datetime.now(dt.timezone.utc)
    validate_request_timestamp(data, now=ref_now)

    # 2. Validate cert chain URL (SSRF-safe)
    cert_url = validate_cert_chain_url(_get_header_ci(headers, "SignatureCertChainUrl"))

    # 3. Extract signature header (prefer Signature-256, fallback to legacy Signature)
    sig_256 = _get_header_ci(headers, "Signature-256")
    sig_legacy = _get_header_ci(headers, "Signature")
    if sig_256:
        sig_b64 = sig_256
        hash_alg: Any = hashes.SHA256()
    elif sig_legacy:
        sig_b64 = sig_legacy
        hash_alg = hashes.SHA1()
    else:
        raise AlexaVerificationError("Missing Signature-256 / Signature header.")

    try:
        sig_bytes = base64.b64decode(sig_b64, validate=True)
    except Exception as exc:
        raise AlexaVerificationError("Invalid base64 signature header.") from exc

    # 4. Load and verify certificate chain
    fetcher = cert_fetcher or _fetch_cert_chain
    certs = fetcher(cert_url)
    leaf = _validate_certificate_chain(certs, ref_now, trusted_roots=trusted_roots)

    # 5. Cryptographically verify raw POST body bytes
    pub_key = leaf.public_key()
    if not isinstance(pub_key, rsa.RSAPublicKey):
        raise AlexaVerificationError("Signing certificate must use an RSA public key.")
    try:
        pub_key.verify(sig_bytes, raw_body, padding.PKCS1v15(), hash_alg)
    except InvalidSignature as exc:
        raise AlexaVerificationError("Alexa request signature verification failed.") from exc
