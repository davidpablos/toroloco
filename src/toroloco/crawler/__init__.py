"""Core crawler subsystems: fetcher, parser, politeness, and async worker engine."""

from toroloco.crawler.engine import CrawlerEngine
from toroloco.crawler.fetcher import Fetcher, TorHttpFetcher
from toroloco.crawler.parser import HtmlParser
from toroloco.crawler.politeness import PolitenessManager

__all__ = ["CrawlerEngine", "Fetcher", "HtmlParser", "PolitenessManager", "TorHttpFetcher"]
