"""회사마다 다른 설정을 회사 폴더 하나에서 읽는다(스프링의 application.yml 바인딩에 해당).

회사 폴더는 기본으로 프로젝트의 company/를 쓰고, 환경 변수 COMPANY_DIR로 바꿀 수 있다. 사내 정보가 들어가므로
커밋하지 않는다. 구조와 설정 항목은 company.example/을 본다.

    company/
      company.toml   접속 허용 주소, 로그인(SSO), 슬랙 알림과 녹음 받기, 표기 규칙, 이슈 트래커 설정
      knowledge/     회의록을 쓸 때 참고할 배경 지식(meeting_context.md)과 용어 사전(terms.json)
      glossary.txt   전사할 때 알려 줄 기술 용어
      <어댑터>.py    이슈 트래커 어댑터(meeting_notes.issues.Tracker를 상속한다)
"""

import os
import tomllib
from functools import cache
from pathlib import Path
from urllib.parse import urlsplit

from meeting_notes.auth import OIDC
from meeting_notes.notifications.slack import SlackNotifier
from meeting_notes.issues import load_tracker
from meeting_notes.slack_intake import DEFAULT_UPLOAD_TO, SlackIntake

# 프로젝트 폴더의 company/. 이 파일은 src/meeting_notes/ 안에 있다.
DEFAULT_DIR = Path(__file__).resolve().parents[2] / "company"
DEFAULT_ALLOWED_HOSTS = ["127.0.0.1", "localhost", "*.ts.net"]
# 회사와 관계없이 지키는 표기. company.toml의 [spelling]이 여기에 더해진다.
DEFAULT_SPELLING = {"에이아이": "AI"}


class Company:
    def __init__(self, root):
        self.root = Path(root)
        path = self.root / "company.toml"
        self.config = tomllib.loads(path.read_text(encoding="utf-8")) if path.exists() else {}

    @property
    def knowledge_dir(self):
        return self.root / "knowledge"

    @property
    def glossary(self):
        path = self.root / "glossary.txt"
        if not path.exists():
            return []
        return [line.strip() for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]

    @property
    def public_url(self):
        """이 앱의 바깥 주소. 컴퓨터마다 다르므로 .env의 PUBLIC_URL로 정한다."""
        return (os.environ.get("PUBLIC_URL") or self.config.get("server", {}).get("public_url") or "").rstrip("/")

    @property
    def allowed_hosts(self):
        hosts = list(self.config.get("server", {}).get("allowed_hosts", DEFAULT_ALLOWED_HOSTS))
        host = urlsplit(self.public_url).hostname
        return hosts + [host] if host and host not in hosts else hosts

    @property
    def frame_ancestors(self):
        """이 앱을 iframe으로 띄워도 되는 사이트. 비우면 아무 사이트도 띄우지 못한다."""
        return list(self.config.get("server", {}).get("frame_ancestors", []))

    @property
    def spelling(self):
        return {**DEFAULT_SPELLING, **self.config.get("spelling", {})}

    def auth(self, key_dir):
        """[auth]와 PUBLIC_URL이 모두 있으면 SSO 로그인을 켠다. 서명 키는 결과 폴더(key_dir)에 둔다.

        회사 폴더는 여러 컴퓨터가 같이 쓰므로, 앱 주소가 정해진 서버에서만 로그인이 켜진다.
        """
        settings = self.config.get("auth")
        if not settings or not self.public_url:
            return None
        return OIDC({**settings, "base_url": self.public_url}, key_dir)

    def slack(self, users):
        """[slack]과 봇 토큰, PUBLIC_URL이 있으면 처리가 끝났을 때 올린 사람에게 슬랙 DM을 보낸다."""
        settings = self.config.get("slack")
        token = os.environ.get(settings.get("token_env", "SLACK_BOT_TOKEN")) if settings else None
        if not token or not self.public_url:
            return None
        return SlackNotifier(token, users, self.public_url)

    def slack_intake(self, jobs, users):
        """슬랙 알림을 쓰는 서버에 앱 토큰까지 있으면 채널과 봇 대화방에 올린 녹음을 받는다(slack_intake.py).

        받지 않으면 None이다. 슬랙은 연결이 여럿이면 이벤트를 나눠 보내므로 앱 토큰은 서버의 .env에만 둔다.
        """
        settings = self.config.get("slack")
        token = os.environ.get(settings.get("token_env", "SLACK_BOT_TOKEN")) if settings else None
        app_token = os.environ.get(settings.get("app_token_env", "SLACK_APP_TOKEN")) if settings else None
        if not token or not app_token or not self.public_url:
            return None
        upload_to = settings.get("upload_to", DEFAULT_UPLOAD_TO)
        return SlackIntake(jobs, users, token, self.public_url, app_token=app_token, upload_to=upload_to)

    def tracker(self):
        """[tracker]에 적은 어댑터로 이슈 트래커를 만든다. 설정이 없으면 None."""
        settings = self.config.get("tracker")
        return load_tracker(self.root, settings) if settings else None


@cache
def current():
    return Company(os.environ.get("COMPANY_DIR") or DEFAULT_DIR)
