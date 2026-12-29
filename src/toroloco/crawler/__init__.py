"""Core crawler subsystems: fetcher, parser, politeness, Ahmia discoverer, and async engine."""

from toroloco.crawler.ahmia import AhmiaDiscoverer, DiscoveryResult
from toroloco.crawler.engine import CrawlerEngine
from toroloco.crawler.fetcher import Fetcher, TorHttpFetcher
from toroloco.crawler.parser import HtmlParser
from toroloco.crawler.politeness import PolitenessManager

__all__ = [
    "AhmiaDiscoverer",
    "CrawlerEngine",
    "DiscoveryResult",
    "Fetcher",
    "HtmlParser",
    "PolitenessManager",
    "TorHttpFetcher",
]
