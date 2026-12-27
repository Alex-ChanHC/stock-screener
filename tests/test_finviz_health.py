import logging
import os
from pathlib import Path
import subprocess
import textwrap

import pytest
import requests

from scripts import check_finviz_health


class FakeResponse:
    status_code = 200

    def __init__(self, text):
        self.text = text

    def raise_for_status(self):
        return None


def test_health_check_succeeds_when_current_finviz_links_are_present(
    monkeypatch, caplog
):
    caplog.set_level(logging.INFO)
    requested = {}

    def fake_get(url, **kwargs):
        requested["url"] = url
        requested.update(kwargs)
        return FakeResponse(
            '<a href="/quote?t=AAA&amp;b=1">AAA</a>'
            '<a href="/quote?t=BBB&amp;b=1">BBB</a>'
        )

    monkeypatch.setattr(check_finviz_health.requests, "get", fake_get)

    assert check_finviz_health.main() == 0
    assert requested["params"]["f"] == "cap_largeover"
    assert "extracted 2 ticker links" in caplog.text


def test_health_check_fails_when_no_ticker_links_are_parseable(monkeypatch, caplog):
    monkeypatch.setattr(
        check_finviz_health.requests,
        "get",
        lambda *_args, **_kwargs: FakeResponse(
            "<html><title>Changed page</title></html>"
        ),
    )

    assert check_finviz_health.main() == check_finviz_health.EXIT_UI_CHANGED
    assert "no parseable tickers" in caplog.text


@pytest.mark.parametrize(
    "message", ["Access Denied", "Verify you are human", "CAPTCHA", "Unusual Traffic"]
)
def test_health_check_treats_bot_challenges_as_fetch_failures(monkeypatch, caplog, message):
    monkeypatch.setattr(
        check_finviz_health.requests,
        "get",
        lambda *_args, **_kwargs: FakeResponse(f"<html><body>{message}</body></html>"),
    )

    assert check_finviz_health.main() == check_finviz_health.EXIT_FETCH_FAILED
    assert "bot challenge or access denial" in caplog.text


def test_health_check_ignores_challenge_markers_in_scripts(monkeypatch):
    monkeypatch.setattr(
        check_finviz_health.requests,
        "get",
        lambda *_args, **_kwargs: FakeResponse(
            "<html><script>const captcha = false;</script><body>Changed page</body></html>"
        ),
    )

    assert check_finviz_health.main() == check_finviz_health.EXIT_UI_CHANGED


def test_health_check_fails_when_finviz_request_fails(monkeypatch, caplog):
    def fail_request(*_args, **_kwargs):
        raise requests.Timeout("timed out")

    monkeypatch.setattr(check_finviz_health.requests, "get", fail_request)

    assert check_finviz_health.main() == 1
    assert "could not fetch the screener (Timeout)" in caplog.text


@pytest.mark.parametrize(
    ("assignee_count", "edit_status", "expected_edits", "expected_status"),
    [("0", "0", 1, 0), ("1", "0", 0, 0), ("0", "1", 1, 0), ("error", "0", 0, 1)],
)
def test_existing_ui_change_issue_assignment(
    tmp_path, assignee_count, edit_status, expected_edits, expected_status
):
    workflow = (
        Path(__file__).resolve().parents[1] / ".github/workflows/finviz-health.yml"
    ).read_text()
    step = workflow.split("      - name: Open Copilot issue when Finviz UI changed\n", 1)[1]
    script = textwrap.dedent(step.split("        run: |\n", 1)[1].split("\n      - name:", 1)[0])
    calls = tmp_path / "calls"
    mock_gh = """
gh() {
  echo "$*" >> "$GH_CALLS"
  case "$1 $2" in
    "issue list") echo 42 ;;
    "issue view")
      [ "$ASSIGNEE_COUNT" != "error" ] || return 1
      echo "$ASSIGNEE_COUNT"
      ;;
    "issue edit") return "$EDIT_STATUS" ;;
  esac
}
"""
    result = subprocess.run(
        ["bash", "-eo", "pipefail", "-c", mock_gh + script],
        env={
            **os.environ,
            "GH_CALLS": str(calls),
            "ASSIGNEE_COUNT": assignee_count,
            "EDIT_STATUS": edit_status,
            "RUN_URL": "https://example.com/run",
        },
        capture_output=True,
        text=True,
    )

    assert result.returncode == expected_status, result.stderr
    recorded_calls = calls.read_text().splitlines()
    assert any(call.startswith("issue comment 42 ") for call in recorded_calls)
    assert recorded_calls.count("issue edit 42 --add-assignee copilot-swe-agent[bot]") == expected_edits
    assert not any(call.startswith("issue create ") for call in recorded_calls)
