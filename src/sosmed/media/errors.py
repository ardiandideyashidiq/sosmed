"""Typed errors. The bot layer can map these to user-friendly messages."""


class MediaError(Exception):
    """Base class for every error raised by this library."""


class UnsupportedPlatform(MediaError, ValueError):
    pass


class FetchError(MediaError):
    """An HTTP request failed or returned an unexpected payload."""


class AuthRequired(MediaError):
    """A higher credential tier is needed (cookies or OAuth)."""

    def __init__(self, tier: str, reason: str = "") -> None:
        self.tier = tier
        self.reason = reason
        super().__init__(f"authentication required ({tier}): {reason}")


class ResolverFailed(MediaError):
    """One resolver failed; the registry may try the next one."""

    def __init__(self, resolver: str, reason: str, cause: Exception | None = None) -> None:
        self.resolver = resolver
        self.reason = reason
        self.cause = cause
        super().__init__(f"{resolver}: {reason}")


class MediaNotFound(MediaError):
    pass
