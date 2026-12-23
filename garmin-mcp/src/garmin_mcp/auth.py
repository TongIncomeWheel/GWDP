"""Google sign-in, limited to the owner's verified email address."""

from __future__ import annotations

import logging
from typing import Any

import httpx2
from cryptography.fernet import Fernet
from fastmcp.server.auth import AccessToken
from fastmcp.server.auth.jwt_issuer import derive_jwt_key
from fastmcp.server.auth.providers.google import GoogleProvider
from google.cloud import firestore
from key_value.aio._utils.serialization import BasicSerializationAdapter
from key_value.aio.protocols.key_value import AsyncKeyValue
from key_value.aio.stores.firestore import FirestoreStore
from key_value.aio.stores.firestore.store import FirestoreV1KeySanitizationStrategy
from key_value.aio.wrappers.encryption import FernetEncryptionWrapper
from key_value.aio.wrappers.single_collection import SingleCollectionWrapper
from mcp.server.auth.provider import AuthorizationCode, TokenError
from mcp.shared.auth import OAuthClientInformationFull, OAuthToken

from .config import Settings

log = logging.getLogger("garmin_mcp.auth")

SCOPES = ["openid", "https://www.googleapis.com/auth/userinfo.email"]
COLLECTION = "oauth-state"
DAY = 24 * 3600


def is_allowed(token: AccessToken | None, allowed: frozenset[str]) -> bool:
    """True only for a verified email on the list. An empty list allows nobody."""
    claims = (token.claims if token else None) or {}
    email, verified = claims.get("email"), claims.get("email_verified")
    # Google's tokeninfo sends "true" or "false" as text, and the text "false" is truthy in Python,
    # so only these two exact values count as verified.
    if verified is not True and verified != "true":
        return False
    return isinstance(email, str) and email.strip().lower() in allowed


class OwnerOnlyGoogleProvider(GoogleProvider):
    """GoogleProvider that also checks the allowlist, at sign-in and again on every request."""

    def __init__(self, *, allowed_emails: frozenset[str], **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self._allowed_emails = allowed_emails

    async def load_access_token(self, token: str) -> AccessToken | None:  # type: ignore[override]
        access = await super().load_access_token(token)
        if access is None:
            return None
        if not is_allowed(access, self._allowed_emails):
            log.warning("request denied: signed-in account is not on the allowlist")
            return None
        return access

    async def exchange_authorization_code(
        self, client: OAuthClientInformationFull, authorization_code: AuthorizationCode
    ) -> OAuthToken:
        """Refuse a stranger before any lasting sign-in record is made for them."""
        stored = await self._code_store.get(key=authorization_code.code)
        google_token = stored.idp_tokens.get("access_token") if stored else None
        access = await self._token_validator.verify_token(google_token) if google_token else None
        if not is_allowed(access, self._allowed_emails):
            await self._code_store.delete(key=authorization_code.code)
            log.warning("sign-in denied: account is not on the allowlist")
            raise TokenError("invalid_grant", "This Google account may not use this server.")
        return await super().exchange_authorization_code(client, authorization_code)


class ExpiringFirestoreStore(FirestoreStore):
    """FirestoreStore that saves expires_at as a real timestamp, which Firestore's own clean-up needs."""

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(key_sanitization_strategy=FirestoreV1KeySanitizationStrategy(), **kwargs)
        self._serialization_adapter = BasicSerializationAdapter(date_format="datetime", value_format="string")


def encrypted_store(settings: Settings, client: firestore.AsyncClient | None = None) -> AsyncKeyValue:
    """OAuth state in Firestore. Values are encrypted here, before they leave this process."""
    client = client or firestore.AsyncClient(
        project=settings.firestore_project, database=settings.firestore_database
    )
    key = derive_jwt_key(
        high_entropy_material=settings.storage_encryption_key, salt="garmin-mcp-oauth-storage"
    )
    return FernetEncryptionWrapper(
        # One collection, so that one clean-up rule covers everything.
        SingleCollectionWrapper(ExpiringFirestoreStore(client=client), single_collection=COLLECTION),
        fernet=Fernet(key),
        # After a key change old records count as missing, so the owner just signs in again.
        raise_on_decryption_error=False,
    )


def build_auth(
    settings: Settings, store: AsyncKeyValue, http_client: httpx2.AsyncClient | None = None
) -> OwnerOnlyGoogleProvider:
    if not settings.allowed_emails:
        log.error("ALLOWED_EMAILS is empty, so nobody can use this server")
    return OwnerOnlyGoogleProvider(
        allowed_emails=settings.allowed_emails,
        client_id=settings.google_client_id,
        client_secret=settings.google_client_secret,
        base_url=settings.base_url,
        required_scopes=SCOPES,
        allowed_client_redirect_uris=list(settings.allowed_redirect_uris),
        client_storage=store,
        jwt_signing_key=settings.jwt_signing_key,
        require_authorization_consent=True,
        extra_authorize_params={"prompt": "consent select_account"},
        # Google is asked again at least once a minute. The allowlist is checked on every request.
        cache_ttl_seconds=60,
        max_cache_size=100,
        # Gemini and Claude both register themselves, so fetching client documents from the web is off.
        enable_cimd=False,
        # An app that is never used again is forgotten. Each sign-in or renewal restarts this.
        client_registration_ttl_seconds=180 * DAY,
        fallback_refresh_token_expiry_seconds=180 * DAY,
        http_client=http_client,
    )
