"""처리가 끝나면 녹음을 올린 사람에게 슬랙 DM을 보낸다(notifications/slack.py)."""

import io
import json
import time

import pytest
from fastapi.testclient import TestClient

from meeting_notes.auth import OIDC, SESSION_COOKIE, UserBook
from meeting_notes.main import create_app
from meeting_notes.notifications import slack as slack_module
from meeting_notes.notifications.slack import SlackNotifier
from meeting_notes.settings import Company
from tests.test_app import fake_process, tone, upload, wait_for  # noqa: F401
from tests.test_upload_keys import OTHER, OWNER, SETTINGS


def notifier(tmp_path, sent):
    return SlackNotifier("bot-token", UserBook(tmp_path), "http://meet.example:8000/", send=lambda *message: sent.append(message))


def test_uploader_gets_dm_when_notes_are_ready(tmp_path, tone):
    UserBook(tmp_path).seen({**OWNER, "slack": "U123"})
    sent = []
    oidc = OIDC(SETTINGS, tmp_path)
    app = create_app(data_dir=tmp_path, process=fake_process, tracker=None, auth=oidc, slack=notifier(tmp_path, sent))
    with TestClient(app, base_url="http://127.0.0.1") as client:
        client.cookies.set(SESSION_COOKIE, oidc.session(OWNER))
        job_id = upload(client, tone)
        title = wait_for(client, job_id, "done")["title"]
        deadline = time.time() + 5
        while not sent and time.time() < deadline:
            time.sleep(0.02)
    assert sent == [("bot-token", "U123", f"회의록이 완성됐어요: <http://meet.example:8000/#/jobs/{job_id}|{title}>")]


def test_no_dm_without_uploader_or_slack_id(tmp_path):
    users = UserBook(tmp_path)
    users.seen({**OWNER, "slack": "U123"})
    users.seen(OTHER)
    sent = []
    slack = notifier(tmp_path, sent)
    slack.notify({"id": "a", "name": "녹음.m4a", "owner": None}, "회의록이 완성됐어요")
    slack.notify({"id": "b", "name": "녹음.m4a", "owner": OTHER}, "회의록이 완성됐어요")
    assert sent == []
    slack.notify({"id": "c", "name": "녹음.m4a", "title": "<!channel> 회의 & 정리", "owner": OWNER}, "회의록을 만들지 못했어요")
    assert sent[0][2] == "회의록을 만들지 못했어요: <http://meet.example:8000/#/jobs/c|&lt;!channel&gt; 회의 &amp; 정리>"


def test_slack_id_follows_latest_login(tmp_path):
    users = UserBook(tmp_path)
    users.seen({**OWNER, "slack": "U123"})
    assert users.slack_id(OWNER["sub"]) == "U123"
    users.seen(OWNER)
    assert users.slack_id(OWNER["sub"]) is None and users.slack_id("없는 사람") is None


def test_slack_turns_on_with_token_and_public_url(tmp_path, monkeypatch):
    (tmp_path / "company.toml").write_text('[slack]\ntoken_env = "TEAM_SLACK"\n', encoding="utf-8")
    monkeypatch.setenv("PUBLIC_URL", "http://meet.example:8000")
    monkeypatch.delenv("TEAM_SLACK", raising=False)
    assert Company(tmp_path).slack(UserBook(tmp_path)) is None
    monkeypatch.setenv("TEAM_SLACK", "bot-token")
    assert isinstance(Company(tmp_path).slack(UserBook(tmp_path)), SlackNotifier)
    monkeypatch.delenv("PUBLIC_URL")
    assert Company(tmp_path).slack(UserBook(tmp_path)) is None
    assert Company(tmp_path / "없음").slack(UserBook(tmp_path)) is None


def test_send_raises_when_slack_refuses(monkeypatch):
    requests = []

    def urlopen(request, timeout):
        requests.append(request)
        return io.BytesIO(json.dumps({"ok": False, "error": "invalid_auth"}).encode())

    monkeypatch.setattr(slack_module.urllib.request, "urlopen", urlopen)
    with pytest.raises(RuntimeError, match="invalid_auth"):
        slack_module.default_send("bot-token", "U123", "알림")
    assert requests[0].get_header("Authorization") == "Bearer bot-token"
    assert json.loads(requests[0].data) == {"channel": "U123", "text": "알림", "unfurl_links": False}
