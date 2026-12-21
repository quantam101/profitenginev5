"""Post a short revenue notification and report Slack's actual outcome."""
import os
from pathlib import Path


def deliver(webhook, run_url, post, transport_error):
    if not webhook:
        return "not configured"
    text = "ProfitEngine daily revenue report is ready."
    if run_url:
        text += f" Workflow run: {run_url}"
    try:
        response = post(
            webhook, json={"text": text}, timeout=10, allow_redirects=False
        )
    except transport_error:
        # Slack could have accepted the message before the response was lost.
        # Don't retry automatically, or we could post twice.
        return "unknown (transport error)"
    if response.status_code == 200 and response.text.strip() == "ok":
        return "posted"
    if 200 <= response.status_code < 300:
        return f"unconfirmed (HTTP {response.status_code})"
    return f"rejected (HTTP {response.status_code})"


def main():
    import requests

    outcome = deliver(
        os.getenv("SLACK_WEBHOOK", "").strip(),
        os.getenv("PROFITENGINE_RUN_URL", ""),
        requests.post,
        requests.exceptions.RequestException,
    )
    line = f"Slack revenue notification: {outcome}"
    failed = outcome not in {"not configured", "posted"}
    print(f"::warning::{line}" if failed else line)
    if summary := os.getenv("GITHUB_STEP_SUMMARY"):
        with Path(summary).open("a", encoding="utf-8") as out:
            out.write(f"\n- **Slack revenue notification:** {outcome}\n")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
