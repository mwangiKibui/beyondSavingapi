from types import SimpleNamespace
from unittest.mock import Mock

import httpx
import pytest

from scripts import check_notification_provider as check


def sms_settings(username="sandbox", key="test-sandbox-key"):
    return SimpleNamespace(at_username=username, at_api_key=key, at_sender_id="CENTRAIL")


@pytest.mark.parametrize("code", [100, 101, 102])
def test_sms_check_uses_sandbox_and_sends_to_one_recipient(monkeypatch, code):
    post = Mock(return_value=httpx.Response(
        200, request=httpx.Request("POST", check.SMS_SANDBOX),
        json={"SMSMessageData": {"Recipients": [{"statusCode": code}]}},
    ))
    monkeypatch.setattr(check.httpx, "post", post)

    check.send_sandbox_sms(sms_settings(), "+254700000001")

    post.assert_called_once_with(
        check.SMS_SANDBOX, timeout=15,
        headers={"apiKey": "test-sandbox-key", "Accept": "application/json"},
        data={"username": "sandbox", "to": "+254700000001", "message": check.SMOKE_MESSAGE},
    )


@pytest.mark.parametrize(("username", "key", "recipient"), [
    ("live-app", "key", "+254700000001"),
    ("sandbox", "", "+254700000001"),
    ("sandbox", "key", "+254700000001,+254700000002"),
])
def test_sms_check_rejects_live_credentials_and_multiple_recipients(monkeypatch, username, key, recipient):
    post = Mock()
    monkeypatch.setattr(check.httpx, "post", post)
    with pytest.raises(ValueError):
        check.send_sandbox_sms(sms_settings(username, key), recipient)
    post.assert_not_called()


def test_sms_check_does_not_count_an_http_success_as_acceptance(monkeypatch):
    monkeypatch.setattr(check.httpx, "post", Mock(return_value=httpx.Response(
        200, request=httpx.Request("POST", check.SMS_SANDBOX),
        json={"SMSMessageData": {"Recipients": [{"statusCode": 405}]}},
    )))
    with pytest.raises(ValueError, match="did not accept"):
        check.send_sandbox_sms(sms_settings(), "+254700000001")
