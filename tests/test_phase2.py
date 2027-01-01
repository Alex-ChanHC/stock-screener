import pandas as pd
import pytest
import requests

from src import phase2_finviz
from src.screening_config import get_screening_config


def test_finviz_filter_codes_match_supported_fundamental_rules():
    filters = phase2_finviz._finviz_filters("Communication Services").split(",")

    assert "sec_communicationservices" in filters
    assert tuple(filters[1:]) == get_screening_config().finviz_filters


def test_finviz_ticker_parser_handles_html_encoded_links_and_deduplicates():
    html = """
    <table>
      <tr><td><a href="/quote.ashx?t=NVDA&amp;ty= c&amp;p=d&amp;b=1">NVDA</a></td></tr>
      <tr><td><a href="/quote.ashx?t=NVDA">NVDA</a></td></tr>
      <tr><td><a href="stock?t=LLY&amp;ty=c&amp;p=d&amp;b=1">LLY</a></td></tr>
      <tr><td><a href="/quote?t=CVX&amp;b=1">CVX</a></td></tr>
      <tr><td><a href="/quote.ashx?t=BRK.B">BRK.B</a></td></tr>
    </table>
    """

    assert phase2_finviz._parse_finviz_tickers(html) == ["NVDA", "LLY", "CVX", "BRK.B"]


def test_finviz_empty_response_logs_diagnostic_page_details(monkeypatch, caplog):
    class FakeResponse:
        text = "<html><title>Access Denied</title><body>Verify you are human</body></html>"
        status_code = 200

        def raise_for_status(self):
            return None

    monkeypatch.setattr(phase2_finviz.requests, "get", lambda *_args, **_kwargs: FakeResponse())

    assert phase2_finviz._fetch_tickers_via_url("Technology") == []
    assert "possible bot challenge or access denial" in caplog.text
    assert "Access Denied" in caplog.text
    assert "response length:" in caplog.text
    assert "sec_technology" in caplog.text


def test_finviz_valid_page_is_not_mistaken_for_bot_challenge(monkeypatch, caplog):
    class FakeResponse:
        text = (
            "<html><title>Stock Screener</title>"
            "<script>const robotChallengeEnabled = false;</script>"
            '<a href="stock?t=LLY&amp;ty=c&amp;p=d&amp;b=1">LLY</a></html>'
        )
        status_code = 200

        def raise_for_status(self):
            return None

    monkeypatch.setattr(phase2_finviz.requests, "get", lambda *_args, **_kwargs: FakeResponse())
    caplog.set_level("INFO", logger="src.phase2_finviz")

    assert phase2_finviz._fetch_tickers_via_url("Healthcare") == ["LLY"]
    assert "possible bot challenge" not in caplog.text
    assert "Finviz returned 1 unique tickers" in caplog.text


def test_finviz_ticker_fetcher_collects_all_pages_and_deduplicates(monkeypatch, caplog):
    class FakeResponse:
        status_code = 200

        def __init__(self, text):
            self.text = text

        def raise_for_status(self):
            return None

    pages = [
        FakeResponse(
            '<a href="stock?t=AAA">AAA</a>'
            '<a class="screener-pages is-next" href="screener?v=111&amp;r=21">next</a>'
        ),
        FakeResponse('<a href="stock?t=AAA">AAA</a><a href="stock?t=BBB">BBB</a>'),
    ]
    requested_urls = []

    def fake_get(url, **_kwargs):
        requested_urls.append(url)
        return pages.pop(0)

    monkeypatch.setattr(phase2_finviz.requests, "get", fake_get)
    sleeps = []
    monkeypatch.setattr(phase2_finviz.time, "sleep", sleeps.append)
    caplog.set_level("INFO", logger="src.phase2_finviz")

    assert phase2_finviz._fetch_tickers_via_url("Technology") == ["AAA", "BBB"]
    assert len(requested_urls) == 2
    assert sleeps == [5]
    assert "across 2 page(s)" in caplog.text


def test_finviz_retries_rate_limit_with_retry_after(monkeypatch):
    limited = requests.Response()
    limited.status_code = 429
    limited.headers["Retry-After"] = "7"
    success = requests.Response()
    success.status_code = 200
    success._content = b'<a href="stock?t=AAA">AAA</a>'
    responses = iter([limited, success])
    sleeps = []
    monkeypatch.setattr(phase2_finviz.requests, "get", lambda *_a, **_kw: next(responses))
    monkeypatch.setattr(phase2_finviz.time, "sleep", sleeps.append)

    assert phase2_finviz._fetch_tickers_via_url("Technology") == ["AAA"]
    assert sleeps == [7]


def test_finviz_retries_temporary_network_errors_with_bounded_backoff(monkeypatch):
    attempts = []
    sleeps = []

    def timeout(*_args, **_kwargs):
        attempts.append(1)
        raise requests.Timeout("timeout")

    monkeypatch.setattr(phase2_finviz.requests, "get", timeout)
    monkeypatch.setattr(phase2_finviz.time, "sleep", sleeps.append)

    with pytest.raises(phase2_finviz.FinvizRequestError):
        phase2_finviz._fetch_tickers_via_url("Technology")
    assert len(attempts) == 3
    assert sleeps == [5, 10]


def test_finviz_stops_after_forbidden_without_requesting_other_sectors(monkeypatch):
    forbidden = requests.Response()
    forbidden.status_code = 403
    attempts = []
    monkeypatch.setattr(
        phase2_finviz.requests, "get",
        lambda *_a, **_kw: attempts.append(1) or forbidden,
    )
    monkeypatch.setattr(
        phase2_finviz.time, "sleep", lambda _seconds: pytest.fail("unexpected retry")
    )

    with pytest.raises(phase2_finviz.FinvizAccessError):
        phase2_finviz.screen_stocks(["Technology", "Healthcare"])
    assert len(attempts) == 1


def test_finviz_retries_rate_limit_before_cooldown_limit(monkeypatch):
    limited = requests.Response()
    limited.status_code = 429
    limited.headers["Retry-After"] = "120"
    success = requests.Response()
    success.status_code = 200
    success._content = b'<a href="stock?t=AAA">AAA</a>'
    responses = iter([limited, success])
    monkeypatch.setattr(phase2_finviz.requests, "get", lambda *_a, **_kw: next(responses))
    sleeps = []
    monkeypatch.setattr(phase2_finviz.time, "sleep", sleeps.append)

    assert phase2_finviz._fetch_tickers_via_url("Technology") == ["AAA"]
    assert sleeps == [120]


def test_finviz_does_not_retry_before_excessive_retry_after(monkeypatch):
    limited = requests.Response()
    limited.status_code = 429
    limited.headers["Retry-After"] = "301"
    monkeypatch.setattr(phase2_finviz.requests, "get", lambda *_a, **_kw: limited)
    monkeypatch.setattr(
        phase2_finviz.time, "sleep", lambda _seconds: pytest.fail("unexpected retry")
    )

    with pytest.raises(phase2_finviz.FinvizAccessError):
        phase2_finviz.screen_stocks(["Technology"])


@pytest.mark.parametrize("status", [500, 502, 503, 504])
@pytest.mark.parametrize("failure_attempt", [1, 3])
def test_finviz_excessive_server_cooldown_stops_remaining_sectors(
    monkeypatch, status, failure_attempt
):
    success = requests.Response()
    success.status_code = 200
    success._content = b'<a href="stock?t=AAA">AAA</a>'
    temporary = requests.Response()
    temporary.status_code = status
    cooldown = requests.Response()
    cooldown.status_code = status
    cooldown.headers["Retry-After"] = "301"
    responses = iter([success] + [temporary] * (failure_attempt - 1) + [cooldown])
    attempts = []
    sleeps = []

    def fake_get(*_args, **_kwargs):
        attempts.append(1)
        return next(responses)

    monkeypatch.setattr(phase2_finviz.requests, "get", fake_get)
    monkeypatch.setattr(phase2_finviz.time, "sleep", sleeps.append)
    monkeypatch.setattr(
        phase2_finviz, "_passes_price_and_moving_average_filters",
        lambda _ticker: pytest.fail("partial results must not be used"),
    )

    with pytest.raises(phase2_finviz.FinvizAccessError):
        phase2_finviz.screen_stocks(["Technology", "Healthcare", "Energy"])
    assert len(attempts) == 1 + failure_attempt
    assert sleeps == [5] + [5, 10][:failure_attempt - 1]


def test_finviz_rate_limit_keeps_successful_candidates_without_hammering(
    monkeypatch, caplog
):
    success = requests.Response()
    success.status_code = 200
    success._content = b'<a href="stock?t=AAA">AAA</a>'
    limited = requests.Response()
    limited.status_code = 429
    limited.headers["Retry-After"] = "301"
    responses = iter([success, limited])
    attempts = []

    def fake_get(*_args, **_kwargs):
        attempts.append(1)
        return next(responses)

    sleeps = []
    monkeypatch.setattr(phase2_finviz.requests, "get", fake_get)
    monkeypatch.setattr(phase2_finviz.time, "sleep", sleeps.append)
    monkeypatch.setattr(
        phase2_finviz, "_passes_price_and_moving_average_filters", lambda _ticker: True
    )

    assert phase2_finviz.screen_stocks(
        ["Technology", "Healthcare", "Energy"]
    ) == [{"ticker": "AAA", "sector": "Technology"}]
    assert len(attempts) == 2
    assert sleeps == [5]
    assert "using partial results" in caplog.text
    assert "Healthcare, Energy" in caplog.text


def test_finviz_rate_limit_keeps_candidates_from_completed_pages(monkeypatch):
    first_page = requests.Response()
    first_page.status_code = 200
    first_page._content = (
        b'<a href="stock?t=AAA">AAA</a>'
        b'<a class="screener-pages is-next" href="screener?r=21">next</a>'
    )
    limited = requests.Response()
    limited.status_code = 429
    limited.headers["Retry-After"] = "301"
    responses = iter([first_page, limited])
    monkeypatch.setattr(
        phase2_finviz.requests, "get", lambda *_args, **_kwargs: next(responses)
    )
    monkeypatch.setattr(phase2_finviz.time, "sleep", lambda _seconds: None)
    monkeypatch.setattr(
        phase2_finviz, "_passes_price_and_moving_average_filters", lambda _ticker: True
    )

    assert phase2_finviz.screen_stocks(["Technology", "Healthcare"]) == [
        {"ticker": "AAA", "sector": "Technology"}
    ]


def test_finviz_rate_limit_raises_when_no_partial_candidate_passes(monkeypatch):
    success = requests.Response()
    success.status_code = 200
    success._content = b'<a href="stock?t=AAA">AAA</a>'
    limited = requests.Response()
    limited.status_code = 429
    limited.headers["Retry-After"] = "301"
    responses = iter([success, limited])
    monkeypatch.setattr(
        phase2_finviz.requests, "get", lambda *_args, **_kwargs: next(responses)
    )
    monkeypatch.setattr(phase2_finviz.time, "sleep", lambda _seconds: None)
    monkeypatch.setattr(
        phase2_finviz, "_passes_price_and_moving_average_filters", lambda _ticker: False
    )

    with pytest.raises(phase2_finviz.FinvizRateLimitError):
        phase2_finviz.screen_stocks(["Technology", "Healthcare"])


def test_technical_filters_use_exact_price_and_moving_average_conditions(monkeypatch):
    index = pd.date_range("2024-01-01", periods=520, freq="D")
    closes = pd.Series([100.0 + value * 0.2 for value in range(520)], index=index)
    history = pd.DataFrame(
        {"Close": closes, "High": closes + 1.0, "Low": closes - 1.0},
        index=index,
    )
    monkeypatch.setattr(
        phase2_finviz.yf,
        "Ticker",
        lambda _ticker: type("FakeTicker", (), {"history": lambda *_args, **_kwargs: history})(),
    )

    assert phase2_finviz._passes_price_and_moving_average_filters("TEST") is True


def test_technical_filters_reject_price_more_than_25_percent_below_high(monkeypatch):
    index = pd.date_range("2024-01-01", periods=520, freq="D")
    closes = pd.Series([100.0 + value * 0.2 for value in range(520)], index=index)
    closes.iloc[-1] = 100.0
    history = pd.DataFrame(
        {"Close": closes, "High": closes + 1.0, "Low": closes - 1.0},
        index=index,
    )
    monkeypatch.setattr(
        phase2_finviz.yf,
        "Ticker",
        lambda _ticker: type("FakeTicker", (), {"history": lambda *_args, **_kwargs: history})(),
    )

    assert phase2_finviz._passes_price_and_moving_average_filters("TEST") is False


def test_all_candidates_with_incomplete_history_fail_screening(monkeypatch, caplog):
    history = pd.DataFrame({"Close": [10.0] * 10, "High": [11.0] * 10, "Low": [9.0] * 10})
    history.loc[0, "High"] = float("nan")
    monkeypatch.setattr(phase2_finviz, "_fetch_tickers_via_url", lambda _sector: ["AAA", "BBB"])
    monkeypatch.setattr(
        phase2_finviz.yf, "Ticker",
        lambda _ticker: type("FakeTicker", (), {"history": lambda *_args, **_kwargs: history})(),
    )

    with pytest.raises(phase2_finviz.PriceHistoryError, match="2 of 2 Finviz candidates"):
        phase2_finviz.screen_stocks(["Technology"])
    assert "close/high/low rows 10/9/10 (required 10)" in caplog.text


def test_some_unavailable_history_and_no_passing_candidates_fails(monkeypatch):
    monkeypatch.setattr(phase2_finviz, "_fetch_tickers_via_url", lambda _sector: ["AAA", "BBB"])

    def validate(ticker):
        if ticker == "AAA":
            raise phase2_finviz.PriceHistoryError("missing data")
        return False

    monkeypatch.setattr(phase2_finviz, "_passes_price_and_moving_average_filters", validate)
    with pytest.raises(phase2_finviz.PriceHistoryError, match="1 of 2 Finviz candidates"):
        phase2_finviz.screen_stocks(["Technology"])


def test_some_unavailable_history_preserves_passing_candidates(monkeypatch):
    monkeypatch.setattr(phase2_finviz, "_fetch_tickers_via_url", lambda _sector: ["AAA", "BBB"])

    def validate(ticker):
        if ticker == "AAA":
            raise phase2_finviz.PriceHistoryError("missing data")
        return True

    monkeypatch.setattr(phase2_finviz, "_passes_price_and_moving_average_filters", validate)
    assert phase2_finviz.screen_stocks(["Technology"]) == [
        {"ticker": "BBB", "sector": "Technology"}
    ]


def test_short_average_requires_enough_numeric_close_history(monkeypatch):
    monkeypatch.setenv("SCREENING_SMA_SHORT_DAYS", "12")
    history = pd.DataFrame({"Close": [10.0] * 10, "High": [11.0] * 10, "Low": [9.0] * 10})
    monkeypatch.setattr(
        phase2_finviz.yf, "Ticker",
        lambda _ticker: type("FakeTicker", (), {"history": lambda *_args, **_kwargs: history})(),
    )

    with pytest.raises(phase2_finviz.PriceHistoryError, match="total close rows 10 \\(required 12\\)"):
        phase2_finviz._passes_price_and_moving_average_filters("AAA")


def test_screen_stocks_deduplicates_sectors_and_applies_technical_checks(monkeypatch):
    sleeps = []
    monkeypatch.setattr(phase2_finviz.time, "sleep", sleeps.append)
    monkeypatch.setattr(
        phase2_finviz,
        "_fetch_tickers_via_url",
        lambda _sector: ["AAA", "BBB"],
    )
    validated = []

    def pass_validation(ticker):
        validated.append(ticker)
        return ticker == "AAA"

    monkeypatch.setattr(
        phase2_finviz,
        "_passes_price_and_moving_average_filters",
        pass_validation,
    )

    assert phase2_finviz.screen_stocks(["Technology", "Healthcare"]) == [
        {"ticker": "AAA", "sector": "Technology"}
    ]
    assert validated == ["AAA", "BBB"]
    assert sleeps == [5]


def test_screen_stocks_raises_when_finviz_fails_for_every_sector(monkeypatch):
    monkeypatch.setattr(phase2_finviz.time, "sleep", lambda _seconds: None)
    def blocked(_sector):
        raise phase2_finviz.FinvizRequestError("403")

    monkeypatch.setattr(phase2_finviz, "_fetch_tickers_via_url", blocked)

    with pytest.raises(phase2_finviz.FinvizRequestError):
        phase2_finviz.screen_stocks(["Technology", "Healthcare"])


def test_screen_stocks_tolerates_partial_finviz_failures(monkeypatch):
    monkeypatch.setattr(phase2_finviz.time, "sleep", lambda _seconds: None)
    def fetch(sector):
        if sector == "Technology":
            raise phase2_finviz.FinvizRequestError("403")
        return ["AAA"]

    monkeypatch.setattr(phase2_finviz, "_fetch_tickers_via_url", fetch)
    monkeypatch.setattr(
        phase2_finviz, "_passes_price_and_moving_average_filters", lambda _t: True
    )

    assert phase2_finviz.screen_stocks(["Technology", "Healthcare"]) == [
        {"ticker": "AAA", "sector": "Healthcare"}
    ]
