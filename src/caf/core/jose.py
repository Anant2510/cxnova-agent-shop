"""The little of JOSE this layer needs, on `cryptography` alone.

* verifying a token an identity provider signed (an OpenID Connect ID token): RS256/384/512, PS256/384/512, ES256/384/512.
  Never `none`, never a shared-secret algorithm: the key that verifies is always the provider's public key.
* signing with the layer's own key (ES256): the signature on an A2A agent card.
* JSON Web Keys both ways, and the canonical JSON (RFC 8785) a signature over a JSON document is made on.
"""

from __future__ import annotations

import base64
import hashlib
import json
import time
from typing import Any, Callable, Iterable

RSA_ALGS = ("RS256", "RS384", "RS512", "PS256", "PS384", "PS512")
EC_ALGS = {"ES256": "P-256", "ES384": "P-384", "ES512": "P-521"}
ALGORITHMS = (*RSA_ALGS, *EC_ALGS)     # what a provider's token may be signed with
EC_SIZES = {"P-256": 32, "P-384": 48, "P-521": 66}


class TokenError(ValueError):
    """A token that is not accepted, with the reason in words (never the token)."""


def b64url(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def b64url_decode(text: str | bytes) -> bytes:
    data = text.encode("ascii") if isinstance(text, str) else text
    return base64.urlsafe_b64decode(data + b"=" * (-len(data) % 4))


def _hash(alg: str) -> Any:
    from cryptography.hazmat.primitives import hashes

    return {"256": hashes.SHA256, "384": hashes.SHA384, "512": hashes.SHA512}[alg[2:]]()


def _curve(name: str) -> Any:
    from cryptography.hazmat.primitives.asymmetric import ec

    return {"P-256": ec.SECP256R1, "P-384": ec.SECP384R1, "P-521": ec.SECP521R1}[name]()


# ---------------------------------------------------------------------------------------------- keys
def public_key_from_jwk(jwk: dict[str, Any]) -> Any:
    """The public key a JSON Web Key describes (RSA or EC)."""
    from cryptography.hazmat.primitives.asymmetric import ec, rsa

    try:
        if jwk.get("kty") == "RSA":
            return rsa.RSAPublicNumbers(int.from_bytes(b64url_decode(jwk["e"]), "big"), int.from_bytes(b64url_decode(jwk["n"]), "big")).public_key()
        if jwk.get("kty") == "EC":
            return ec.EllipticCurvePublicNumbers(int.from_bytes(b64url_decode(jwk["x"]), "big"), int.from_bytes(b64url_decode(jwk["y"]), "big"),
                                                 _curve(jwk["crv"])).public_key()
    except (KeyError, ValueError) as exc:
        raise TokenError(f"a signing key of the provider cannot be read ({type(exc).__name__})") from exc
    raise TokenError(f"a signing key of kind '{jwk.get('kty')}' is not one this layer verifies with")


def generate_signing_key() -> str:
    """A new ES256 private key, as PEM (PKCS#8, not encrypted: the caller keeps it sealed)."""
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import ec

    key = ec.generate_private_key(ec.SECP256R1())
    return key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()).decode("ascii")


def load_signing_key(pem: str) -> Any:
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import ec

    key = serialization.load_pem_private_key(pem.encode("ascii"), password=None)
    if not isinstance(key, ec.EllipticCurvePrivateKey) or key.curve.name != "secp256r1":
        raise ValueError("the signing key has to be an EC P-256 private key (ES256), in PEM")
    return key


def public_jwk(private_key: Any) -> dict[str, str]:
    """The public half of an ES256 key as a JSON Web Key. Its `kid` is the key's thumbprint (RFC 7638), so the id
    changes exactly when the key does."""
    numbers = private_key.public_key().public_numbers()
    jwk = {"crv": "P-256", "kty": "EC", "x": b64url(numbers.x.to_bytes(32, "big")), "y": b64url(numbers.y.to_bytes(32, "big"))}
    kid = b64url(hashlib.sha256(json.dumps(jwk, sort_keys=True, separators=(",", ":")).encode()).digest())
    return {**jwk, "kid": kid, "use": "sig", "alg": "ES256"}


# ---------------------------------------------------------------------------------------------- signatures
def _verify(alg: str, key: Any, signed: bytes, signature: bytes) -> None:
    from cryptography.exceptions import InvalidSignature
    from cryptography.hazmat.primitives.asymmetric import ec, padding, rsa
    from cryptography.hazmat.primitives.asymmetric.utils import encode_dss_signature

    try:
        if alg in RSA_ALGS:
            if not isinstance(key, rsa.RSAPublicKey):
                raise TokenError("the token's algorithm and the provider's key do not go together")
            if key.key_size < 2048:
                raise TokenError("the provider's key is too short to be trusted")
            pad = padding.PKCS1v15() if alg.startswith("RS") else padding.PSS(mgf=padding.MGF1(_hash(alg)), salt_length=_hash(alg).digest_size)
            key.verify(signature, signed, pad, _hash(alg))
        elif alg in EC_ALGS:
            size = EC_SIZES[EC_ALGS[alg]]
            if not isinstance(key, ec.EllipticCurvePublicKey) or key.curve.name != _curve(EC_ALGS[alg]).name or len(signature) != 2 * size:
                raise TokenError("the token's algorithm and the provider's key do not go together")
            der = encode_dss_signature(int.from_bytes(signature[:size], "big"), int.from_bytes(signature[size:], "big"))
            key.verify(der, signed, ec.ECDSA(_hash(alg)))
        else:
            raise TokenError(f"tokens signed with '{alg}' are not accepted")
    except InvalidSignature:
        raise TokenError("the token's signature does not match the provider's key") from None


def sign_es256(private_key: Any, signed: bytes) -> bytes:
    """An ES256 signature in the form JOSE writes it: r and s, 32 bytes each."""
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature

    r, s = decode_dss_signature(private_key.sign(signed, ec.ECDSA(hashes.SHA256())))
    return r.to_bytes(32, "big") + s.to_bytes(32, "big")


def sign_detached(private_key: Any, protected: dict[str, Any], payload: bytes) -> tuple[str, str]:
    """A JSON Web Signature over `payload` with the payload left out: (the protected header, the signature), both as the
    JWS writes them. The verifier rebuilds the payload itself and checks it against these."""
    head = b64url(json.dumps(protected, separators=(",", ":")).encode())
    return head, b64url(sign_es256(private_key, f"{head}.{b64url(payload)}".encode("ascii")))


def verify_detached(jwk: dict[str, Any], protected: str, payload: bytes, signature: str) -> dict[str, Any]:
    """Check a detached JWS against a JSON Web Key; returns the protected header."""
    try:
        header = json.loads(b64url_decode(protected))
    except ValueError as exc:
        raise TokenError("the signature's header cannot be read") from exc
    _verify(str(header.get("alg")), public_key_from_jwk(jwk), f"{protected}.{b64url(payload)}".encode("ascii"), b64url_decode(signature))
    return header


# ---------------------------------------------------------------------------------------------- tokens
def unverified(token: str) -> tuple[dict[str, Any], dict[str, Any]]:
    """The header and claims of a token as written, before anything is checked (to find the key that signed it)."""
    try:
        head, body, _sig = token.split(".")
        header, claims = json.loads(b64url_decode(head)), json.loads(b64url_decode(body))
    except (ValueError, AttributeError) as exc:
        raise TokenError("that is not a signed token") from exc
    if not isinstance(header, dict) or not isinstance(claims, dict):
        raise TokenError("that is not a signed token")
    return header, claims


def verify_token(token: str, keys: Iterable[dict[str, Any]] | Callable[[str | None], Iterable[dict[str, Any]]], *, issuer: str, audience: str,
                 nonce: str | None = None, leeway: float = 60, now: float | None = None,
                 algorithms: Iterable[str] = ALGORITHMS) -> dict[str, Any]:
    """The claims of a token, once it is proven to be the issuer's, for this audience, and in date. `keys` is the
    issuer's key set (JSON Web Keys), or a function from the token's key id to it."""
    header, claims = unverified(token)
    alg = str(header.get("alg") or "")
    if alg not in tuple(algorithms) or alg not in ALGORITHMS:
        raise TokenError(f"tokens signed with '{alg or 'nothing'}' are not accepted")
    kid = header.get("kid")
    candidates = [k for k in (keys(kid) if callable(keys) else keys) if isinstance(k, dict) and (not kid or k.get("kid") in (None, kid))
                  and k.get("use", "sig") == "sig"]
    if not candidates:
        raise TokenError("the provider has published no key for this token")
    head, body, sig = token.split(".")
    problem: TokenError | None = None
    for jwk in candidates:
        try:
            _verify(alg, public_key_from_jwk(jwk), f"{head}.{body}".encode("ascii"), b64url_decode(sig))
            problem = None
            break
        except TokenError as exc:
            problem = exc
    if problem is not None:
        raise problem
    moment = time.time() if now is None else now
    if str(claims.get("iss") or "").rstrip("/") != issuer.rstrip("/"):
        raise TokenError("the token was not issued by the configured provider")
    aud = claims.get("aud")
    if audience not in (aud if isinstance(aud, list) else [aud]) or claims.get("azp") not in (None, audience):   # azp: the party it was issued to
        raise TokenError("the token was issued for another application")
    try:
        if float(claims["exp"]) < moment - leeway:
            raise TokenError("the token has expired")
        if "nbf" in claims and float(claims["nbf"]) > moment + leeway:
            raise TokenError("the token is not valid yet")
        if "iat" in claims and float(claims["iat"]) > moment + leeway:
            raise TokenError("the token is dated in the future")
    except (KeyError, TypeError, ValueError) as exc:
        if isinstance(exc, TokenError):
            raise
        raise TokenError("the token carries no usable expiry") from exc
    if nonce is not None and claims.get("nonce") != nonce:
        raise TokenError("the token does not belong to this sign-in")
    return claims


# ---------------------------------------------------------------------------------------------- canonical JSON
def canonical(value: Any) -> str:
    """RFC 8785 canonical JSON for a document of strings, booleans, null, whole numbers, lists and objects: no spaces,
    members ordered by their names in UTF-16, text as it is. A number with a fraction has no place in what this layer
    signs and is refused instead of being written in a form another implementation might not."""
    if value is None or isinstance(value, bool):
        return "null" if value is None else ("true" if value else "false")
    if isinstance(value, int):
        if abs(value) > 2**53 - 1:
            raise ValueError("a whole number beyond 2^53 cannot be written canonically")
        return str(value)
    if isinstance(value, float):
        if value.is_integer() and abs(value) <= 2**53 - 1:
            return str(int(value))
        raise ValueError("a number with a fraction cannot be written canonically here")
    if isinstance(value, str):
        return json.dumps(value, ensure_ascii=False)
    if isinstance(value, (list, tuple)):
        return "[" + ",".join(canonical(v) for v in value) + "]"
    if isinstance(value, dict):
        members = sorted(((str(k), v) for k, v in value.items()), key=lambda kv: kv[0].encode("utf-16-be"))
        return "{" + ",".join(json.dumps(k, ensure_ascii=False) + ":" + canonical(v) for k, v in members) + "}"
    raise TypeError(f"{type(value).__name__} has no canonical JSON form")
