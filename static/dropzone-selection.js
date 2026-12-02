(() => {
  function candidate(report) {
    return report?.status === "found" && typeof report.sha256 === "string" &&
      /^[a-f0-9]{64}$/.test(report.sha256) &&
      report.url === `https://www.virustotal.com/gui/file/${report.sha256}`;
  }
  window.MareDropzoneCandidate = candidate;
  const root = document.getElementById("indicator-workspace");
  if (!root) return;
  const button = document.getElementById("dropzone-submit");
  const dialog = document.getElementById("dropzone-selection");
  let jobs = [];
  let destination;
  let reason = "Checking transfer readiness…";
  let timer;
  let statusGeneration = 0;

  function fileFor(hash, indicatorId) {
    for (const job of jobs) {
      if (destination && destination !== job.destination) continue;
      const file = job.files.find(item => item.sha256 === hash &&
        (!indicatorId || item.indicator_ids.includes(indicatorId)));
      if (file) return file;
    }
  }
  window.MareDropzoneOutcome = fileFor;

  async function refreshJobs() {
    clearTimeout(timer);
    const generation = ++statusGeneration;
    try {
      const response = await fetch(root.dataset.dropzoneJobs, { cache: "no-store", redirect: "error" });
      if (!response.ok) throw new Error("Unable to read DropZone status.");
      const payload = await response.json();
      if (generation !== statusGeneration) return;
      jobs = payload.jobs;
      destination = payload.destination;
      reason = payload.reason;
      root.dispatchEvent(new Event("dropzone-status-updated"));
      if (jobs.some(job => ["Queued", "Validating", "Processing"].includes(job.state))) {
        timer = setTimeout(refreshJobs, 2000);
      }
    } catch {
      if (generation !== statusGeneration) return;
      reason = "Could not load DropZone submission status.";
    }
    if (dialog?.open) dialog.dispatchEvent(new Event("job-status-updated"));
  }
  refreshJobs();
  if (!button || !dialog) return;

  const status = document.getElementById("dropzone-selection-status");
  const results = document.getElementById("dropzone-selection-results");
  const count = document.getElementById("dropzone-selection-count");
  const rows = results.querySelector("tbody");
  const submit = document.getElementById("dropzone-confirm-submit");
  const confirm = document.getElementById("dropzone-confirm");
  const confirmation = document.getElementById("dropzone-confirm-row");
  const jobStatus = document.getElementById("dropzone-job-status");
  const cancel = document.getElementById("dropzone-job-cancel");
  const close = document.getElementById("dropzone-close");
  const submitReason = document.getElementById("dropzone-confirm-reason");
  const jobFiles = document.getElementById("dropzone-job-files");
  let pendingRequest;
  let submitting = false;
  let submissionMessage = "";
  let confirmationId;

  const selected = () => [...rows.querySelectorAll("input:checked")].map(input => input.value);
  function renderJobs() {
    const job = jobs.find(item => !destination || item.destination === destination);
    const states = job?.files.reduce((counts, file) => {
      counts[file.state] = (counts[file.state] || 0) + 1;
      return counts;
    }, {}) || {};
    const summary = job ? `Latest job ${job.state} · ${job.files.length} files · ` +
      ["Queued", "Validating", "Processing", "Completed", "Failed", "Cancelled", "Interrupted"]
        .map(state => `${states[state] || 0} ${state.toLowerCase()}`).join(", ") : "";
    cancel.hidden = !job?.cancel_url;
    cancel.dataset.url = job?.cancel_url || "";
    jobStatus.textContent = [submissionMessage, summary].filter(Boolean).join(" ");
    close.textContent = job || submitting ? "Close" : "Cancel selection";
    jobFiles.replaceChildren();
    jobFiles.hidden = !job;
    for (const file of job?.files || []) {
      const item = document.createElement("li");
      item.textContent = [file.sha256, file.state, file.error].filter(Boolean).join(" · ");
      jobFiles.append(item);
    }
    for (const row of rows.rows) {
      const input = row.querySelector("input");
      const state = fileFor(input.value)?.state;
      row.cells[3].textContent = state || "Not submitted";
      const locked = ["Queued", "Validating", "Processing", "Completed", "Interrupted"].includes(state);
      input.disabled = submitting || locked;
      if (locked) input.checked = false;
    }
    const total = selected().length;
    count.textContent = `${total} selected for review.`;
    confirmation.hidden = Boolean(reason);
    confirm.disabled = submitting || total === 0 || total > 100;
    const validation = !total ? "Select at least one file." : total > 100 ? "Select at most 100 files." :
      !confirm.checked ? "Confirm the selected files and destination to continue." : "";
    submitReason.textContent = reason || (submitting ? "" : validation);
    submit.textContent = submitting ? "Submitting…" : total ? `Submit selected files (${total})` : "Submit selected files";
    submit.disabled = submitting || Boolean(reason || validation);
  }
  rows.addEventListener("change", () => {
    confirm.checked = false;
    confirmationId = undefined;
    renderJobs();
  });
  confirm.addEventListener("change", renderJobs);
  dialog.addEventListener("job-status-updated", renderJobs);
  dialog.addEventListener("close", () => {
    if (dialog.open) return;
    pendingRequest?.abort();
    rows.replaceChildren();
    confirm.checked = false;
    confirmationId = undefined;
  });
  cancel.addEventListener("click", async () => {
    if (cancel.hidden || cancel.disabled) return;
    cancel.disabled = true;
    try {
      const response = await fetch(cancel.dataset.url, {
        method: "POST", redirect: "error", body: new URLSearchParams({ csrf: root.dataset.csrf }),
      });
      const data = await response.json();
      submissionMessage = data.error || data.message;
      await refreshJobs();
    } catch {
      submissionMessage = "Could not request cancellation. Reload the submission status.";
    } finally {
      cancel.disabled = false;
      renderJobs();
    }
  });
  submit.addEventListener("click", async () => {
    if (submit.disabled) return;
    submitting = true;
    submissionMessage = "Confirming submission…";
    renderJobs();
    try {
      const form = new FormData();
      form.set("csrf", root.dataset.csrf);
      form.set("confirmed", "1");
      confirmationId ||= Array.from(crypto.getRandomValues(new Uint8Array(16)), byte => byte.toString(16).padStart(2, "0")).join("");
      form.set("request_id", confirmationId);
      form.set("destination", dialog.dataset.destination);
      for (const hash of selected()) form.append("sha256", hash);
      const response = await fetch(root.dataset.dropzoneJobs, { method: "POST", body: form, redirect: "error" });
      const data = await response.json().catch(() => ({}));
      if (!response.ok) {
        submissionMessage = data.error || `Submission failed (HTTP ${response.status}). Refresh the case and try again.`;
        await refreshJobs();
        return;
      }
      if (!data.id && !data.existing?.length) throw new Error("Unrecognized submission response.");
      submissionMessage = data.message || "Submission queued.";
      confirm.checked = false;
      await refreshJobs();
    } catch {
      submissionMessage = "Could not confirm the submission. Reload status before retrying.";
    } finally {
      submitting = false;
      renderJobs();
    }
  });
  button.addEventListener("click", async () => {
    pendingRequest?.abort();
    const controller = new AbortController();
    pendingRequest = controller;
    rows.replaceChildren();
    results.hidden = count.hidden = true;
    confirm.checked = false;
    submissionMessage = "";
    status.textContent = "Loading saved VirusTotal results…";
    renderJobs();
    dialog.showModal();
    refreshJobs();
    try {
      const response = await fetch(root.dataset.vtReports, {
        cache: "no-store", redirect: "error", signal: controller.signal,
      });
      if (!response.ok) throw new Error("Unable to load saved results.");
      const payload = await response.json();
      const files = new Map();
      for (const report of Object.values(payload.integrations)) {
        if (!candidate(report)) continue;
        const related = files.get(report.sha256) || [];
        related.push(report);
        files.set(report.sha256, related);
      }
      if (controller.signal.aborted || !dialog.open) return;
      status.textContent = files.size ? "" : "No eligible saved VirusTotal file results.";
      for (const [hash, associations] of files) {
        const row = rows.insertRow();
        const checkbox = document.createElement("input");
        checkbox.type = "checkbox";
        checkbox.value = hash;
        checkbox.setAttribute("aria-label", `Select ${hash} for review`);
        row.insertCell().append(checkbox);
        const hashCell = row.insertCell();
        hashCell.textContent = hash;
        hashCell.title = hash;
        const details = document.createElement("details");
        const summary = document.createElement("summary");
        summary.textContent = String(associations.length);
        summary.setAttribute("aria-label", `${associations.length} associated indicator rows`);
        const indicators = document.createElement("ul");
        for (const report of associations) {
          const item = document.createElement("li");
          item.textContent = `${report.type} · ${report.value}`;
          indicators.append(item);
        }
        details.append(summary, indicators);
        row.insertCell().append(details);
        row.insertCell();
      }
      results.hidden = count.hidden = !files.size;
      renderJobs();
    } catch {
      if (!controller.signal.aborted && dialog.open) {
        status.textContent = "Could not load saved VirusTotal results. Check case access and try again.";
      }
    } finally {
      if (pendingRequest === controller) pendingRequest = undefined;
    }
  });
})();
