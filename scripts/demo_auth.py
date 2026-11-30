"""Auth0 access-token verification for the MCP HTTP server."""

import json
import os
from dataclasses import dataclass

import anyio
import jwt
from mcp.server.auth.provider import AccessToken
from pydantic import AnyHttpUrl, ValidationError

DEMO_SCOPE = "read:synthetic-report"
MCP_PATH = "/mcp"
INVITED_SUBJECTS_ENV = "GARMIN_LIVE_INVITED_SUBJECTS"


class DemoAuthConfigError(Exception):
    """A configuration error safe to show at startup."""


def required_https_url(name: str, path: str) -> AnyHttpUrl:
    value = os.environ.get(name, "")
    try:
        url = AnyHttpUrl(value)
    except ValidationError:
        raise DemoAuthConfigError(f"Set {name} to a canonical HTTPS URL ending in {path}.") from None
    if (
        url.scheme != "https" or url.path != path or str(url) != value
        or url.username is not None or url.password is not None
        or url.query is not None or url.fragment is not None
    ):
        raise DemoAuthConfigError(f"Set {name} to a canonical HTTPS URL ending in {path}.")
    return url


def valid_subject(subject: object) -> bool:
    if not isinstance(subject, str):
        return False
    provider, _, user_id = subject.partition("|")
    return bool(provider and user_id and not any(char.isspace() for char in subject))


@dataclass(frozen=True)
class DemoAuthConfig:
    resource: AnyHttpUrl
    issuer: AnyHttpUrl
    owner_subject: str
    invited_subjects: frozenset[str] = frozenset()

    @classmethod
    def from_environment(cls, *, allow_invited: bool = False):
        resource = required_https_url("GARMIN_DEMO_RESOURCE_URL", MCP_PATH)
        issuer = required_https_url("GARMIN_DEMO_AUTH0_ISSUER", "/")
        subject = os.environ.get("GARMIN_DEMO_OWNER_SUB", "")
        if not valid_subject(subject):
            raise DemoAuthConfigError("Set GARMIN_DEMO_OWNER_SUB to the owner's exact Auth0 user_id.")
        if not allow_invited:
            return cls(resource, issuer, subject)
        message = f"Set {INVITED_SUBJECTS_ENV} to a JSON array of invited Auth0 user IDs."
        try:
            invited = json.loads(os.environ.get(INVITED_SUBJECTS_ENV, "[]"))
        except (ValueError, RecursionError):
            raise DemoAuthConfigError(message) from None
        if not isinstance(invited, list) or any(
            not valid_subject(value) or not value.isprintable() for value in invited
        ):
            raise DemoAuthConfigError(message)
        return cls(resource, issuer, subject, frozenset(invited) - {subject})


class Auth0TokenVerifier:
    """Validate Auth0 RFC 9068 access tokens using only the configured issuer's JWKS."""

    def __init__(self, config: DemoAuthConfig):
        self.config = config
        self.keys = jwt.PyJWKClient(f"{config.issuer}.well-known/jwks.json", timeout=5)

    async def verify_token(self, token: str) -> AccessToken | None:
        # JWKS cache misses can make a blocking HTTPS request.
        return await anyio.to_thread.run_sync(self._verify, token)

    def _verify(self, token: str) -> AccessToken | None:
        try:
            header = jwt.get_unverified_header(token)
            if header.get("alg") != "RS256" or header.get("typ") not in ("at+jwt", "application/at+jwt"):
                return None
            if not isinstance(header.get("kid"), str) or not header["kid"]:
                return None
            key = self.keys.get_signing_key(header["kid"])
            claims = jwt.decode(
                token, key, algorithms=["RS256"],
                issuer=str(self.config.issuer), audience=str(self.config.resource),
                options={"require": ["iss", "aud", "exp", "iat", "sub", "client_id"]},
            )
        except (jwt.PyJWTError, ValueError, TypeError, OverflowError, OSError):
            # Provider errors and malformed tokens are rejected without logging their contents.
            return None

        client_id = claims["client_id"]
        subject = claims["sub"]
        scope = claims.get("scope", "")
        if not isinstance(subject, str) or not isinstance(client_id, str) or not client_id:
            return None
        if subject != self.config.owner_subject and subject not in self.config.invited_subjects:
            return None
        return AccessToken(
            token=token, client_id=client_id, resource=str(self.config.resource),
            scopes=scope.split() if isinstance(scope, str) else [],
            subject=subject, expires_at=int(claims["exp"]),
        )
