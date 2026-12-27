import logging
import sys

import requests
from bs4 import BeautifulSoup

from src.phase2_finviz import _is_finviz_access_denied, _parse_finviz_tickers

LOGGER = logging.getLogger(__name__)

EXIT_FETCH_FAILED = 1
EXIT_UI_CHANGED = 2


def main() -> int:
    try:
        response = requests.get(
            "https://finviz.com/screener.ashx",
            params={"v": "111", "f": "cap_largeover", "o": "-marketcap"},
            timeout=30,
            headers={"User-Agent": "Mozilla/5.0"},
        )
        response.raise_for_status()
    except requests.RequestException as exc:
        LOGGER.error(
            "Finviz health check could not fetch the screener (%s).",
            type(exc).__name__,
        )
        return EXIT_FETCH_FAILED

    ticker_count = len(_parse_finviz_tickers(response.text or ""))
    if ticker_count == 0:
        page_text = BeautifulSoup(response.text or "", "html.parser").get_text(" ", strip=True)
        if _is_finviz_access_denied(page_text):
            LOGGER.error("Finviz health check encountered a bot challenge or access denial.")
            return EXIT_FETCH_FAILED
        LOGGER.error(
            "Finviz health check found no parseable tickers in the screener response."
        )
        return EXIT_UI_CHANGED

    LOGGER.info("Finviz health check passed: extracted %d ticker links.", ticker_count)
    return 0


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    sys.exit(main())
