"""슬랙 채널이나 봇 대화방에 올린 녹음을 받아 회의를 만든다(slack_intake.py)."""

import io
import json
from email.message import Message
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from meeting_notes.auth import OIDC, SESSION_COOKIE, UserBook
from meeting_notes.main import create_app
from meeting_notes import slack_intake as intake_module
from meeting_notes.notifications import slack as slack_module
from meeting_notes.settings import Company
from meeting_notes.slack_intake import FAILED, DownloadError, SlackIntake
from tests.test_app import fake_process, tone, wait_for  # noqa: F401
from tests.test_upload_keys import OWNER, SETTINGS

BASE = "http://meet.example:8000"


def voice_memo(name="새로운 녹음 3.m4a", file_id="F1", size=1000):
    return {"id": file_id, "name": name, "size": size, "url_private_download": f"https://files.slack.com/{file_id}/{name}"}


def dm(*files, **extra):
    return {"type": "message", "channel_type": "im", "channel": "D1", "user": "U123", "files": list(files), **extra}


def posted(*files, **extra):
    """녹음 받는 채널에 올린 메시지. 비공개 채널이면 channel_type이 group이다."""
    return {"type": "message", "channel_type": "channel", "channel": "C1", "user": "U123", "ts": "111.1", "files": list(files), **extra}


class Harness:
    """앱의 회의 서비스에 가짜 슬랙(보내기, 파일 정보, 내려받기)을 붙인 SlackIntake."""

    def __init__(self, app, tmp_path, tone):
        self.sent = []
        self.downloaded = []
        self.infos = []
        self.fail_download = False

        def download(token, url, target, limit):
            self.downloaded.append((token, url))
            if self.fail_download:
                raise DownloadError("연결이 끊겼다")
            target.write_bytes(tone)
            return len(tone)

        def send(token, channel, text, thread_ts=None):
            # 봇 대화방 답장은 (대화방, 글), 채널 스레드 답장은 (채널, 글, 스레드)로 적는다.
            self.sent.append((channel, text) if thread_ts is None else (channel, text, thread_ts))

        self.send = send

        def file_info(token, file_id):
            self.infos.append(file_id)
            return voice_memo(file_id=file_id)

        self.intake = SlackIntake(
            app.state.services.jobs,
            UserBook(tmp_path),
            "bot-token",
            BASE + "/",
            send=self.send,
            file_info=file_info,
            download=download,
        )


@pytest.fixture
def setup(tmp_path, tone):
    oidc = OIDC(SETTINGS, tmp_path)
    app = create_app(data_dir=tmp_path, process=fake_process, tracker=None, auth=oidc, slack=None, slack_intake=None)
    with TestClient(app, base_url="http://127.0.0.1") as client:
        client.cookies.set(SESSION_COOKIE, oidc.session(OWNER))
        yield client, Harness(app, tmp_path, tone), tmp_path


def job_dirs(tmp_path):
    return [path for path in tmp_path.iterdir() if path.is_dir()]


def test_voice_memo_sent_to_bot_becomes_senders_meeting(setup):
    client, slack, tmp_path = setup
    UserBook(tmp_path).seen({**OWNER, "slack": "U123"})
    slack.intake.handle(dm(voice_memo()))

    assert slack.downloaded == [("bot-token", "https://files.slack.com/F1/새로운 녹음 3.m4a")]
    [job] = client.get("/api/jobs").json()
    assert job["name"] == "새로운 녹음 3.m4a"
    detail = wait_for(client, job["id"], "done")
    assert detail["owner"] == OWNER
    assert slack.sent == [
        ("D1", f"녹음을 받았어요. 회의록이 다 되면 여기로 알려 드릴게요: <{BASE}/#/jobs/{job['id']}|새로운 녹음 3.m4a>")
    ]


def test_several_recordings_in_one_message_make_one_meeting(setup):
    client, slack, tmp_path = setup
    UserBook(tmp_path).seen({**OWNER, "slack": "U123"})
    slack.intake.handle(dm(voice_memo("앞.m4a", "F1"), voice_memo("뒤.m4a", "F2"), subtype="file_share"))

    [job] = client.get("/api/jobs").json()
    assert job["name"] == "앞.m4a 외 1개"
    assert [url for _, url in slack.downloaded] == ["https://files.slack.com/F1/앞.m4a", "https://files.slack.com/F2/뒤.m4a"]


@pytest.mark.parametrize("kind", ["channel", "group"])
def test_recording_posted_in_channel_is_answered_in_thread(setup, kind):
    """아이폰 슬랙의 공유 화면은 앱 대화방을 고를 수 없어 봇을 초대한 채널로 보낸다."""
    client, slack, tmp_path = setup
    UserBook(tmp_path).seen({**OWNER, "slack": "U123"})
    slack.intake.handle(posted(voice_memo(), channel_type=kind, subtype="file_share"))

    [job] = client.get("/api/jobs").json()
    assert wait_for(client, job["id"], "done")["owner"] == OWNER
    link = f"<{BASE}/#/jobs/{job['id']}|새로운 녹음 3.m4a>"
    assert slack.sent == [("C1", f"녹음을 받았어요. 회의록이 다 되면 DM으로 알려 드릴게요: {link}", "111.1")]


def test_channel_chat_and_other_files_are_left_alone(setup):
    client, slack, tmp_path = setup
    UserBook(tmp_path).seen({**OWNER, "slack": "U123"})
    slack.intake.handle({"type": "message", "channel_type": "channel", "channel": "C1", "user": "U123", "ts": "1.1", "text": "안녕"})
    slack.intake.handle(posted(voice_memo("회의 자료.pdf")))
    slack.intake.handle(posted(voice_memo("사진.jpg", "F8"), voice_memo("발표.pptx", "F7")))

    assert slack.sent == [] and slack.downloaded == [] and job_dirs(tmp_path) == []


def test_channel_reply_goes_to_the_thread_it_came_from(setup):
    _, slack, tmp_path = setup
    UserBook(tmp_path).seen(OWNER)  # 슬랙 ID를 모르는 사람
    slack.intake.handle(posted(voice_memo(), thread_ts="100.0"))

    [(channel, text, thread)] = slack.sent
    assert (channel, thread) == ("C1", "100.0") and text.startswith("누가 보낸 녹음인지 알 수 없어요.")


def test_agent_conversation_reply_stays_in_its_thread(setup):
    """슬랙 앱을 에이전트로 켜면 봇 대화방의 대화가 스레드로 이어진다."""
    client, slack, tmp_path = setup
    UserBook(tmp_path).seen({**OWNER, "slack": "U123"})
    slack.intake.handle(dm(voice_memo(), ts="200.2", thread_ts="200.0"))

    [job] = client.get("/api/jobs").json()
    link = f"<{BASE}/#/jobs/{job['id']}|새로운 녹음 3.m4a>"
    assert slack.sent == [("D1", f"녹음을 받았어요. 회의록이 다 되면 여기로 알려 드릴게요: {link}", "200.0")]


def test_send_replies_in_thread_only_when_asked(monkeypatch):
    bodies = []

    def urlopen(request, timeout):
        bodies.append(json.loads(request.data))
        return io.BytesIO(b'{"ok": true}')

    monkeypatch.setattr(slack_module.urllib.request, "urlopen", urlopen)
    slack_module.default_send("bot-token", "C1", "받았어요", thread_ts="111.1")
    slack_module.default_send("bot-token", "U123", "완성됐어요")
    assert bodies[0]["thread_ts"] == "111.1" and "thread_ts" not in bodies[1]


def test_sender_who_never_logged_in_is_asked_to_log_in(setup):
    client, slack, tmp_path = setup
    UserBook(tmp_path).seen(OWNER)  # 슬랙 ID를 받기 전에 로그인한 사람
    slack.intake.handle(dm(voice_memo()))

    assert slack.downloaded == [] and job_dirs(tmp_path) == []
    [(channel, text)] = slack.sent
    assert channel == "D1" and f"회의록 사이트({BASE})에 로그인한 뒤" in text


def test_text_message_gets_how_to(setup):
    _, slack, _ = setup
    slack.intake.handle({"type": "message", "channel_type": "im", "channel": "D1", "user": "U123", "text": "안녕"})
    assert slack.sent == [("D1", slack.intake.how_to)]
    assert slack.intake.how_to == "아이폰 음성 메모에서 녹음을 열고 공유 버튼 → 슬랙 → 회의록 앱을 초대한 채널에 보내면 회의록을 만들어요."


@pytest.mark.parametrize(
    "event",
    [
        dm(voice_memo(), bot_id="B1"),  # 봇이 보낸 메시지(완료 알림 포함)
        dm(voice_memo(), channel_type="mpim"),  # 여러 사람 대화방
        dm(voice_memo(), subtype="message_changed"),
        {"type": "reaction_added", "user": "U123"},
    ],
)
def test_ignores_everything_but_people_writing_to_the_bot(setup, event):
    _, slack, tmp_path = setup
    UserBook(tmp_path).seen({**OWNER, "slack": "U123"})
    slack.intake.handle(event)
    assert slack.sent == [] and slack.downloaded == []


def test_rejects_files_that_are_not_recordings(setup):
    _, slack, tmp_path = setup
    UserBook(tmp_path).seen({**OWNER, "slack": "U123"})
    slack.intake.handle(dm(voice_memo("회의 자료.pdf")))

    assert slack.downloaded == [] and job_dirs(tmp_path) == []
    assert slack.sent[0][1].startswith("녹음 파일만 받을 수 있어요.")


def test_rejects_too_many_or_too_big(setup):
    _, slack, tmp_path = setup
    UserBook(tmp_path).seen({**OWNER, "slack": "U123"})
    slack.intake.handle(dm(*[voice_memo(f"{n}.m4a", f"F{n}") for n in range(6)]))
    slack.intake.handle(dm(voice_memo(size=1024**3 + 1)))

    assert slack.downloaded == [] and job_dirs(tmp_path) == []
    assert [text for _, text in slack.sent] == [
        "녹음은 한 회의에 5개까지 보낼 수 있어요.",
        "녹음이 너무 커요. 한 번에 1GB 이하로 보내 주세요.",
    ]


def test_fetches_file_info_when_event_has_only_the_id(setup):
    client, slack, tmp_path = setup
    UserBook(tmp_path).seen({**OWNER, "slack": "U123"})
    slack.intake.handle(dm({"id": "F9", "file_access": "check_file_info"}))

    assert slack.infos == ["F9"]
    assert len(client.get("/api/jobs").json()) == 1


def test_failed_download_leaves_nothing_and_tells_sender(setup):
    client, slack, tmp_path = setup
    UserBook(tmp_path).seen({**OWNER, "slack": "U123"})
    slack.fail_download = True
    slack.intake.handle(dm(voice_memo()))

    assert job_dirs(tmp_path) == [] and client.get("/api/jobs").json() == []
    assert slack.sent == [("D1", FAILED)]


def test_acknowledges_every_envelope_and_handles_each_event_once(setup):
    _, slack, tmp_path = setup
    UserBook(tmp_path).seen({**OWNER, "slack": "U123"})
    acks = []
    client = SimpleNamespace(send_socket_mode_response=lambda response: acks.append(response.envelope_id))
    request = SimpleNamespace(type="events_api", envelope_id="E1", payload={"event_id": "Ev1", "event": dm(voice_memo())})
    slack.intake.on_request(client, request)
    # 슬랙이 같은 이벤트를 다시 보냈다.
    slack.intake.on_request(client, SimpleNamespace(type="events_api", envelope_id="E2", payload=request.payload))
    slack.intake.on_request(client, SimpleNamespace(type="hello", envelope_id="E3", payload={}))

    assert acks == ["E1", "E2", "E3"]
    assert len(slack.downloaded) == 1


def test_finds_person_by_slack_id(tmp_path):
    users = UserBook(tmp_path)
    users.seen({**OWNER, "slack": "U123"})
    assert users.by_slack("U123") == OWNER
    assert users.by_slack("U999") is None and users.by_slack(None) is None and users.by_slack("") is None


def test_turns_on_with_bot_token_app_token_and_public_url(tmp_path, monkeypatch):
    (tmp_path / "company.toml").write_text('[slack]\nupload_to = "#회의록-올리기 채널"\n', encoding="utf-8")
    users = UserBook(tmp_path)
    monkeypatch.setenv("PUBLIC_URL", BASE)
    monkeypatch.setenv("SLACK_BOT_TOKEN", "bot-token")
    monkeypatch.delenv("SLACK_APP_TOKEN", raising=False)
    assert Company(tmp_path).slack_intake(None, users) is None
    monkeypatch.setenv("SLACK_APP_TOKEN", "app-token")
    intake = Company(tmp_path).slack_intake(None, users)
    assert (intake.token, intake.app_token, intake.upload_to, intake.base_url) == ("bot-token", "app-token", "#회의록-올리기 채널", BASE)
    monkeypatch.delenv("PUBLIC_URL")
    assert Company(tmp_path).slack_intake(None, users) is None
    assert Company(tmp_path / "없음").slack_intake(None, users) is None


def test_me_tells_screen_which_slack_app_takes_recordings(tmp_path):
    intake = SlackIntake(None, UserBook(tmp_path), "bot-token", BASE, upload_to="#회의록-올리기 채널")
    with TestClient(create_app(data_dir=tmp_path, process=fake_process, tracker=None, slack_intake=intake), base_url="http://127.0.0.1") as client:
        assert client.get("/api/me").json()["slack_upload_to"] == "#회의록-올리기 채널"
    with TestClient(create_app(data_dir=tmp_path, process=fake_process, tracker=None, slack_intake=None), base_url="http://127.0.0.1") as client:
        assert client.get("/api/me").json()["slack_upload_to"] is None


class FakeResponse(io.BytesIO):
    def __init__(self, body, content_type):
        super().__init__(body)
        self.headers = Message()
        self.headers["Content-Type"] = content_type


def test_download_sends_bot_token_and_refuses_login_page(tmp_path, monkeypatch):
    requests = []
    responses = [FakeResponse(b"audio", "audio/x-m4a"), FakeResponse(b"<html>", "text/html; charset=utf-8")]

    def urlopen(request, timeout):
        requests.append(request)
        return responses.pop(0)

    monkeypatch.setattr(intake_module.urllib.request, "urlopen", urlopen)
    target = tmp_path / "upload-1.tmp"
    assert intake_module.default_download("bot-token", "https://files.slack.com/F1/a.m4a", target, 100) == 5
    assert target.read_bytes() == b"audio" and requests[0].get_header("Authorization") == "Bearer bot-token"
    # 봇에 files:read 권한이 없으면 슬랙이 로그인 화면을 보낸다.
    with pytest.raises(DownloadError, match="files:read"):
        intake_module.default_download("bot-token", "https://files.slack.com/F1/a.m4a", target, 100)
