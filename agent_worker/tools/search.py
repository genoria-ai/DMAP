"""Tavily-backed web search tool."""

import os
from typing import Literal, Sequence, Union

from dotenv import load_dotenv
from langchain_core.tools import tool
from tavily import TavilyClient

load_dotenv()
TAVILY_API_KEY = os.getenv("TAVILY_API_KEY", "")
if not TAVILY_API_KEY:
    import logging

    logging.warning("TAVILY_API_KEY is not configured; the web_search tool is unavailable.")


@tool
def web_search(
    query: str,
    search_depth: Literal["basic", "advanced"] = None,
    topic: Literal["general", "news", "finance"] = None,
    time_range: Literal["day", "week", "month", "year"] = None,
    start_date: str = None,
    end_date: str = None,
    days: int = None,
    max_results: int = None,
    include_domains: Sequence[str] = None,
    exclude_domains: Sequence[str] = None,
    include_answer: Union[bool, Literal["basic", "advanced"]] = None,
    include_raw_content: Union[bool, Literal["markdown", "text"]] = None,
    include_images: bool = None,
    timeout: float = 60,
    country: str = None,
    auto_parameters: bool = None,
    include_favicon: bool = None,
) -> dict:
    """Search public web pages for recent information.

    Args:
        query: Natural-language search query.
        search_depth: Search depth, balancing speed and recall.
        topic: Topic category Tavily should prioritize.
        time_range: Relative publication-time filter.
        start_date: Absolute start date in `YYYY-MM-DD` format.
        end_date: Absolute end date in `YYYY-MM-DD` format.
        days: Relative lookback in days when absolute dates are not used.
        max_results: Maximum number of results to return.
        include_domains: Optional domain allowlist.
        exclude_domains: Optional domain denylist.
        include_answer: Whether to generate a synthesized answer.
        include_raw_content: Whether to return raw page content.
        include_images: Whether to include matching images.
        timeout: Request timeout in seconds.
        country: Optional country code for localization.
        auto_parameters: Whether Tavily should tune parameters automatically.
        include_favicon: Whether to return site favicons.

    Returns:
        Tavily response payload. If the API key is missing, returns an error
        dictionary instead of raising so the agent can treat it as recoverable.
    """
    # https://docs.tavily.com/documentation/api-reference/endpoint/search
    if not TAVILY_API_KEY:
        return {
            "error": "TAVILY_API_KEY is not configured; web_search is currently unavailable."
        }
    tavily_client = TavilyClient(api_key=TAVILY_API_KEY)
    result: dict = tavily_client.search(
        query=query,
        search_depth=search_depth,
        topic=topic,
        time_range=time_range,
        start_date=start_date,
        end_date=end_date,
        days=days,
        max_results=max_results,
        include_domains=include_domains,
        exclude_domains=exclude_domains,
        include_answer=include_answer,
        include_raw_content=include_raw_content,
        include_images=include_images,
    )

    return result
