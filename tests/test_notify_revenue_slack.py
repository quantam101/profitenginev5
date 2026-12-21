from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from scripts import notify_revenue_slack as slack


@pytest.mark.parametrize(
    "hook,code,body,expected",
    [
        ("", 200, "ok", "not configured"),
        ("test-hook", 200, "ok\n", "posted"),
        ("test-hook", 200, "<html>", "unconfirmed (HTTP 200)"),
        ("test-hook", 204, "", "unconfirmed (HTTP 204)"),
        ("test-hook", 302, "ok", "rejected (HTTP 302)"),
        ("test-hook", 403, "forbidden", "rejected (HTTP 403)"),
        ("test-hook", 429, "rate limited", "rejected (HTTP 429)"),
    ],
)
def test_delivery_contract(hook, code, body, expected):
    post = Mock(return_value=SimpleNamespace(status_code=code, text=body))
    assert slack.deliver(hook, "https://example.invalid/run", post, OSError) == expected
    if not hook:
        post.assert_not_called()
        return
    post.assert_called_once_with(
        hook,
        json={
            "text": "ProfitEngine daily revenue report is ready. "
            "Workflow run: https://example.invalid/run"
        },
        timeout=10,
        allow_redirects=False,
    )


def test_timeout_is_unknown_not_retried():
    post = Mock(side_effect=TimeoutError("Never print a webhook URL from this exception"))
    assert slack.deliver("test-hook", "", post, OSError) == "unknown (transport error)"
    post.assert_called_once()


@pytest.mark.parametrize(
    "code,body,expected,exit_code",
    [(200, "ok", "posted", 0), (403, "secret response", "rejected (HTTP 403)", 1)],
)
def test_entrypoint_records_outcome(monkeypatch, tmp_path, capsys, code, body, expected, exit_code):
    import requests

    summary = tmp_path / "summary"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
    monkeypatch.setenv("SLACK_WEBHOOK", "secret-url")
    monkeypatch.setattr(
        requests, "post", Mock(return_value=SimpleNamespace(status_code=code, text=body))
    )
    assert slack.main() == exit_code
    combined = Path(summary).read_text() + capsys.readouterr().out
    assert expected in combined
    assert "secret-url" not in combined and "secret response" not in combined
