"""슬랙 채널이나 봇 대화방에 올린 녹음을 받아 회의를 만든다.

아이폰 음성 메모에서 공유 → 슬랙 → 녹음 받는 채널로 보내면, 보낸 사람이 올린 회의가 된다. 음성 메모를
'파일에 저장'하지 않아도 되고, 단축어처럼 사람마다 설정할 것도 없다. 아이폰 슬랙의 공유 화면은 앱 대화방을 고를 수 없어서
봇을 초대한 채널로 받는다. 컴퓨터에서는 봇 대화방으로 보내도 된다.

- 서버는 Socket Mode로 슬랙에 먼저 연결해 이벤트를 받는다. 슬랙이 서버 주소로 들어올 필요가 없어 사내 서버에서도 된다.
- 보낸 사람은 로그인할 때 적어 둔 슬랙 멤버 ID로 찾는다(auth/users.py). 사이트에 로그인한 적이 없으면 받지 않는다.
- 메시지 하나에 녹음을 여럿 담으면 담은 순서대로 이어 회의 하나로 만든다. 웹에서 여럿 올릴 때와 같다.
- 채널에서는 녹음이 든 메시지에만 스레드로 답한다. 대화나 다른 파일에는 반응하지 않는다.
- 회의록이 다 되면 올린 사람에게 봇 대화방으로 알린다(notifications/slack.py).
"""

import json
import logging
import threading
import urllib.parse
import urllib.request
from collections import deque
from pathlib import Path

from meeting_notes.errors import AppError
from meeting_notes.notifications.slack import default_send, escape
from meeting_notes.pipeline.audio import ALLOWED_SUFFIXES, MAX_RECORDINGS
from meeting_notes.pipeline.templates import DEFAULT_TEMPLATE

logger = logging.getLogger(__name__)

FILES_INFO = "https://slack.com/api/files.info"
MAX_BYTES = 1024**3  # 웹으로 올릴 때와 같은 한도(web/routers/jobs.py)
RETRY_SECONDS = 60  # 슬랙에 연결하지 못하면 이만큼 기다렸다 다시 연결한다.
SEEN_EVENTS = 500  # 슬랙이 같은 이벤트를 다시 보내면 건너뛰려고 최근 이벤트 ID를 이만큼 기억한다.
# 녹음을 보낼 곳. 첫 화면과 봇의 안내에 "음성 메모 공유 버튼 → 슬랙 → {이곳}에 보내면"으로 쓴다.
DEFAULT_UPLOAD_TO = "회의록 앱을 초대한 채널"
DM = "im"
# 봇 대화방, 공개 채널, 비공개 채널. 채널 이벤트는 봇이 들어간 채널에서만 온다.
CHANNEL_TYPES = {DM, "channel", "group"}

FAILED = "녹음을 받지 못했어요. 잠시 후 다시 보내 주세요."


def file_name(file):
    return Path(file.get("name") or "녹음").name[:200]


def is_recording(file):
    return Path(file_name(file)).suffix.lower() in ALLOWED_SUFFIXES


class DownloadError(Exception):
    pass


def default_file_info(token, file_id):
    """이벤트에 파일 내용이 다 오지 않으면(file_access: check_file_info) 파일 정보를 따로 받는다."""
    request = urllib.request.Request(
        f"{FILES_INFO}?{urllib.parse.urlencode({'file': file_id})}", headers={"Authorization": f"Bearer {token}"}
    )
    with urllib.request.urlopen(request, timeout=10) as response:
        result = json.load(response)
    if not result.get("ok"):
        raise DownloadError(result.get("error", "unknown"))
    return result["file"]


def default_download(token, url, target, limit):
    """받은 바이트 수를 돌려준다. 봇에 files:read 권한이 없으면 슬랙이 파일 대신 로그인 화면(HTML)을 보낸다."""
    request = urllib.request.Request(url, headers={"Authorization": f"Bearer {token}"})
    copied = 0
    with urllib.request.urlopen(request, timeout=60) as response, open(target, "wb") as out:
        if response.headers.get_content_type() == "text/html":
            raise DownloadError("슬랙이 파일 대신 HTML을 보냈다. 봇에 files:read 권한이 있는지 확인한다.")
        while chunk := response.read(1024 * 1024):
            copied += len(chunk)
            if copied > limit:
                raise AppError("녹음이 너무 커요. 한 번에 1GB 이하로 보내 주세요.")
            out.write(chunk)
    return copied


class SlackIntake:
    def __init__(
        self, jobs, users, token, base_url, app_token=None, upload_to=DEFAULT_UPLOAD_TO,
        send=default_send, file_info=default_file_info, download=default_download,
    ):
        """token은 봇 토큰, app_token은 Socket Mode로 연결할 앱 토큰이다."""
        self.jobs = jobs
        self.users = users
        self.token = token
        self.app_token = app_token
        self.base_url = base_url.rstrip("/")
        self.upload_to = upload_to
        self.send = send
        self.file_info = file_info
        self.download = download
        self.seen = deque(maxlen=SEEN_EVENTS)
        self.seen_lock = threading.Lock()
        self.client = None
        self.stopped = threading.Event()

    # 이벤트 처리

    @property
    def how_to(self):
        return f"아이폰 음성 메모에서 녹음을 열고 공유 버튼 → 슬랙 → {self.upload_to}에 보내면 회의록을 만들어요."

    def handle(self, event):
        """봇 대화방과 봇이 들어간 채널에 사람이 올린 메시지만 본다. 봇이 보낸 메시지와 고치기·지우기 알림은 건너뛴다."""
        kind = event.get("channel_type")
        if event.get("type") != "message" or kind not in CHANNEL_TYPES:
            return
        if event.get("bot_id") or event.get("subtype") not in (None, "file_share"):
            return
        dm = kind == DM
        channel = event.get("channel")
        # 채널에서는 스레드로 답해 다른 사람의 대화를 가리지 않는다. 에이전트로 켠 앱의 대화방은 대화가 스레드로
        # 이어지므로, 스레드에서 온 메시지에는 그 스레드에 답한다.
        thread = event.get("thread_ts") if dm else event.get("thread_ts") or event.get("ts")
        files = event.get("files") or []
        if not files:
            if dm:
                self.reply(channel, self.how_to)
            return
        if len(files) > MAX_RECORDINGS:
            self.reply(channel, f"녹음은 한 회의에 {MAX_RECORDINGS}개까지 보낼 수 있어요.", thread)
            return
        try:
            files = [file if file.get("url_private_download") else self.file_info(self.token, file["id"]) for file in files]
        except Exception as error:
            logger.error("슬랙 파일 정보를 받지 못했다: %s %s", type(error).__name__, error)
            self.reply(channel, FAILED, thread)
            return
        if not dm and not any(is_recording(file) for file in files):
            return  # 채널에 올린 자료나 사진
        owner = self.users.by_slack(event.get("user"))
        if owner is None:
            self.reply(
                channel,
                f"누가 보낸 녹음인지 알 수 없어요. 회의록 사이트({self.base_url})에 로그인한 뒤 다시 보내 주세요. "
                "전에 로그인했다면 로그아웃했다가 다시 로그인해 주세요.",
                thread,
            )
            return
        try:
            job = self.create(files, owner)
        except AppError as error:
            self.reply(channel, error.message, thread)
            return
        except Exception as error:
            logger.error("슬랙으로 보낸 녹음을 받지 못했다: %s %s", type(error).__name__, error)
            self.reply(channel, FAILED, thread)
            return
        link = f"{self.base_url}/#/jobs/{job['id']}"
        where = "여기로" if dm else "DM으로"
        self.reply(channel, f"녹음을 받았어요. 회의록이 다 되면 {where} 알려 드릴게요: <{link}|{escape(job['name'])}>", thread)

    def create(self, files, owner):
        """files는 내려받을 주소까지 든 슬랙 파일 정보다."""
        names = [file_name(file) for file in files]
        suffixes = [Path(name).suffix.lower() for name in names]
        if any(suffix not in ALLOWED_SUFFIXES for suffix in suffixes):
            allowed = ", ".join(sorted(suffix[1:] for suffix in ALLOWED_SUFFIXES))
            raise AppError(f"녹음 파일만 받을 수 있어요. {allowed} 파일을 보내 주세요.")
        if sum(file.get("size") or 0 for file in files) > MAX_BYTES:
            raise AppError("녹음이 너무 커요. 한 번에 1GB 이하로 보내 주세요.")
        job_id, job_dir = self.jobs.new_job_dir()
        try:
            uploads = []
            remaining = MAX_BYTES
            for number, (file, suffix) in enumerate(zip(files, suffixes), 1):
                incoming = job_dir / f"upload-{number}.tmp"
                remaining -= self.download(self.token, file["url_private_download"], incoming, remaining)
                uploads.append((suffix, incoming))
            name = names[0] if len(names) == 1 else f"{names[0]} 외 {len(names) - 1}개"
            return self.jobs.add(job_id, name, uploads, DEFAULT_TEMPLATE, owner)
        except Exception:
            self.jobs.discard(job_id)
            raise

    def reply(self, channel, text, thread=None):
        try:
            self.send(self.token, channel, text, thread_ts=thread)
        except Exception as error:
            logger.warning("슬랙 답장을 보내지 못했다: %s %s", type(error).__name__, error)

    def first_time(self, event_id):
        """슬랙은 응답이 늦으면 같은 이벤트를 다시 보낸다. 처음 받은 이벤트면 True."""
        if not event_id:
            return True
        with self.seen_lock:
            if event_id in self.seen:
                return False
            self.seen.append(event_id)
            return True

    # Socket Mode 연결

    def on_request(self, client, request):
        """받았다는 응답을 먼저 보낸다. 3초 안에 답하지 않으면 슬랙이 같은 이벤트를 다시 보낸다."""
        from slack_sdk.socket_mode.response import SocketModeResponse

        client.send_socket_mode_response(SocketModeResponse(envelope_id=request.envelope_id))
        if request.type != "events_api" or not self.first_time(request.payload.get("event_id")):
            return
        try:
            self.handle(request.payload.get("event") or {})
        except Exception:
            logger.exception("슬랙 이벤트를 처리하지 못했다")

    def start(self):
        """연결은 따로 돌린다. 슬랙에 닿지 않아도 앱은 뜨고, 연결될 때까지 다시 시도한다. 연결된 뒤 끊기면 SDK가 다시 잇는다."""
        if not self.app_token:
            return
        threading.Thread(target=self._connect, name="slack-intake", daemon=True).start()

    def _connect(self):
        from slack_sdk.socket_mode import SocketModeClient

        while not self.stopped.is_set():
            client = SocketModeClient(app_token=self.app_token, logger=logger)
            client.socket_mode_request_listeners.append(self.on_request)
            try:
                client.connect()
            except Exception as error:
                logger.warning("슬랙에 연결하지 못해 %d초 뒤 다시 시도한다: %s %s", RETRY_SECONDS, type(error).__name__, error)
                client.close()
                self.stopped.wait(RETRY_SECONDS)
                continue
            self.client = client
            # 연결하는 사이에 앱이 꺼졌으면 바로 닫는다.
            if self.stopped.is_set():
                client.close()
                return
            logger.info("슬랙으로 보낸 녹음을 받는다")
            return

    def stop(self):
        self.stopped.set()
        if self.client:
            self.client.close()
