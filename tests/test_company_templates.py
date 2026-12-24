"""회사 양식(company.toml [templates])과 마크다운 복사(jobs/share.py의 copy_markdown)."""

import json
import time

import pytest
from fastapi.testclient import TestClient

from meeting_notes import settings
from meeting_notes.jobs.share import copy_markdown, render_body
from meeting_notes.main import create_app
from meeting_notes.pipeline.templates import catalog, default_template, system_prompt
from tests.test_app import tone  # noqa: F401

COMPANY_TOML = '''
[templates.team]
label = "팀 회의"
description = "업무별로 정리해요"
default = true
format = """
## 제품 A
- 금일 언급 없음

## 유지보수
- 1.0
  - 고객사 가: 금일 언급 없음
  - 고객사 나: 금일 언급 없음

## 공통/기타
- 도구: 금일 언급 없음
"""
rules = """
- 내용 줄마다 끝에 맡은 사람을 "@이름"으로 붙인다. 예: "- 배포 일정 확정 @홍길동"
"""
'''

TEAM_NOTES = """# 회의록: 팀 회의

## 제품 A
- 배포 일정 확정 [03:10]

## 유지보수
- 1.0
  - 고객사 가: SPEAKER_00 담당으로 패치 전달 [05:00]
  - 고객사 나: 금일 언급 없음

## 공통/기타
- 도구: 금일 언급 없음

## 액션 아이템
| 담당 | 할 일 | 기한 | 근거 |
|---|---|---|---|
| SPEAKER_00 | 패치 전달 | 미정 | [05:00] |

## 확인 필요
- 고객사 이름 표기 [05:00]
"""
TURNS = [{"start": 0.0, "end": 4.0, "speaker": "SPEAKER_00", "text": "패치는 제가 보낼게요."}]


@pytest.fixture
def company(tmp_path, monkeypatch):
    root = tmp_path / "company"
    root.mkdir()
    (root / "company.toml").write_text(COMPANY_TOML, encoding="utf-8")
    loaded = settings.Company(root)
    monkeypatch.setattr(settings, "current", lambda: loaded)
    return loaded


def test_company_template_joins_catalog_as_default(company):
    assert set(catalog()) == {"general", "weekly", "client", "technical", "team"}
    assert default_template() == "team"
    prompt = system_prompt("team")
    # 회사가 정한 절 앞뒤로 앱 기능에 쓰는 제목, 액션 아이템, 확인 필요가 붙는다.
    assert prompt.index("# 회의록: <회의 주제>") < prompt.index("## 제품 A") < prompt.index("## 액션 아이템")
    assert "  - 고객사 가: 금일 언급 없음" in prompt and "## 확인 필요" in prompt
    assert "다룬 항목만 그 문구 대신 내용을 쓴다" in prompt
    # 이 양식에만 더한 규칙은 앱이 정한 본문 규칙 뒤에 붙는다.
    assert prompt.index("다룬 항목만 그 문구 대신 내용을 쓴다") < prompt.index('"@이름"으로 붙인다')
    assert prompt.endswith('예: "- 배포 일정 확정 @홍길동"')


def test_without_company_templates_general_stays_default():
    assert default_template() == "general"
    assert "team" not in catalog()
    # 회사 양식을 지운 뒤 그 양식의 회의를 다시 처리하면 일반 회의로 쓴다.
    assert system_prompt("team") == system_prompt("general")


def test_copy_keeps_only_company_sections_for_company_template():
    copied = copy_markdown(TEAM_NOTES, body_only=True)
    assert copied.startswith("## 제품 A\n- 배포 일정 확정\n")
    assert "  - 고객사 가: SPEAKER_00 담당으로 패치 전달\n" in copied
    for gone in ("# 회의록", "## 액션 아이템", "## 확인 필요", "[05:00]"):
        assert gone not in copied
    assert copied.endswith("- 도구: 금일 언급 없음\n")


def test_copy_of_builtin_template_drops_checks_and_evidence_only():
    copied = copy_markdown(TEAM_NOTES)
    assert copied.startswith("# 회의록: 팀 회의\n") and "## 액션 아이템" in copied
    assert "| 담당 | 할 일 | 기한 |\n| --- | --- | --- |\n| SPEAKER_00 | 패치 전달 | 미정 |" in copied
    assert "## 확인 필요" not in copied and "[03:10]" not in copied


def test_share_html_keeps_one_level_of_nesting():
    html = render_body("- 1.0\n  - 고객사 가: 패치\n  - 고객사 나: 없음\n- 2.0\n1. 첫째\n   - 덧붙임")
    assert html == (
        "<ul><li>1.0<ul><li>고객사 가: 패치</li><li>고객사 나: 없음</li></ul></li><li>2.0</li></ul>\n"
        "<ol><li>첫째<ul><li>덧붙임</li></ul></li></ol>"
    )


def test_shortcut_upload_uses_company_default_and_detail_offers_copy(company, tmp_path, tone):
    def process(audio, out_dir, on_stage, on_process):
        on_stage("transcribing")
        (out_dir / "turns.json").write_text(json.dumps(TURNS, ensure_ascii=False), encoding="utf-8")
        on_stage("writing")
        (out_dir / "notes.md").write_text(TEAM_NOTES, encoding="utf-8")
        return {"input_tokens": 1, "output_tokens": 1}

    app = create_app(data_dir=tmp_path / "jobs", process=process, tracker=None, auth=None)
    with TestClient(app, base_url="http://127.0.0.1") as client:
        templates = client.get("/api/templates").json()
        assert [item["key"] for item in templates if item["default"]] == ["team"]
        # 단축어는 양식을 고르지 않고 본문으로 올린다.
        job_id = client.post("/api/jobs", content=tone, headers={"Content-Type": "audio/x-m4a"}).json()["id"]
        deadline = time.time() + 20
        while (job := client.get(f"/api/jobs/{job_id}").json())["status"] != "done":
            assert time.time() < deadline and job["status"] != "failed", job
            time.sleep(0.02)
        assert job["template"] == "team"
        client.put(f"/api/jobs/{job_id}/speakers/SPEAKER_00", json={"name": "홍길동"})
        copied = client.get(f"/api/jobs/{job_id}").json()["copy_text"]
    assert copied.startswith("## 제품 A") and "홍길동 담당으로 패치 전달" in copied
    assert "## 액션 아이템" not in copied
