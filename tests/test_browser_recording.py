"""브라우저 녹음기(MediaRecorder)가 만든 webm. 길이가 적혀 있지 않아 다시 싸서 받는다(pipeline/audio.py의 accept_upload)."""

import subprocess

import pytest

from meeting_notes.errors import AppError
from meeting_notes.pipeline.audio import accept_upload, probe_duration
from tests.test_app import make_client


@pytest.fixture(scope="module")
def streamed_webm():
    # 파이프로 내보내면 ffmpeg도 MediaRecorder처럼 되돌아가 길이와 탐색 표를 적지 못한다.
    return subprocess.run(
        ["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "sine=frequency=440:duration=2", "-c:a", "libopus", "-f", "webm", "pipe:1"],
        check=True,
        capture_output=True,
    ).stdout


def test_streamed_webm_is_repacked_with_duration(tmp_path, streamed_webm):
    audio = tmp_path / "audio.webm"
    audio.write_bytes(streamed_webm)
    with pytest.raises(AppError):
        probe_duration(audio)

    assert accept_upload(audio) == pytest.approx(2.0, abs=0.2)
    # 다시 싼 파일로 바꿔 두므로 나중에 재는 곳(이어 붙이기, 재생)도 길이를 안다.
    assert probe_duration(audio) == pytest.approx(2.0, abs=0.2)
    assert [path.name for path in tmp_path.iterdir()] == ["audio.webm"]


def test_browser_recording_upload_is_accepted(tmp_path, streamed_webm):
    def process(audio, out_dir, on_stage, on_process=None):
        raise RuntimeError("이 시험은 올리기까지만 본다")

    with make_client(tmp_path, process=process) as client:
        response = client.post("/api/jobs", files={"file": ("회의 녹음 2026-01-05 10-00.webm", streamed_webm, "audio/webm")})
    assert response.status_code == 201
    assert response.json()["duration_seconds"] == pytest.approx(2.0, abs=0.2)
