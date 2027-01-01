import main
import pandas as pd
import requests

from src import notifier, phase2_finviz


def test_test_mode_sends_sample_alert_via_cli_provider(monkeypatch):
    sent_alerts = []

    def fake_send_alert(provider, results, voo_sctr, sectors):
        sent_alerts.append((provider, results, voo_sctr, sectors))
        return True

    monkeypatch.setattr(main, "send_alert", fake_send_alert)

    result = main.main(test_notification=True, notifier="ntfy")

    assert result == {"alert_sent": True, "notifier": "ntfy"}
    assert sent_alerts == [
        (
            "ntfy",
            [{"ticker": "TEST", "sctr": 100.0}],
            {"status": "SCTR", "sctr": 50.0, "momentum_proxy": None},
            ["ntfy connection test"],
        )
    ]


def test_test_mode_uses_provider_from_environment(monkeypatch):
    monkeypatch.setenv("NOTIFICATION_PROVIDER", "discord")
    sent_providers = []
    monkeypatch.setattr(
        main,
        "send_alert",
        lambda provider, *_args: sent_providers.append(provider) or True,
    )

    result = main.main(test_notification=True)

    assert result["notifier"] == "discord"
    assert sent_providers == ["discord"]


def test_pipeline_error_is_reported_in_alert_and_stops_later_stages(monkeypatch):
    alerts = []
    monkeypatch.setattr(
        main,
        "get_outperforming_sectors",
        lambda: ["Technology"],
    )

    def fail_screen(_sectors):
        raise RuntimeError("provider failure")

    monkeypatch.setattr(main, "screen_stocks", fail_screen)
    monkeypatch.setattr(
        main,
        "filter_by_sctr",
        lambda _candidates: (_ for _ in ()).throw(AssertionError("must not run")),
    )
    monkeypatch.setattr(
        main,
        "send_alert",
        lambda provider, results, benchmark, sectors, flow_errors=None: (
            alerts.append((provider, results, benchmark, sectors, flow_errors)) or True
        ),
    )

    result = main.main(notifier="ntfy")

    assert result["flow_errors"] == [
        "Phase 2 failed (RuntimeError); check run logs."
    ]
    assert alerts[0][0] == "ntfy"
    assert alerts[0][4] == result["flow_errors"]
    assert result["alert_sent"] is True


def test_cli_exits_nonzero_for_pipeline_errors(monkeypatch):
    monkeypatch.setattr(main.sys, "argv", ["main.py"])
    monkeypatch.setattr(main, "main", lambda **_kwargs: {"flow_errors": ["failed"]})

    assert main._cli() == 1


def test_cli_succeeds_after_successful_test_notification(monkeypatch):
    monkeypatch.setattr(main.sys, "argv", ["main.py", "--test-notification"])
    monkeypatch.setattr(main, "main", lambda **_kwargs: {"alert_sent": True})

    assert main._cli() == 0


def test_finviz_forbidden_is_reported_as_phase_two_error(monkeypatch):
    response = requests.Response()
    response.status_code = 403
    alerts = []
    monkeypatch.setattr(main, "get_outperforming_sectors", lambda: ["Technology"])
    monkeypatch.setattr("src.phase2_finviz.requests.get", lambda *_a, **_kw: response)
    monkeypatch.setattr(
        main,
        "send_alert",
        lambda *args, **kwargs: alerts.append(kwargs["flow_errors"]) or True,
    )
    monkeypatch.setattr(
        main,
        "filter_by_sctr",
        lambda _candidates: (_ for _ in ()).throw(AssertionError("must not run")),
    )

    outcome = main.main(notifier="ntfy")

    assert outcome["flow_errors"] == ["Phase 2 failed (FinvizAccessError); check run logs."]
    assert alerts == [outcome["flow_errors"]]


def test_missing_price_history_is_reported_in_notification(monkeypatch):
    history = pd.DataFrame({"Close": [10.0] * 10, "High": [11.0] * 10, "Low": [9.0] * 10})
    history.loc[0, "High"] = float("nan")
    messages = []
    monkeypatch.setattr(main, "get_outperforming_sectors", lambda: ["Technology"])
    monkeypatch.setattr(phase2_finviz, "_fetch_tickers_via_url", lambda _sector: ["AAA"])
    monkeypatch.setattr(
        phase2_finviz.yf, "Ticker",
        lambda _ticker: type("FakeTicker", (), {"history": lambda *_args, **_kwargs: history})(),
    )
    monkeypatch.setattr(
        main, "filter_by_sctr",
        lambda _candidates: (_ for _ in ()).throw(AssertionError("must not run")),
    )
    monkeypatch.setattr(
        main, "send_alert",
        lambda _provider, *args, **kwargs: messages.append(notifier._format_message(*args, **kwargs)) or True,
    )

    outcome = main.main(notifier="ntfy")

    assert outcome["flow_errors"] == ["Phase 2 failed (PriceHistoryError); check run logs."]
    assert "VOO SCTR: not checked (screening incomplete)" in messages[0]
    assert "Screening incomplete." in messages[0]
    assert "No qualifying stocks found." not in messages[0]
