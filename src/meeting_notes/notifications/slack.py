"""처리가 끝나면 녹음을 올린 사람에게 슬랙 DM을 보낸다.

슬랙 멤버 ID는 로그인할 때 SSO에서 받아 둔다(auth/users.py). 올린 사람은 로그인을 켠 서버에서만 남으므로,
로그인 없이 쓰는 컴퓨터나 로그인을 켜기 전에 올린 회의에는 보내지 않는다.
"""

import json
import urllib.request

POST_MESSAGE = "https://slack.com/api/chat.postMessage"


def default_send(token, channel, text, thread_ts=None):
    """슬랙은 보내지 못해도 200으로 답하므로 본문의 ok를 본다. thread_ts를 주면 그 메시지의 스레드에 단다."""
    message = {"channel": channel, "text": text, "unfurl_links": False}
    if thread_ts:
        message["thread_ts"] = thread_ts
    request = urllib.request.Request(
        POST_MESSAGE,
        data=json.dumps(message).encode(),
        headers={"Content-Type": "application/json; charset=utf-8", "Authorization": f"Bearer {token}"},
        method="POST",
    )
    with urllib.request.urlopen(request, timeout=10) as response:
        result = json.load(response)
    if not result.get("ok"):
        raise RuntimeError(result.get("error", "unknown"))


def escape(text):
    """회의 제목이 슬랙 링크 문법으로 읽히지 않게 한다."""
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


class SlackNotifier:
    def __init__(self, token, users, base_url, send=default_send):
        self.token = token
        self.users = users
        self.base_url = base_url.rstrip("/")
        self.send = send

    def notify(self, job, headline):
        owner = (job.get("owner") or {}).get("sub")
        member = self.users.slack_id(owner) if owner else None
        if not member:
            return
        link = f"{self.base_url}/#/jobs/{job['id']}"
        self.send(self.token, member, f"{headline}: <{link}|{escape(job.get('title') or job['name'])}>")
