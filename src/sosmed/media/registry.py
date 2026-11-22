"""Ordered resolver chain with a small per-resolver circuit breaker."""

from __future__ import annotations

import time
from dataclasses import dataclass

from .errors import AuthRequired, MediaError, MediaNotFound, ResolverFailed
from .logging import get_logger
from .models import MediaResult, Platform
from .resolvers.base import ResolveContext, Resolver

FAILURE_THRESHOLD = 3
COOLDOWN_SECONDS = 300


@dataclass
class _Health:
    failures: int = 0
    open_until: float = 0.0


class ResolverRegistry:
    def __init__(self, resolvers: list[Resolver] | None = None) -> None:
        from .resolvers import ALL_RESOLVERS

        self.resolvers = resolvers or list(ALL_RESOLVERS)
        self._health: dict[tuple[str, Platform], _Health] = {}
        self.log = get_logger()

    def chain(self, platform: Platform, allow_third_party: bool) -> list[Resolver]:
        chosen = [r for r in self.resolvers if platform in r.platforms]
        if not allow_third_party:
            chosen = [r for r in chosen if "fallback" not in r.name]
        return chosen

    async def resolve(self, ctx: ResolveContext) -> MediaResult:
        chain = self.chain(ctx.platform, ctx.request.allow_third_party)
        if not chain:
            raise MediaNotFound(f"no resolver for {ctx.platform.value}")
        last_auth: AuthRequired | None = None
        errors: list[str] = []

        for resolver in chain:
            key = (resolver.name, ctx.platform)
            health = self._health.setdefault(key, _Health())
            if health.open_until > time.monotonic():
                ctx.log.warning("resolver {} is cooling down, skipping", resolver.name)
                continue
            ctx.log = get_logger(ctx.platform.value, resolver.name)
            started = time.monotonic()
            try:
                result = await resolver.resolve(ctx)
            except AuthRequired as exc:
                last_auth = exc
                errors.append(f"{resolver.name}: {exc}")
                ctx.log.warning("resolver {} needs auth: {}", resolver.name, exc)
            except ResolverFailed as exc:
                errors.append(f"{resolver.name}: {exc}")
                ctx.log.warning("resolver {} failed: {}", resolver.name, exc)
                health.failures += 1
                if health.failures >= FAILURE_THRESHOLD:
                    health.open_until = time.monotonic() + COOLDOWN_SECONDS
                    ctx.log.warning("opening circuit for {} for {}s", resolver.name, COOLDOWN_SECONDS)
            except MediaError as exc:
                errors.append(f"{resolver.name}: {exc}")
                ctx.log.error("resolver {} raised {}: {}", resolver.name, type(exc).__name__, exc)
            else:
                if result:
                    health.failures = 0
                    health.open_until = 0.0
                    elapsed_ms = (time.monotonic() - started) * 1000
                    if result.resolve_ms == 0.0:
                        result.resolve_ms = elapsed_ms
                    ctx.log.info(
                        "resolved {} via {} ({} items, {:.0f}ms)",
                        ctx.platform.value,
                        resolver.name,
                        len(result.items) or len(result.urls),
                        elapsed_ms,
                    )
                    return result
                errors.append(f"{resolver.name}: returned no result")

        if last_auth:
            raise last_auth
        raise MediaNotFound("; ".join(errors) or "all resolvers failed")
