/* 회의록 화면의 더보기 메뉴와 양식 바꾸기. */

import { api, jsonOptions, loadTemplates } from "./api.js";
import { route } from "./router.js";
import { renderEditor } from "./notes.js";
import { pickRecording } from "./recordings.js";
import { deleteJob } from "./screen.js";
import { confirmSheet, copyText, el, icon, openSheet, toast } from "./ui.js";

export async function openTemplateMenu(job) {
  let templates;
  try {
    templates = await loadTemplates();
  } catch (error) {
    toast(error.message, true);
    return;
  }
  openSheet((close) => [
    el("h2", { text: "어떤 양식으로 다시 쓸까요?" }),
    el("p", { text: "전사는 다시 하지 않고 회의록만 새로 써요." }),
    el(
      "div",
      { class: "sheet-menu template-menu" },
      ...templates.map((template) =>
        el(
          "button",
          {
            class: "sheet-item",
            type: "button",
            onclick: async () => {
              close();
              const agreed = await confirmSheet({
                title: `'${template.label}' 양식으로 다시 쓸까요?`,
                body: "지금 회의록은 새 내용으로 바뀌고, 직접 수정한 내용도 사라져요. API 비용이 들어요.",
                action: "다시 쓰기",
              });
              if (!agreed) return;
              try {
                await api(`/api/jobs/${job.id}/regenerate`, jsonOptions("POST", { template: template.key }));
                route();
              } catch (error) {
                toast(error.message, true);
              }
            },
          },
          el(
            "span",
            { class: "template-text" },
            el("strong", { text: template.label }),
            el("small", { text: template.description }),
          ),
          template.key === job.template ? el("span", { class: "badge", text: "지금 양식" }) : null,
        ),
      ),
    ),
  ]);
}

export function openMoreMenu(job, { onDocuments, onPeople }) {
  // 할 수 없는 일은 메뉴에서 뺀다(jobs/access.py). 자료는 고칠 수 없어도 붙은 것이 있으면 내려받게 한다.
  const can = job.access;
  const item = (iconName, label, onclick, extra = "") =>
    el("button", { class: `sheet-item ${extra}`.trim(), type: "button", onclick }, icon(iconName), label);
  openSheet((close) => {
    const then = (action) => () => {
      close();
      action();
    };
    return [
      el(
        "div",
        { class: "sheet-menu" },
        can.edit ? item("rewrite", "다른 양식으로 다시 쓰기", then(() => openTemplateMenu(job))) : null,
        can.edit ? item("voice", "녹음 더 올리기", then(() => pickRecording(job))) : null,
        can.edit || job.documents.length
          ? item("upload", can.edit ? "회의 자료 붙이기" : "회의 자료 보기", then(onDocuments))
          : null,
        can.manage && job.login ? item("people", "참석자와 공개 범위", then(onPeople)) : null,
        can.edit ? item("pencil", "마크다운으로 전체 수정", then(() => renderEditor(job))) : null,
        // 회사 양식이면 제목, 액션 아이템, 확인 필요를 뺀 회사 양식만 복사한다(jobs/share.py의 copy_markdown).
        job.copy_text ? item("copy", "마크다운 복사", then(() => copyText(job.copy_text, "마크다운 복사"))) : null,
        el(
          "a",
          { class: "sheet-item", href: `/api/jobs/${job.id}/download`, onclick: close },
          icon("download"),
          "내려받기",
        ),
        el(
          "a",
          { class: "sheet-item", href: `/api/jobs/${job.id}/share`, onclick: close },
          icon("download"),
          "공유용 HTML 내려받기",
        ),
        can.manage ? item("trash", "삭제하기", then(() => deleteJob(job)), "danger") : null,
      ),
    ];
  });
}
