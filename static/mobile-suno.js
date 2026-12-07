"use strict";

const form = document.querySelector("#job-form");
const start = document.querySelector("#start");
const feedback = document.querySelector("#feedback");
const running = new Set(["queued", "generating", "uploading"]);
let requestId = crypto.randomUUID();

function link(label, url, hosts) {
  try {
    const target = new URL(url);
    if (target.protocol !== "https:" || !hosts.includes(target.hostname)) return null;
    const element = document.createElement("a");
    element.href = target.href;
    element.textContent = label;
    element.target = "_blank";
    element.rel = "noopener noreferrer";
    return element;
  } catch {
    return null;
  }
}

function showJobs(jobs) {
  const results = document.querySelector("#results");
  results.replaceChildren();
  if (!jobs.length) results.textContent = "아직 작업이 없습니다.";
  for (const job of jobs) {
    const item = document.createElement("article");
    const title = document.createElement("h3");
    title.textContent = job.style;
    const message = document.createElement("p");
    message.textContent = job.message;
    item.append(title, message);
    if (job.status === "download_approval") {
      const approval = document.createElement("button");
      approval.textContent = "다운로드 크레딧 최대 2개 사용 승인";
      approval.addEventListener("click", async () => {
        approval.disabled = true;
        try {
          const response = await fetch("/mobile/api/jobs/" + encodeURIComponent(job.id) + "/approve-download", {
            method: "POST",
          });
          const data = await response.json();
          feedback.textContent = response.ok ? "다운로드를 승인했습니다." : (data.detail || "승인을 처리할 수 없습니다.");
        } catch {
          feedback.textContent = "다운로드 승인 결과를 확인하지 못했습니다.";
        }
        await refresh();
      });
      item.append(approval);
    }
    const list = document.createElement("ol");
    for (const output of job.outputs) {
      const row = document.createElement("li");
      const suno = link("Suno 듣기", output.suno_url, ["suno.com"]);
      if (suno) row.append(suno);
      if (output.youtube_privacy === "unlisted") {
        const youtube = link("YouTube 듣기", output.youtube_url, ["youtu.be"]);
        if (youtube) row.append(" · ", youtube);
      } else if (output.youtube_id) {
        row.append(output.youtube_privacy === "private" ? " · YouTube 비공개" : " · YouTube 일부공개 미확인");
      }
      const studio = link("YouTube Studio", output.youtube_studio_url, ["studio.youtube.com"]);
      if (studio) row.append(" · ", studio);
      list.append(row);
    }
    if (list.childNodes.length) item.append(list);
    results.append(item);
  }
}

let polling;
async function refresh() {
  clearTimeout(polling);
  try {
    const response = await fetch("/mobile/api/status", {cache: "no-store"});
    if (!response.ok) throw new Error();
    const status = await response.json();
    document.querySelector("#connection").textContent =
      (status.suno_connected ? "Suno 연결됨" : "Suno 연결 필요") + " / " +
      (status.youtube_ready ? "무지개 레코드 연결됨" : "스튜디오 홈에서 무지개 레코드 연결 필요");
    document.querySelector("#connect").textContent = status.suno_connected ? "Suno 다시 연결" : "Suno 연결";
    const active = status.jobs.some((job) => running.has(job.status));
    start.disabled = active || !status.suno_connected || !status.youtube_ready;
    showJobs(status.jobs);
    if (active) polling = setTimeout(refresh, 8000);
  } catch {
    start.disabled = true;
    document.querySelector("#connection").textContent = "연결 상태를 읽지 못했습니다. 잠시 후 다시 확인합니다.";
    polling = setTimeout(refresh, 12000);
  }
}

if (new URLSearchParams(location.search).get("suno") === "error") {
  feedback.textContent = "Suno 승인을 완료하지 못했습니다. 다시 연결해 주세요.";
}
form.addEventListener("submit", async (event) => {
  event.preventDefault();
  start.disabled = true;
  const fields = Object.fromEntries(new FormData(form));
  try {
    const response = await fetch("/mobile/api/jobs", {
      method: "POST", headers: {"Content-Type": "application/json"},
      body: JSON.stringify({...fields, request_id: requestId}),
    });
    const job = await response.json();
    if (!response.ok) {
      feedback.textContent = typeof job.detail === "string" ? job.detail : "입력값을 다시 확인하세요.";
    } else {
      requestId = crypto.randomUUID();
      form.reset();
      feedback.textContent = "요청을 받았습니다.";
    }
  } catch {
    feedback.textContent = "요청 결과를 확인하지 못했습니다. 같은 입력으로 다시 제출할 수 있습니다.";
  }
  await refresh();
});
refresh();
