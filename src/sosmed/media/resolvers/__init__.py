from .facebook import FacebookResolver
from .facebook_marketplace import FacebookMarketplaceResolver
from .instagram import InstagramResolver
from .reddit import RedditResolver
from .tiktok import TikTokResolver
from .x import XResolver
from .youtube import YouTubeResolver

ALL_RESOLVERS = [
    YouTubeResolver(),
    FacebookMarketplaceResolver(),
    FacebookResolver(),
    InstagramResolver(),
    TikTokResolver(),
    RedditResolver(),
    XResolver(),
]

__all__ = [
    "ALL_RESOLVERS",
    "FacebookMarketplaceResolver",
    "FacebookResolver",
    "InstagramResolver",
    "RedditResolver",
    "TikTokResolver",
    "XResolver",
    "YouTubeResolver",
]
