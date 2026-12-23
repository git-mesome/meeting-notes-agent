"""회의 조회와 수정. 라우터는 요청을 받아 이 서비스를 부르기만 한다."""

import copy
import json
import logging
import os
import re
import shutil
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

from meeting_notes.errors import AppError, Conflict, NotFound, TooLarge, Upstream
from meeting_notes.jobs.access import EDIT, MANAGE, VIEW, access, require
from meeting_notes.jobs.search import plain_text, search_pattern, snippet
from meeting_notes.jobs.share import copy_markdown, render_share_html
from meeting_notes.jobs.store import ACTIVE_STATUSES, now
from meeting_notes.jobs.views import public_jobs
from meeting_notes.pipeline.audio import PARTS_DIR, find_audio, probe_duration
from meeting_notes.pipeline.documents import (
    DOCUMENT_TYPES,
    DOCUMENTS_DIR,
    MAX_DOCUMENTS_BYTES,
    document_problem,
    find_documents,
)
from meeting_notes.pipeline.notes import notes_title
from meeting_notes.pipeline.recordings import stage_recording
from meeting_notes.pipeline.spelling import fix_spelling
from meeting_notes.pipeline.templates import DEFAULT_TEMPLATE, catalog
from meeting_notes.pipeline.turns import format_transcript
from meeting_notes.speakers.embeddings import load_embeddings
from meeting_notes.speakers.names import FORBIDDEN_NAME_CHARS, SPEAKER_LABEL, apply_speaker_names, speaker_list

logger = logging.getLogger(__name__)

STILL_STOPPING_MESSAGE = "아직 멈추는 중이에요. 잠시 후 다시 시도해 주세요."
# "확인 필요" 항목의 확인 표시. 확인한 항목은 "- [x] 내용"으로 적는다.
CHECK_ITEM = re.compile(r"^\s*[-*]\s+(?:\[[ xX]\]\s+)?")
# 확인한 내용은 항목 뒤에 "— 확인: 내용"으로 붙인다.
CHECK_NOTE = " — 확인: "
TIME_REFS = re.compile(r"\s*\[\d{1,2}:\d{2}(?::\d{2})?\]")
# 아이폰 '이어 올리기' 단축어는 이 시간 안에 올린 회의에만 녹음을 붙인다.
APPEND_HOURS = 12
# 자료는 회의록을 쓰기 직전에 읽는다. 그 뒤에 붙이거나 지운 자료는 다시 써야 반영된다.
DOCUMENTS_READ_STATUSES = ("writing", "done")


def require_template(template):
    if template not in catalog():
        raise AppError("없는 양식이에요.")


class JobService:
    def __init__(self, store, worker, voices, answer, issue_links=None, memory=None):
        self.store = store
        self.worker = worker
        self.voices = voices
        self.answer = answer
        # 등록한 이슈에 트래커 주소를 붙인다(issues.service.link_issues).
        self.issue_links = issue_links or (lambda items: items)
        # 사용자가 확인해 준 사실(memory.MemoryBook). 질문 답변과 다음 회의록에 참고한다.
        self.memory = memory
        # 요청한 사람과 관리자(as_viewer). viewer가 None이면 로그인이 꺼진 것이라 모두 할 수 있다(jobs/access.py).
        self.viewer = None
        self.admins = frozenset()

    def as_viewer(self, user, admins=frozenset()):
        """요청한 사람의 권한으로 읽고 고치는 사본. 저장소와 처리 큐는 원래 서비스와 같이 쓴다."""
        scoped = copy.copy(self)
        scoped.viewer, scoped.admins = user, frozenset(admins)
        return scoped

    def visible(self, job):
        return access(job, self.viewer, self.admins)[VIEW]

    # 읽기

    def get(self, job_id, level=VIEW):
        """level은 하려는 일(보기, 고치기, 관리)이다. 권한이 없으면 403, 볼 수도 없으면 404를 낸다."""
        job = self.store.read(job_id)
        if job is None:
            raise NotFound("회의록을 찾을 수 없어요.")
        require(job, self.viewer, self.admins, level)
        return job

    @staticmethod
    def require_done(job):
        if job["status"] != "done":
            raise Conflict("아직 회의록이 완성되지 않았어요.")

    def turns(self, job_id):
        return json.loads((self.store.path(job_id) / "turns.json").read_text(encoding="utf-8"))

    def notes(self, job_id):
        return (self.store.path(job_id) / "notes.md").read_text(encoding="utf-8")

    def questions(self, job_id):
        path = self.store.path(job_id) / "questions.json"
        return json.loads(path.read_text(encoding="utf-8")) if path.exists() else []

    def speakers(self, job, turns=None):
        turns = self.turns(job["id"]) if turns is None else turns
        voiced = load_embeddings(self.store.path(job["id"]))
        return speaker_list(turns, job.get("speaker_names") or {}, job.get("auto_speakers"), voiced)

    def named_notes(self, job, speakers=None):
        """화자 라벨을 정한 이름으로 바꾼 회의록."""
        return apply_speaker_names(self.notes(job["id"]), speakers or self.speakers(job))

    def list(self):
        return public_jobs(self.store, self.visible)

    def documents(self, job_id):
        return [{"name": path.name, "size": path.stat().st_size} for path in find_documents(self.store.path(job_id))]

    def detail(self, job_id):
        job = self.get(job_id)
        view = next(view for view in public_jobs(self.store) if view["id"] == job_id)
        view["documents"] = self.documents(job_id)
        view["login"] = self.viewer is not None
        view["owner"] = job.get("owner")
        view["attendees"] = job.get("attendees") or []
        view["access"] = access(job, self.viewer, self.admins)
        if view["status"] == "done":
            # 목록을 읽기 전에 읽은 상태를 쓰면, 그 사이에 끝난 작업의 화자 이름이 빠진다.
            job = self.get(job_id)
            job_dir = self.store.path(job_id)
            view["notes"] = self.notes(job_id)
            view["turns"] = self.turns(job_id)
            view["speakers"] = self.speakers(job, view["turns"])
            view["edited"] = (job_dir / "notes.draft.md").exists()
            view["template"] = job.get("template", DEFAULT_TEMPLATE)
            # 마크다운 복사는 HTTP 주소에서 클립보드 대신 쓰는 방법이 사용자가 누른 그 순간에만 되므로 미리 만들어 둔다.
            body_only = catalog().get(view["template"], {}).get("copy_body_only", False)
            view["copy_text"] = copy_markdown(apply_speaker_names(view["notes"], view["speakers"]), body_only)
            view["questions"] = self.questions(job_id)
            view["issues"] = self.issue_links(job.get("issues") or [])
            view["documents_pending"] = bool(job.get("documents_pending"))
        return view

    def audio_path(self, job_id):
        self.get(job_id)
        return find_audio(self.store.path(job_id))

    def download(self, job_id):
        """화자 이름을 넣은 회의록과 파일 이름에 쓸 제목을 돌려준다."""
        job = self.get(job_id)
        self.require_done(job)
        speakers = self.speakers(job)
        title = apply_speaker_names(job["title"] or job["name"], speakers)
        return re.sub(r'[\\/:*?"<>|\r\n]', "_", title)[:80], self.named_notes(job, speakers)

    def share(self, job_id):
        """팀원과 나눌 HTML. 전사문, 근거 시각, 확인 필요는 빼고 화자 이름을 넣는다."""
        job = self.get(job_id)
        self.require_done(job)
        speakers = self.speakers(job)
        title = apply_speaker_names(job["title"] or job["name"], speakers)
        page = render_share_html(
            title, job["created_at"], job["duration_seconds"], bool(job.get("confirmed_at")), self.named_notes(job, speakers)
        )
        return re.sub(r'[\\/:*?"<>|\r\n]', "_", title)[:80], page

    def search(self, query):
        pattern = search_pattern(query[:100])
        if pattern is None:
            return []
        results = []
        for job in self.store.all():
            if job["status"] != "done" or not self.visible(job):
                continue
            turns = self.turns(job["id"])
            speakers = self.speakers(job, turns)
            names = {speaker["label"]: speaker["name"] for speaker in speakers}
            title = apply_speaker_names(job.get("title") or job["name"], speakers)
            notes = plain_text(self.named_notes(job, speakers))
            hits = [
                {"start": turn["start"], "speaker": names.get(turn["speaker"], ""), "text": snippet(turn["text"], found)}
                for turn in turns
                if (found := pattern.search(turn["text"]))
            ]
            in_notes = pattern.search(notes)
            if not (hits or in_notes or pattern.search(title)):
                continue
            results.append(
                {
                    "id": job["id"],
                    "title": title,
                    "created_at": job["created_at"],
                    "duration_seconds": job["duration_seconds"],
                    "notes": snippet(notes, in_notes) if in_notes else None,
                    "hits": hits[:3],
                    "hit_count": len(hits),
                }
            )
        return results

    # 올리기

    def new_job_dir(self):
        job_id = uuid.uuid4().hex
        job_dir = self.store.path(job_id)
        job_dir.mkdir()
        return job_id, job_dir

    def add(self, job_id, name, uploads, template, owner):
        """올라온 파일이 오디오인지 확인하고 처리 대기열에 넣는다.

        uploads는 (확장자, 받아 둔 파일)을 이을 순서대로 담는다. 여럿이면 처리를 시작할 때 하나로 잇는다(pipeline/audio.py).
        """
        job_dir = self.store.path(job_id)
        if len(uploads) == 1:
            targets = [job_dir / f"audio{uploads[0][0]}"]
        else:
            (job_dir / PARTS_DIR).mkdir()
            targets = [job_dir / PARTS_DIR / f"{number}{suffix}" for number, (suffix, _) in enumerate(uploads, 1)]
        for (_, incoming), target in zip(uploads, targets):
            os.replace(incoming, target)
        duration = sum(probe_duration(target) for target in targets)
        self.store.write(
            {
                "id": job_id,
                "name": name,
                "title": None,
                "status": "queued",
                "created_at": now(),
                "duration_seconds": duration,
                "error": None,
                "confirmed_at": None,
                "template": template,
                "owner": owner,
            }
        )
        self.worker.queue.put(job_id)
        return next(view for view in public_jobs(self.store) if view["id"] == job_id)

    def discard(self, job_id):
        shutil.rmtree(self.store.path(job_id), ignore_errors=True)

    def recording_upload_path(self, job_id):
        """회의에 더 올릴 녹음을 잠시 받아 둘 파일. 녹음으로 찾지 않는 확장자를 쓴다."""
        self.get(job_id, EDIT)
        return self.store.path(job_id) / f"upload-{uuid.uuid4().hex}.tmp"

    def latest_job_id(self):
        """아이폰 '이어 올리기' 단축어가 녹음을 붙일 회의: 요청한 사람이 마지막으로 올린 회의.

        로그인을 끄면 누가 올렸든 마지막 회의다. 오래된 회의에 잘못 붙지 않도록 APPEND_HOURS 안에 올린 회의만 본다.
        """
        since = datetime.now(timezone.utc) - timedelta(hours=APPEND_HOURS)
        for job in self.store.all():
            if datetime.fromisoformat(job["created_at"]) < since:
                break
            owner = (job.get("owner") or {}).get("sub")
            if self.viewer is None or (owner is not None and str(owner) == str(self.viewer["sub"])):
                return job["id"]
        raise NotFound(
            f"이어 붙일 회의가 없어요. {APPEND_HOURS}시간 안에 올린 회의에만 이어 붙여요. "
            "새 회의로 올리려면 처음 만든 단축어를 써 주세요."
        )

    def add_recording(self, job_id, suffix, incoming):
        """회의 끝에 녹음을 하나 더 잇는다. 새 녹음만 전사하고 회의록은 다시 쓴다(pipeline/recordings.py).

        처리하는 중이면 받아 두었다가 지금 처리가 끝난 뒤 이어서 처리한다(jobs/worker.py).
        앞 녹음의 화자 라벨은 그대로라 정해 둔 화자 이름도 그대로 둔다.
        """
        self.get(job_id, EDIT)
        duration = probe_duration(incoming)
        job_dir = self.store.path(job_id)
        # 처리가 끝나는 것과 엇갈리면 받아 둔 녹음이 처리되지 않으므로, 처리하는 쪽과 같은 잠금 안에서 상태를 읽고 받아 둔다.
        with self.worker.lock:
            job = self.store.read(job_id)
            active = job["status"] in ACTIVE_STATUSES
            if not active and self.worker.current_job == job_id:
                raise Conflict(STILL_STOPPING_MESSAGE)
            stage_recording(job_dir, suffix, incoming)
            self.store.update(job_id, duration_seconds=job["duration_seconds"] + duration)
        if active:
            return self.detail(job_id)
        if job["status"] == "done":
            shutil.copyfile(job_dir / "notes.md", job_dir / "notes.previous.md")
        (job_dir / "notes.draft.md").unlink(missing_ok=True)
        self.store.update(
            job_id,
            status="queued",
            # 회의록까지 만든 회의면 새 녹음만 전사한다. 처리를 시작하면 다시 어림한다.
            transcribe_seconds=duration if job["status"] == "done" else None,
            confirmed_at=None,
            error=None,
            documents_pending=False,
        )
        self.worker.queue.put(job_id)
        return self.detail(job_id)

    # 회의 자료

    def document_path(self, job_id, name, level=VIEW):
        self.get(job_id, level)
        found = next((path for path in find_documents(self.store.path(job_id)) if path.name == name), None)
        if found is None:
            raise NotFound("자료를 찾을 수 없어요.")
        return found

    def document_upload_path(self, job_id):
        """올라오는 자료를 잠시 받아 둘 파일. 확장자가 달라 자료 목록에는 보이지 않는다."""
        self.get(job_id, EDIT)
        folder = self.store.path(job_id) / DOCUMENTS_DIR
        folder.mkdir(exist_ok=True)
        return folder / f".upload-{uuid.uuid4().hex}.tmp"

    def add_document(self, job_id, name, incoming):
        """받아 둔 자료에 원래 이름을 붙인다. 같은 이름이 있으면 뒤에 번호를 붙인다."""
        try:
            original = Path(name)
            suffix = original.suffix.lower()
            if suffix not in DOCUMENT_TYPES:
                raise AppError("PDF, 이미지(png, jpg, webp, gif), 텍스트(txt, md), 웹 페이지(html) 파일만 붙일 수 있어요.")
            if problem := document_problem(incoming, suffix):
                raise AppError(problem)
            used = sum(path.stat().st_size for path in find_documents(self.store.path(job_id)))
            if used + incoming.stat().st_size > MAX_DOCUMENTS_BYTES:
                raise TooLarge(f"자료는 한 회의에 모두 합쳐 {MAX_DOCUMENTS_BYTES // 1024**2}MB까지 붙일 수 있어요.")
            stem = re.sub(r"[\\/:*?\"<>|\x00-\x1f]", "_", original.stem).strip()[:80] or "자료"
            target = incoming.with_name(f"{stem}{suffix}")
            number = 2
            while target.exists():
                target = incoming.with_name(f"{stem} ({number}){suffix}")
                number += 1
            os.replace(incoming, target)
        finally:
            incoming.unlink(missing_ok=True)
        # 올리는 동안 회의록 쓰기가 시작됐을 수 있어 상태를 다시 읽는다.
        self.mark_documents_changed(self.get(job_id))
        return self.detail(job_id)

    def delete_document(self, job_id, name):
        path = self.document_path(job_id, name, EDIT)
        path.unlink()
        self.mark_documents_changed(self.get(job_id))
        return self.detail(job_id)

    def mark_documents_changed(self, job):
        """이미 회의록을 쓰기 시작했으면 다시 써야 반영된다고 표시한다."""
        if job["status"] in DOCUMENTS_READ_STATUSES:
            self.store.update(job["id"], documents_pending=True)

    def requeue_interrupted(self):
        """처리 중에 서버가 꺼졌던 작업을 오래된 순서대로 다시 넣는다."""
        interrupted = [job for job in self.store.all() if job["status"] in ACTIVE_STATUSES]
        for job in sorted(interrupted, key=lambda job: job["created_at"]):
            self.store.update(job["id"], status="queued", documents_pending=False)
            self.worker.queue.put(job["id"])

    # 고치기

    def write_notes(self, job_id, notes):
        notes_path = self.store.path(job_id) / "notes.md"
        temp = notes_path.with_suffix(".tmp")
        temp.write_text(notes, encoding="utf-8")
        os.replace(temp, notes_path)

    def edit_notes(self, job_id, notes):
        job = self.get(job_id, EDIT)
        self.require_done(job)
        notes = fix_spelling(notes)
        draft_path = self.store.path(job_id) / "notes.draft.md"
        if not draft_path.exists():
            shutil.copyfile(self.store.path(job_id) / "notes.md", draft_path)
        self.write_notes(job_id, notes)
        self.store.update(job_id, title=notes_title(notes, job["name"]), confirmed_at=None)
        return self.detail(job_id)

    def set_check(self, job_id, index, done, note="", remember=False):
        """확인 필요 절의 index번째 항목에 확인 표시를 하거나 지운다. 내용은 그대로라 확정은 풀지 않는다.

        note는 확인한 내용이다. remember면 다음 회의록과 질문 답변에 참고하도록 등록한다.
        """
        job = self.get(job_id, EDIT)
        self.require_done(job)
        lines = self.notes(job_id).split("\n")
        in_checks, count = False, -1
        for number, line in enumerate(lines):
            if line.startswith("## "):
                in_checks = line[3:].strip().startswith("확인 필요")
                continue
            if in_checks and CHECK_ITEM.match(line):
                count += 1
                if count == index:
                    body = CHECK_ITEM.sub("", line, count=1).split(CHECK_NOTE, 1)[0].rstrip()
                    note = " ".join(note.split())
                    if done:
                        lines[number] = f"- [x] {body}{CHECK_NOTE}{note}" if note else f"- [x] {body}"
                    else:
                        lines[number] = f"- {body}"
                    break
        else:
            raise NotFound("확인할 항목을 찾을 수 없어요.")
        self.write_notes(job_id, "\n".join(lines))
        if done and note and remember and self.memory is not None:
            question = apply_speaker_names(TIME_REFS.sub("", body), self.speakers(job)).strip()
            self.memory.add(question, note, job_id)
        return self.detail(job_id)

    def rename_speaker(self, job_id, label, name, remember):
        job = self.get(job_id, EDIT)
        self.require_done(job)
        if not SPEAKER_LABEL.fullmatch(label) or all(turn["speaker"] != label for turn in self.turns(job_id)):
            raise NotFound("화자를 찾을 수 없어요.")
        name = " ".join(name.split())
        if FORBIDDEN_NAME_CHARS.search(name):
            raise AppError("이름에 | * [ ] 기호는 쓸 수 없어요.")
        if remember and name:
            embedding = load_embeddings(self.store.path(job_id)).get(label)
            if embedding is None:
                raise Conflict("이 회의에는 목소리 정보가 없어요. 새로 올린 녹음부터 등록할 수 있어요.")
            owner = {"sub": str(self.viewer["sub"]), "name": self.viewer["name"]} if self.viewer else None
            self.voices.register(name, embedding, owner)
        names = dict(job.get("speaker_names") or {})
        if name:
            names[label] = name
        else:
            names.pop(label, None)
        auto = {key: value for key, value in (job.get("auto_speakers") or {}).items() if key != label}
        self.store.update(job_id, speaker_names=names, auto_speakers=auto, confirmed_at=None)
        return self.detail(job_id)

    def ask(self, job_id, question):
        job = self.get(job_id)
        self.require_done(job)
        turns = self.turns(job_id)
        speakers = self.speakers(job, turns)
        transcript = apply_speaker_names(format_transcript(turns), speakers)
        question = question.strip()
        try:
            facts = self.memory.facts() if self.memory is not None else []
            text = self.answer(transcript, self.named_notes(job, speakers), question, facts=facts)
        except Exception as error:
            logger.error("작업 %s 질문에 답하지 못했다", job_id, exc_info=error)
            raise Upstream("답을 받지 못했어요. 잠시 후 다시 시도해 주세요.") from error
        item = {"question": question, "answer": text, "asked_at": now()}
        questions = self.questions(job_id) + [item]
        (self.store.path(job_id) / "questions.json").write_text(json.dumps(questions, ensure_ascii=False), encoding="utf-8")
        return item

    def confirm(self, job_id):
        self.require_done(self.get(job_id, EDIT))
        self.store.update(job_id, confirmed_at=now())
        return self.detail(job_id)

    def set_access(self, job_id, subs, private, users):
        """참석자와 "참석자만 보기"를 정한다. 참석자는 이 앱에 로그인한 적이 있는 사람(users) 중에서 고른다."""
        job = self.get(job_id, MANAGE)
        owner = (job.get("owner") or {}).get("sub")
        attendees = []
        for sub in dict.fromkeys(str(sub) for sub in subs):
            if owner is not None and sub == str(owner):
                continue
            person = users.get(sub)
            if person is None:
                raise NotFound("참석자로 고른 사람을 찾을 수 없어요. 한 번 이상 로그인한 사람만 고를 수 있어요.")
            attendees.append(person)
        self.store.update(job_id, attendees=attendees, private=private)
        return self.detail(job_id)

    # 처리 다시 하기, 멈추기, 지우기

    def regenerate(self, job_id, template):
        job = self.get(job_id, EDIT)
        self.require_done(job)
        require_template(template)
        if self.worker.is_running(job_id):
            raise Conflict(STILL_STOPPING_MESSAGE)
        job_dir = self.store.path(job_id)
        shutil.copyfile(job_dir / "notes.md", job_dir / "notes.previous.md")
        (job_dir / "notes.draft.md").unlink(missing_ok=True)
        self.store.update(
            job_id, status="queued", template=template, confirmed_at=None, error=None, documents_pending=False
        )
        self.worker.queue.put(job_id)
        return self.detail(job_id)

    def retry(self, job_id):
        job = self.get(job_id, EDIT)
        if job["status"] not in ("failed", "canceled"):
            raise Conflict("실패하거나 멈춘 작업만 다시 시작할 수 있어요.")
        if self.worker.is_running(job_id):
            raise Conflict(STILL_STOPPING_MESSAGE)
        self.store.update(job_id, status="queued", error=None, documents_pending=False)
        self.worker.queue.put(job_id)
        return self.detail(job_id)

    def cancel(self, job_id):
        job = self.get(job_id, EDIT)
        if job["status"] not in ACTIVE_STATUSES:
            raise Conflict("처리 중인 작업만 멈출 수 있어요.")
        self.worker.cancel(job_id)
        return self.detail(job_id)

    def delete(self, job_id):
        job = self.get(job_id, MANAGE)
        if job["status"] in ACTIVE_STATUSES:
            raise Conflict("처리 중인 회의록은 먼저 멈춰 주세요.")
        if self.worker.is_running(job_id):
            raise Conflict(STILL_STOPPING_MESSAGE)
        shutil.rmtree(self.store.path(job_id))
