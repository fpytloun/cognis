"""JWT auth provider using ES256."""

from __future__ import annotations

import base64
import hashlib
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec
from jose import JWTError, jwt

from cognis.models.config import ProviderHealth
from cognis.providers.memory.evidence import (
    EvidenceBody,
    UserEventRememberRequest,
    canonical_request_hash,
    derive_evidence_root,
    evidence_body_dict,
    user_event_request_hash,
)


def _b64url_uint(value: int) -> str:
    data = value.to_bytes(32, "big")
    return base64.urlsafe_b64encode(data).decode().rstrip("=")


class JWTAuthProvider:
    """Sign and verify user, refresh, service, and exchange tokens."""

    def __init__(
        self, private_key_path: Path, public_key_path: Path, token_ttl_seconds: int = 3600
    ) -> None:
        self.private_key_path = private_key_path
        self.public_key_path = public_key_path
        self.token_ttl_seconds = token_ttl_seconds
        self.refresh_ttl_seconds = 7 * 24 * 60 * 60
        self.exchange_ttl_seconds = 60
        self._revoked_jtis: set[str] = set()
        self._used_exchange_jtis: set[str] = set()

        self._private_key = private_key_path.read_text(encoding="utf-8")
        self._public_key = public_key_path.read_text(encoding="utf-8")
        self._kid = hashlib.sha256(self._public_key.encode()).hexdigest()[:16]

    def _sign(
        self, claims: dict[str, Any], expires_in: int | None, *, issued_at_backdate: int = 0
    ) -> str:
        now = datetime.now(UTC)
        payload = {
            **claims,
            "iss": "cognis",
            "iat": int(now.timestamp()) - issued_at_backdate,
            "jti": uuid.uuid4().hex,
        }
        if expires_in is not None:
            payload["exp"] = int((now + timedelta(seconds=expires_in)).timestamp())
        return jwt.encode(payload, self._private_key, algorithm="ES256", headers={"kid": self._kid})

    def sign_access_token(
        self,
        subject: str,
        name: str | None,
        role: str,
        *,
        auth_version: int = 0,
        expires_in: int | None = None,
    ) -> str:
        return self._sign(
            {
                "sub": subject,
                "name": name,
                "role": role,
                "aud": ["cognis", "intaris", "mnemory"],
                "typ": "access",
                "authv": auth_version,
            },
            self.token_ttl_seconds if expires_in is None else expires_in,
        )

    def sign_refresh_token(self, subject: str) -> str:
        return self._sign(
            {"sub": subject, "aud": ["cognis"], "typ": "refresh"}, self.refresh_ttl_seconds
        )

    def sign_service_jwt(
        self,
        subject: str,
        agent_id: str,
        audience: list[str],
        *,
        agent_owner_email: str | None = None,
    ) -> str:
        payload: dict[str, Any] = {
            "sub": subject,
            "agent_id": agent_id,
            "aud": audience,
            "typ": "service",
        }
        if agent_owner_email and agent_owner_email != subject:
            payload["aow"] = agent_owner_email
        # Service peers may be a fraction of a second behind the issuer. Only
        # backdate issuance; expiry still uses actual time and the configured TTL.
        return self._sign(payload, self.token_ttl_seconds, issued_at_backdate=1)

    def sign_workflow_step_jwt(
        self,
        subject: str,
        agent_id: str,
        *,
        session_id: str,
        governing_execution_id: str,
        governing_snapshot_id: str,
        declaration_digest: str,
    ) -> str:
        """Mint a 60-second, Intaris-only controller declaration capability."""
        claims = {
            "sub": subject,
            "agent_id": agent_id,
            "session_id": session_id,
            "governing_execution_id": governing_execution_id,
            "governing_snapshot_id": governing_snapshot_id,
            "declaration_digest": declaration_digest,
        }
        if any(not isinstance(value, str) or not value.strip() for value in claims.values()):
            raise ValueError("Controller declaration bindings must be nonempty")
        return self._sign(
            {
                **claims,
                "aud": ["intaris"],
                "typ": "controller",
                "capabilities": ["intaris:controller_context"],
                "nbf": int(datetime.now(UTC).timestamp()),
            },
            60,
        )

    def sign_process_scope_jwt(
        self,
        subject: str,
        agent_id: str,
        *,
        session_id: str,
        process_scope_digest: str,
        workflow_claims: dict[str, str] | None = None,
    ) -> str:
        claims = {
            "sub": subject,
            "agent_id": agent_id,
            "session_id": session_id,
            "process_scope_digest": process_scope_digest,
        }
        if any(not isinstance(value, str) or not value.strip() for value in claims.values()):
            raise ValueError("Process lifecycle bindings must be nonempty")
        return self._sign(
            {
                **(workflow_claims or {}),
                **claims,
                "aud": ["intaris"],
                "typ": "controller",
                "capabilities": ["intaris:controller_context", "intaris:process_lifecycle"],
                "nbf": int(datetime.now(UTC).timestamp()),
            },
            60,
        )

    def sign_evidence_jwt(
        self,
        body: EvidenceBody,
        *,
        now: datetime | float | None = None,
    ) -> str:
        """Mint a 60-second, route-confined Mnemory user-event JWT."""
        return self._sign_user_event_jwt(
            body,
            scope="mnemory:evidence",
            request_hash=canonical_request_hash(body),
            now=now,
        )

    def sign_user_event_jwt(
        self,
        body: EvidenceBody,
        *,
        now: datetime | float | None = None,
    ) -> str:
        """Mint a 60-second JWT for shared trusted user-event ingestion."""
        validated_body = UserEventRememberRequest.model_validate(evidence_body_dict(body))
        return self._sign_user_event_jwt(
            validated_body,
            scope="mnemory:remember:user",
            request_hash=user_event_request_hash(validated_body),
            now=now,
        )

    def _sign_user_event_jwt(
        self,
        body: EvidenceBody,
        *,
        scope: str,
        request_hash: str,
        now: datetime | float | None,
    ) -> str:
        """Mint one body-bound Mnemory user-event JWT."""
        body_dict = evidence_body_dict(body)
        actor = body_dict["actor"]
        event = body_dict["event"]
        issued_at = (
            int(now.timestamp())
            if isinstance(now, datetime)
            else int(now)
            if now is not None
            else int(datetime.now(UTC).timestamp())
        )
        subject = actor["user_id"]
        owner = actor["owner_id"]
        claims: dict[str, Any] = {
            "iss": "cognis",
            "aud": "mnemory",
            "typ": "user_event",
            "scope": scope,
            "evop": "remember",
            "ver": 1,
            "sub": subject,
            "aow": owner,
            "evt": event["id"],
            "event_hash": event["event_hash"],
            "request_hash": request_hash,
            "evidence_root": derive_evidence_root(body_dict),
            "cognis_session_id": event["cognis_session_id"],
            "conversation_id": event["conversation_id"],
            "turn_id": event["turn_id"],
            "jti": uuid.uuid4().hex,
            "iat": issued_at,
            "nbf": issued_at,
            "exp": issued_at + 60,
        }
        claims["aow"] = owner
        return jwt.encode(claims, self._private_key, algorithm="ES256", headers={"kid": self._kid})

    def sign_inference_companion_token(self, service: str, token_version: int) -> str:
        """Mint an installation credential, revocable through its persisted version.

        Like executor credentials, these do not expire. They are confined to
        inference and must never authenticate a human or companion API.
        """
        if service not in {"intaris", "mnemory"}:
            raise ValueError("Unsupported inference companion")
        return self._sign(
            {
                "sub": service,
                "aud": ["cognis-inference"],
                "typ": "inference_companion",
                "itv": token_version,
            },
            None,
        )

    def verify_inference_companion_token(self, token: str) -> dict[str, Any]:
        """Verify signature, audience, issuer and the route-confined token type."""
        claims = jwt.decode(
            token,
            self._public_key,
            algorithms=["ES256"],
            audience="cognis-inference",
            issuer="cognis",
        )
        if (
            claims.get("typ") != "inference_companion"
            or claims.get("sub") not in {"intaris", "mnemory"}
            or type(claims.get("itv")) is not int
            or claims.get("jti") in self._revoked_jtis
        ):
            raise JWTError("Invalid inference companion token")
        return claims

    def sign_executor_token(
        self,
        executor_id: str,
        ttl_seconds: int | None = None,
        *,
        token_version: int = 0,
    ) -> str:
        """Sign a revokable JWT for executor authentication.

        Remote executor tokens do not expire by default because stateless
        executors (for example Kubernetes pods) need stable credentials.
        They are revoked by bumping the persisted executor token version.
        Subprocess executors pass a short ``ttl_seconds`` because the
        controller mints those tokens on demand.
        """
        return self._sign(
            {
                "sub": executor_id,
                "aud": ["cognis-executor"],
                "typ": "executor",
                "etv": token_version,
            },
            ttl_seconds,
        )

    def sign_controller_jwt(self, owner_id: str, ttl_seconds: int = 30) -> str:
        """Sign a short-lived controller peer credential."""

        return self._sign(
            {
                "sub": owner_id,
                "aud": ["cognis-controller"],
                "typ": "controller",
            },
            ttl_seconds,
        )

    def verify_controller_jwt(self, token: str) -> dict[str, Any]:
        claims = self.verify_jwt(token, audience=["cognis-controller"])
        if claims.get("typ") != "controller":
            raise JWTError("Invalid controller token type")
        if claims.get("aud") != ["cognis-controller"]:
            raise JWTError("Invalid controller token audience")
        for name in ("sub", "jti", "iat", "exp"):
            if not claims.get(name):
                raise JWTError(f"Missing controller token claim: {name}")
        return claims

    def sign_exchange_token(self, subject: str, target: str) -> str:
        return self._sign(
            {"sub": subject, "aud": [target], "typ": "exchange", "target": target},
            self.exchange_ttl_seconds,
        )

    def verify_jwt(self, token: str, audience: list[str] | None = None) -> dict[str, Any]:
        options = {"verify_aud": audience is not None}
        audience_value = audience[0] if audience else None
        claims = jwt.decode(
            token,
            self._public_key,
            algorithms=["ES256"],
            audience=audience_value,
            issuer="cognis",
            options=options,
        )
        jti = claims.get("jti")
        if jti in self._revoked_jtis:
            raise JWTError("Token revoked")
        return claims

    def verify_executor_token(self, token: str) -> dict[str, Any]:
        """Verify an executor token, including legacy expired tokens.

        Executor tokens are revokable via the executor row's token version,
        so this verifier intentionally ignores ``exp`` for backward
        compatibility with 30-day tokens issued before executor tokens became
        non-expiring.  It must only be used for ``typ=executor`` tokens.
        """
        claims = jwt.decode(
            token,
            self._public_key,
            algorithms=["ES256"],
            audience="cognis-executor",
            issuer="cognis",
            options={"verify_aud": True, "verify_exp": False},
        )
        if claims.get("typ") != "executor":
            raise JWTError("Invalid token type")
        jti = claims.get("jti")
        if jti in self._revoked_jtis:
            raise JWTError("Token revoked")
        return claims

    def revoke_token(self, jti: str) -> None:
        self._revoked_jtis.add(jti)

    def consume_exchange_token(self, jti: str) -> bool:
        if jti in self._used_exchange_jtis:
            return False
        self._used_exchange_jtis.add(jti)
        return True

    def jwks(self) -> dict[str, Any]:
        public_key = serialization.load_pem_public_key(self._public_key.encode())
        if not isinstance(public_key, ec.EllipticCurvePublicKey):
            raise TypeError("Public key is not an EC key")
        numbers = public_key.public_numbers()
        return {
            "keys": [
                {
                    "kty": "EC",
                    "crv": "P-256",
                    "use": "sig",
                    "alg": "ES256",
                    "kid": self._kid,
                    "x": _b64url_uint(numbers.x),
                    "y": _b64url_uint(numbers.y),
                }
            ]
        }

    async def health(self) -> ProviderHealth:
        return ProviderHealth(name="auth", status="healthy", details={"kid": self._kid})
