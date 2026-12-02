const historyTaskDeletion = {
  "btn-load-record": ["task-record-select", "/api/task-records", async id => {
    if (selectedTaskRecord?.id === id) await loadTaskRecord("");
    await refreshTaskRecords();
  }, "#task-record-msg"],
  "dy-load-record": ["dy-record-select", "/api/task-records", async id => {
    if (dyRecord?.id === id) {
      dyRecord = null;
      $("#dy-record-summary").textContent = "当前草稿已保留。";
    }
    await refreshDouyinRecords();
  }, "#dy-message", "?platform=douyin"],
  "yt-load-record": ["yt-record-select", "/api/youtube/tasks", async id => {
    if (ytRecord?.id === id) { ytRecord = null; showYouTubeRecord(); }
    await refreshYouTubeRecords();
  }, "#yt-run-message"],
  "yt-queue-load": ["yt-queue-select", "/api/youtube/queues", async id => {
    if (ytQueue?.id === id) { ytQueue = null; showYouTubeQueue(); }
    await refreshYouTubeQueues();
  }, "#yt-queue-message"],
  "xe-load-record": ["xe-record-select", "/api/xiaoetong/tasks", async id => {
    if (xeRecord?.id === id) { xeRecord = null; showXiaoetongRecord(); }
    await refreshXiaoetongRecords();
  }, "#xe-run-message"],
  "xe-queue-load": ["xe-queue-select", "/api/xiaoetong/queues", async id => {
    if (xeQueue?.id === id) { xeQueue = null; showXiaoetongQueue(); }
    await refreshXiaoetongQueues();
  }, "#xe-queue-message"],
};

function showTaskDeletion(path, label, afterDelete) {
  const dialog = $("#delete-task-dialog");
  const checkbox = $("#delete-task-artifacts");
  const cancel = $("#delete-task-cancel"), confirm = $("#delete-task-confirm");
  const feedback = $("#delete-task-feedback");
  $("#delete-task-target").textContent = label;
  checkbox.checked = false;
  feedback.textContent = "";
  cancel.onclick = () => dialog.close();
  dialog.oncancel = event => { if (confirm.disabled) event.preventDefault(); };
  $("#delete-task-form").onsubmit = async event => {
    event.preventDefault();
    if (confirm.disabled) return;
    checkbox.disabled = cancel.disabled = confirm.disabled = true;
    try {
      const separator = path.includes("?") ? "&" : "?";
      const response = await fetch(path + separator + "delete_artifacts=" + checkbox.checked, { method: "DELETE" });
      if (!response.ok) {
        const data = await response.json();
        throw new Error(errorText(data.detail, "删除任务失败"));
      }
      dialog.close();
      await afterDelete();
    } catch (err) {
      feedback.textContent = err.message || "删除任务失败，请重试。";
    } finally {
      checkbox.disabled = cancel.disabled = confirm.disabled = false;
    }
  };
  dialog.showModal();
}

for (const button of $$("[data-delete-history]")) {
  const [selectId, path, refresh, status, suffix = ""] = historyTaskDeletion[button.dataset.deleteHistory];
  const select = $("#" + selectId);
  const update = () => { button.disabled = !select.value || select.disabled; };
  select.addEventListener("change", update);
  new MutationObserver(update).observe(select, { childList: true, attributes: true, attributeFilter: ["disabled"] });
  update();
  button.onclick = () => {
    const id = select.value;
    if (!id || select.disabled) return;
    showTaskDeletion(path + "/" + encodeURIComponent(id) + suffix, select.selectedOptions[0].textContent, async () => {
      await refresh(id);
      await syncTask();
      await refreshLibrary().catch(() => {});
      $(status).className = "form-msg";
      $(status).textContent = "任务已删除。";
      renderReview();
    });
  };
}

$("#dy-collection-task-select").addEventListener("change", updateDouyinControls);
$("#dy-collection-task-delete").onclick = () => {
  const select = $("#dy-collection-task-select");
  const collectionId = dyCollection?.id, taskId = select.value;
  if (select.disabled || !taskId || !dyCollection?.transcription_tasks?.some(task => task.id === taskId)) return;
  const path = "/api/douyin/collections/" + encodeURIComponent(collectionId) + "/task?task_id=" + encodeURIComponent(taskId);
  showTaskDeletion(path, select.selectedOptions[0].textContent, async () => {
    await syncTask();
    await loadDouyinCollection();
    await refreshLibrary().catch(() => {});
    douyinMessage("所选转写任务已删除，来源清单已保留。");
  });
};

$("#distill-delete").onclick = () => {
  const job = distillDetail;
  if (!job || job.status === "running") return;
  showTaskDeletion("/api/analysis/jobs/" + encodeURIComponent(job.id), job.title, async () => {
    $("#distill-detail-dialog").close();
    await showDistillTasks();
    $("#distill-jobs-message").textContent = "任务已删除。";
  });
};
