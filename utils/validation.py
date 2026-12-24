"""
Input validation utilities for webhook-mcp-server.

Provides secure validation functions to prevent injection attacks,
ensure data integrity, and handle edge cases safely.
"""

from __future__ import annotations

import re
from uuid import UUID


class ValidationError(ValueError):
    """Raised when validation fails."""
    pass


def validate_webhook_token(token: str) -> None:
    """Validate webhook token is a valid UUID format.
    
    Args:
        token: Webhook UUID token
        
    Raises:
        ValidationError: If token is not a valid UUID
        
    Example:
        >>> validate_webhook_token("550e8400-e29b-41d4-a716-446655440000")
        >>> validate_webhook_token("invalid")  # Raises ValidationError
    """
    if not token or not isinstance(token, str):
        raise ValidationError("Webhook token must be a non-empty string")
    
    try:
        UUID(token)
    except (ValueError, AttributeError) as e:
        raise ValidationError(
            f"Invalid webhook token format. Expected UUID, got: {token[:20]}..."
        ) from e


def validate_positive_int(
    value: int,
    name: str,
    min_val: int = 0,
    max_val: int | None = None,
) -> None:
    """Validate integer is positive and within bounds.
    
    Args:
        value: Integer value to validate
        name: Parameter name for error messages
        min_val: Minimum allowed value (inclusive)
        max_val: Maximum allowed value (inclusive), None for no limit
        
    Raises:
        ValidationError: If value is out of range
        
    Example:
        >>> validate_positive_int(10, "timeout", min_val=1, max_val=30)
        >>> validate_positive_int(-1, "timeout")  # Raises ValidationError
    """
    if not isinstance(value, int):
        raise ValidationError(f"{name} must be an integer, got {type(value).__name__}")
    
    if value < min_val:
        raise ValidationError(f"{name} must be >= {min_val}, got {value}")
    
    if max_val is not None and value > max_val:
        raise ValidationError(f"{name} must be <= {max_val}, got {value}")


def validate_http_status_code(status: int) -> None:
    """Validate HTTP status code is in valid range.

    webhook.site also takes 100 to 199, but no answer can end with one of those: the caller gets a 502
    or a closed connection (seen live).

    Args:
        status: HTTP status code

    Raises:
        ValidationError: If status code is invalid
    """
    if not 200 <= status <= 599:
        raise ValidationError(f"HTTP status code must be 200-599, got {status}")


def validate_alias(alias: str) -> None:
    """Validate webhook alias format.
    
    Args:
        alias: Webhook alias (subdomain)
        
    Raises:
        ValidationError: If alias format is invalid
        
    Rules:
        - Length: 3-32 characters
        - Characters: alphanumeric, hyphens, underscores only
        - Cannot start/end with hyphen
    """
    if not isinstance(alias, str):
        raise ValidationError("Alias must be a string")
    
    if not 3 <= len(alias) <= 32:
        raise ValidationError(
            f"Alias length must be 3-32 characters, got {len(alias)}"
        )
    
    # Alphanumeric, hyphen, underscore only
    if not re.match(r'^[a-zA-Z0-9_-]+$', alias):
        raise ValidationError(
            "Alias can only contain letters, numbers, hyphens, and underscores"
        )
    
    # Cannot start or end with hyphen
    if alias.startswith('-') or alias.endswith('-'):
        raise ValidationError("Alias cannot start or end with a hyphen")


def validate_expiry(expiry: int) -> None:
    """Validate webhook expiry time.

    Args:
        expiry: Expiry time in seconds

    Raises:
        ValidationError: If expiry is invalid

    Rules:
        - Maximum: 604800 seconds (7 days)
        - Minimum: 0 (no expiry)
    """
    validate_positive_int(expiry, "expiry", min_val=0, max_val=604800)


def validate_request_limit(request_limit: int) -> None:
    """Validate a token's request history size (0 stores nothing).

    The API accepted 20000 on a Pro account live, and Enterprise plans go up to
    100000, so only the plan's real ceiling (enforced by the API) applies.
    """
    validate_positive_int(request_limit, "request_limit", min_val=0, max_val=100000)


MAX_NOTE_LENGTH = 10000


def validate_note(note: str) -> None:
    """Request notes are capped at 10000 characters (API validation, seen live)."""
    if len(note) > MAX_NOTE_LENGTH:
        raise ValidationError(f"note may not be longer than {MAX_NOTE_LENGTH} characters, got {len(note)}")


def validate_listen(listen: int) -> None:
    """Validate the Set Response listen window (0 disables, max 10 seconds)."""
    validate_positive_int(listen, "listen", min_val=0, max_val=10)


def validate_int_id(value: int, name: str) -> None:
    """Validate a numeric webhook.site resource id (group, template, schedule, user...)."""
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ValidationError(f"{name} must be a positive integer id, got {value!r}")


def validate_page(page: int, per_page: int | None = None) -> None:
    """Validate pagination inputs (page >= 1, per_page 1-100)."""
    validate_positive_int(page, "page", min_val=1)
    if per_page is not None:
        validate_positive_int(per_page, "per_page", min_val=1, max_val=100)


def resolve_default_expiry(raw: str | None) -> int | None:
    """Parse WEBHOOK_SITE_DEFAULT_EXPIRY (seconds). Blank means no default expiry."""
    if raw is None or not raw.strip():
        return None
    try:
        value = int(raw.strip())
    except ValueError as exc:
        raise ValueError("WEBHOOK_SITE_DEFAULT_EXPIRY must be a whole number of seconds") from exc
    try:
        validate_expiry(value)
    except ValidationError as exc:
        raise ValueError(f"WEBHOOK_SITE_DEFAULT_EXPIRY: {exc}") from exc
    return value or None


ALIAS_PATTERN = re.compile(r"^[a-zA-Z0-9_-]{3,32}$")
# webhook.site tokens are always the dashed form; 32 bare hex characters is a valid alias.
_UUID = re.compile(r"[0-9a-fA-F]{8}-(?:[0-9a-fA-F]{4}-){3}[0-9a-fA-F]{12}")
UUID_PATTERN = re.compile(f"^{_UUID.pattern}$")
_TOKEN_HOSTS = ("webhook.site", "emailhook.site", "dnshook.site", "email.webhook.site")


def looks_like_uuid(value: str) -> bool:
    return isinstance(value, str) and UUID_PATTERN.match(value) is not None


def looks_like_alias(value: str) -> bool:
    """Alias format accepted by the API: 3-32 letters, digits, - or _ (underscores since 2025-05)."""
    return bool(value) and ALIAS_PATTERN.match(value) is not None and not looks_like_uuid(value)


def extract_token_reference(value: str) -> str:
    """Pull the token UUID or alias out of the forms people paste.

    Accepts the bare value, https://webhook.site/{id}[/path], the links of the web app
    (/#!/view/{id}) and the API (/token/{id}), the subdomain form https://{id}.webhook.site,
    {id}@emailhook.site (or @email.webhook.site) and {id}.dnshook.site. Anything else is
    returned unchanged for validation.
    """
    if not isinstance(value, str):
        return value
    text = value.strip()
    if "://" in text:
        rest = text.split("://", 1)[1]
        host, _, path = rest.partition("/")
        host = host.split(":")[0].lower()
        if host in _TOKEN_HOSTS:
            first = re.split("[/?#]", path, maxsplit=1)[0]
            uuid = _UUID.search(path) if first in ("", "token") else None
            return uuid[0] if uuid else first
        for suffix in _TOKEN_HOSTS:
            if host.endswith("." + suffix):
                # the token is the label right before the site domain; DNSHook
                # lookups carry extra labels in front of it
                return host[: -len(suffix) - 1].rsplit(".", 1)[-1]
        return text
    if "@" in text:
        local, _, domain = text.rpartition("@")
        if domain.lower().rstrip(">") in _TOKEN_HOSTS:
            return local.split()[-1].lstrip("<") if local.strip() else local
        return text
    lowered = text.lower()
    for suffix in _TOKEN_HOSTS:
        if lowered.endswith("." + suffix):
            return text[: -len(suffix) - 1].rsplit(".", 1)[-1]
    return text
