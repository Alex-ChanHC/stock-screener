import logging
import re
import time
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import List
from urllib.parse import parse_qs, urljoin, urlsplit

import pandas as pd
import requests
import yfinance as yf
from bs4 import BeautifulSoup

from src.screening_config import get_screening_config

LOGGER = logging.getLogger(__name__)

REQUEST_DELAY_SECONDS = 5
MAX_REQUEST_ATTEMPTS = 3
MAX_RETRY_DELAY_SECONDS = 300


class FinvizRequestError(RuntimeError):
    """Raised when Finviz could not be reached or refused the request."""


class FinvizAccessError(FinvizRequestError):
    """Raised when Finviz refuses access or requires an excessive cooldown."""


class FinvizRateLimitError(FinvizAccessError):
    """Raised when Finviz rate limits a request or requires an excessive cooldown."""

    def __init__(self, message: str, partial_tickers=None):
        super().__init__(message)
        self.partial_tickers = list(partial_tickers or [])


class PriceHistoryError(RuntimeError):
    """Raised when a candidate cannot be evaluated due to unavailable price history."""


def _retry_delay(response, attempt: int) -> float | None:
    delay = REQUEST_DELAY_SECONDS * (2 ** (attempt - 1))
    retry_after = response.headers.get("Retry-After") if response is not None else None
    if retry_after:
        if retry_after.isascii() and retry_after.isdigit():
            if len(retry_after) > 5:
                return None
            delay = max(delay, int(retry_after))
        else:
            try:
                date = parsedate_to_datetime(retry_after)
                if date.tzinfo is None:
                    date = date.replace(tzinfo=timezone.utc)
                delay = max(delay, (date - datetime.now(timezone.utc)).total_seconds())
            except (TypeError, ValueError, OverflowError):
                LOGGER.warning("Ignoring invalid Finviz Retry-After header: %r", retry_after)
    if delay > MAX_RETRY_DELAY_SECONDS:
        return None
    return delay


def _get_finviz_page(url: str, **kwargs):
    for attempt in range(1, MAX_REQUEST_ATTEMPTS + 1):
        response = None
        try:
            response = requests.get(url, timeout=20, headers={"User-Agent": "Mozilla/5.0"}, **kwargs)
            response.raise_for_status()
            return response
        except requests.RequestException as exc:
            response = exc.response if exc.response is not None else response
            status = response.status_code if response is not None else None
            retryable = (
                status in (429, 500, 502, 503, 504)
                or isinstance(exc, (requests.Timeout, requests.ConnectionError))
            )
            delay = _retry_delay(response, attempt) if retryable else None
            if retryable and attempt < MAX_REQUEST_ATTEMPTS and delay is not None:
                LOGGER.warning(
                    "Finviz request failed (%s, HTTP %s); retrying in %.1f seconds (attempt %d/%d).",
                    type(exc).__name__, status, delay, attempt + 1, MAX_REQUEST_ATTEMPTS,
                )
                time.sleep(delay)
                continue
            if status == 429:
                error_type = FinvizRateLimitError
            elif status == 403 or (retryable and delay is None):
                error_type = FinvizAccessError
            else:
                error_type = FinvizRequestError
            raise error_type(f"Finviz request failed ({type(exc).__name__}, HTTP {status}).") from exc


def _sector_token(sector: str) -> str:
    configured_sector = next(
        (
            finviz_token
            for sector_name, finviz_token in get_screening_config().sector_map.values()
            if sector_name == sector
        ),
        None,
    )
    return configured_sector or sector.lower().replace(" ", "")


def _finviz_filters(sector: str) -> str:
    """Build Finviz filters for the sector and available fundamental criteria."""
    selectors = get_screening_config().finviz_filters
    return ",".join((f"sec_{_sector_token(sector)}", *selectors))


def _fetch_tickers_via_url(sector: str) -> List[str]:
    """Query Finviz and extract tickers matching its supported fundamental filters."""
    filters = _finviz_filters(sector)
    tickers = []
    seen_tickers = set()
    seen_page_urls = set()
    next_page_url = None
    page_count = 0

    while True:
        try:
            if next_page_url:
                if next_page_url in seen_page_urls:
                    LOGGER.error(
                        "Finviz pagination loop detected for sector %s after %d pages.",
                        sector,
                        page_count,
                    )
                    return []
                seen_page_urls.add(next_page_url)
                time.sleep(REQUEST_DELAY_SECONDS)
                response = _get_finviz_page(next_page_url)
            else:
                response = _get_finviz_page(
                    "https://finviz.com/screener.ashx",
                    params={"v": "111", "f": filters, "o": "-marketcap"},
                )
        except FinvizRateLimitError as exc:
            if tickers:
                exc.partial_tickers = list(tickers)
            LOGGER.warning(
                "Finviz request failed for sector %s on page %d with filters %s "
                "(%s: %s); preserving partial results from this sector.",
                sector,
                page_count + 1,
                filters,
                type(exc).__name__,
                exc,
            )
            raise
        except FinvizRequestError as exc:
            LOGGER.warning(
                "Finviz request failed for sector %s on page %d with filters %s "
                "(%s: %s); discarding partial results.",
                sector,
                page_count + 1,
                filters,
                type(exc).__name__,
                exc,
            )
            raise

        page_count += 1
        response_text = response.text or ""
        for ticker in _parse_finviz_tickers(response_text):
            if ticker not in seen_tickers:
                seen_tickers.add(ticker)
                tickers.append(ticker)

        soup = BeautifulSoup(response_text, "html.parser")
        next_link = soup.select_one("a.screener-pages.is-next[href]")
        next_page_url = (
            urljoin("https://finviz.com/", next_link["href"])
            if next_link is not None
            else None
        )
        if next_page_url is None:
            break

    if not tickers:
        response_text = response.text or ""
        soup = BeautifulSoup(response_text, "html.parser")
        page_title = soup.title.get_text(" ", strip=True) if soup.title else "(no title)"
        title = page_title[:160]
        visible_text = soup.get_text(" ", strip=True).casefold()
        page_text = f"{title.casefold()} {visible_text}"
        if any(
            marker in page_text
            for marker in ("captcha", "verify you are human", "access denied", "unusual traffic")
        ):
            page_type = "possible bot challenge or access denial"
        elif "no stocks match" in page_text or "no results" in page_text:
            page_type = "screener reports no matches"
        elif not response_text.strip():
            page_type = "empty response"
        else:
            page_type = "unrecognized page format"
        LOGGER.warning(
            "Finviz returned zero tickers for sector %s. Page type: %s; title: %r; "
            "HTTP %s; response length: %d; filters: %s.",
            sector,
            page_type,
            title,
            response.status_code,
            len(response_text),
            filters,
        )
    else:
        LOGGER.info(
            "Finviz returned %d unique tickers across %d page(s) for sector %s: %s",
            len(tickers),
            page_count,
            sector,
            ", ".join(tickers),
        )
    return tickers


def _parse_finviz_tickers(response_text: str) -> List[str]:
    """Extract ticker query parameters from legacy and current Finviz stock links."""
    soup = BeautifulSoup(response_text, "html.parser")
    tickers = []
    for anchor in soup.select("a[href]"):
        href = anchor.get("href", "")
        parsed_url = urlsplit(href)
        route = parsed_url.path.rstrip("/").rsplit("/", 1)[-1].casefold()
        if route not in {"stock", "quote", "quote.ashx"}:
            continue
        ticker_values = parse_qs(parsed_url.query).get("t", [])
        if ticker_values and re.fullmatch(r"[A-Z0-9.\-]{1,10}", ticker_values[0]):
            tickers.append(ticker_values[0])
    if not tickers:
        tickers = re.findall(
            r"""data-boxover-ticker=["']([A-Z0-9.\-]{1,10})["']""",
            response_text,
        )
    return list(dict.fromkeys(tickers))


def _passes_price_and_moving_average_filters(ticker: str) -> bool:
    """Check exact price-to-52-week-range and simple-moving-average conditions."""
    config = get_screening_config()
    try:
        history = yf.Ticker(ticker).history(
            period="2y",
            interval="1d",
            auto_adjust=True,
        )
    except Exception as exc:  # pragma: no cover - data provider failure path
        raise PriceHistoryError(
            f"Could not retrieve price history for {ticker} ({type(exc).__name__})."
        ) from exc

    if (
        history is None
        or history.empty
        or len(history) < config.price_history_days
        or not {"Close", "High", "Low"}.issubset(history.columns)
    ):
        raise PriceHistoryError(f"Insufficient OHLC history for {ticker}.")

    year = history.tail(config.price_history_days)
    closes = pd.to_numeric(year["Close"], errors="coerce").dropna()
    highs = pd.to_numeric(year["High"], errors="coerce").dropna()
    lows = pd.to_numeric(year["Low"], errors="coerce").dropna()
    close_history = pd.to_numeric(history["Close"], errors="coerce").dropna()
    required_closes = max(config.sma_short_days, config.sma_long_days)
    if (
        len(closes) != config.price_history_days
        or len(highs) != config.price_history_days
        or len(lows) != config.price_history_days
        or len(close_history) < required_closes
    ):
        raise PriceHistoryError(
            f"Incomplete OHLC history for {ticker}: "
            f"close/high/low rows {len(closes)}/{len(highs)}/{len(lows)} "
            f"(required {config.price_history_days}); "
            f"total close rows {len(close_history)} "
            f"(required {required_closes})."
        )

    current_price = float(closes.iloc[-1])
    high_52w = float(highs.max())
    low_52w = float(lows.min())
    sma_short = float(close_history.tail(config.sma_short_days).mean())
    sma_long = float(close_history.tail(config.sma_long_days).mean())

    if low_52w <= 0 or high_52w <= 0:
        raise PriceHistoryError(f"Invalid 52-week high/low data for {ticker}.")

    checks = {
        "price above short moving average": current_price > sma_short,
        "price above configured 52-week-low distance": current_price
        >= low_52w * (1 + config.min_above_52w_low_pct),
        "price within configured 52-week-high distance": current_price
        >= high_52w * (1 - config.max_below_52w_high_pct),
        "short moving average above long moving average": sma_short > sma_long,
    }
    failed = [condition for condition, passes in checks.items() if not passes]
    if failed:
        LOGGER.info("%s excluded; failed price/average checks: %s.", ticker, ", ".join(failed))
        return False
    return True


def screen_stocks(sectors: List[str]) -> List[dict]:
    """Return unique passing ticker/sector pairs after local validations."""
    finviz_candidates: dict[str, str] = {}
    requested_sectors = 0
    failed_sectors = 0
    rate_limit_error = None
    for sector in sectors or []:
        if not sector:
            continue
        if requested_sectors:
            time.sleep(REQUEST_DELAY_SECONDS)
        requested_sectors += 1
        try:
            sector_tickers = _fetch_tickers_via_url(sector)
        except FinvizRateLimitError as exc:
            for ticker in exc.partial_tickers:
                if ticker:
                    finviz_candidates.setdefault(ticker, sector)
            if finviz_candidates:
                LOGGER.warning(
                    "Finviz rate limited the request for sector %s after %d successful "
                    "ticker(s); stopping remaining sector requests and using partial results. "
                    "Skipped sectors: %s. (%s)",
                    sector,
                    len(finviz_candidates),
                    ", ".join(sectors[requested_sectors - 1 :]) or "(none)",
                    exc,
                )
                rate_limit_error = exc
                break
            raise
        except FinvizAccessError:
            raise
        except FinvizRequestError:
            failed_sectors += 1
            continue
        for ticker in sector_tickers:
            if ticker:
                finviz_candidates.setdefault(ticker, sector)

    if requested_sectors and failed_sectors == requested_sectors:
        raise FinvizRequestError(
            f"Finviz requests failed for all {requested_sectors} sectors "
            "(blocked, rate limited, or unavailable)."
        )

    LOGGER.info("Finviz returned %d unique fundamental candidates.", len(finviz_candidates))
    if not finviz_candidates:
        LOGGER.warning(
            "Phase 2 has no tickers to validate. Review the per-sector Finviz diagnostics "
            "to distinguish zero screener matches from blocked or changed responses."
        )
    passing_tickers = []
    unavailable_history = 0
    for ticker, sector in finviz_candidates.items():
        try:
            passes = _passes_price_and_moving_average_filters(ticker)
        except PriceHistoryError as exc:
            unavailable_history += 1
            LOGGER.warning("%s Excluding ticker.", exc)
            continue
        if not passes:
            LOGGER.info("%s rejected by technical price/moving-average checks.", ticker)
            continue
        passing_tickers.append({"ticker": ticker, "sector": sector})

    if rate_limit_error and not passing_tickers:
        raise rate_limit_error
    if unavailable_history and not passing_tickers:
        raise PriceHistoryError(
            f"Price history was unavailable or incomplete for {unavailable_history} "
            f"of {len(finviz_candidates)} Finviz candidates; no candidates passed."
        )

    LOGGER.info(
        "%d/%d Finviz candidates passed the additional technical checks: %s",
        len(passing_tickers),
        len(finviz_candidates),
        ", ".join(item["ticker"] for item in passing_tickers) if passing_tickers else "(none)",
    )
    return passing_tickers
