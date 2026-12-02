(() => {
  const root = document.getElementById("indicator-workspace");
  const dialog = document.getElementById("vt-assessment-dialog");
  if (!root) return;

  const dropzoneTrigger = document.getElementById("dropzone-submit-trigger");

  const trigger = document.getElementById("vt-assessment-trigger");
  const open = document.getElementById("vt-assessment-open");
  const reason = document.getElementById("vt-assessment-reason");
  const start = document.getElementById("vt-assessment-start");
  const progress = document.getElementById("vt-assessment-progress");
  const results = document.getElementById("vt-assessment-results");
  const body = results?.querySelector("tbody");
  const copyStatus = document.getElementById("vt-assessment-copy-status");
  let sortField = "filename";
  let sortDirection = 1;
  let rendered;
  let integrations = {};
  let timer;
  let generation = 0;
  let pendingStart = false;
  let current;

  const tooltip = {
    found: "Found in VirusTotal. Click to open file report.",
    not_found: "File hash was not found in VirusTotal.",
    not_assessed: "This file hash has not been assessed.",
    pending: "VirusTotal assessment in progress.",
    failed: "VirusTotal assessment failed. Retry the assessment.",
    invalid: "Invalid file hash. Check its length and hexadecimal characters. For a composite, use filename|hash.",
  };

  function badge(report) {
    const url = report.status === "found" &&
      /^https:\/\/www\.virustotal\.com\/gui\/file\/[a-f0-9]{64}$/.test(report.url) ? report.url : undefined;
    const description = [tooltip[report.status], report.message].filter(Boolean).join(" ");
    return window.MareIntegrationIcon({ integration: "vt", label: "VT", status: report.status,
      tooltip: description, url });
  }

  function renderLinks() {
    for (const cell of root.querySelectorAll(".indicator-integrations")) {
      const report = integrations[cell.dataset.indicatorId];
      if (report?.type === cell.dataset.type && report.value === cell.dataset.value && tooltip[report.status]) {
        const icons = [badge(report)];
        const outcome = window.MareDropzoneOutcome?.(report.sha256, cell.dataset.indicatorId);
        if (outcome || (dropzoneTrigger && window.MareDropzoneCandidate?.(report))) {
          const state = outcome?.state;
          const style = {
            Queued: "pending", Validating: "pending", Processing: "pending", Completed: "found",
            Failed: "failed", Interrupted: "failed", Cancelled: "not_assessed",
          }[state] || "not_assessed";
          const tooltip = state === "Completed" ? "Submitted to DropZone. A browser report link is unavailable." :
            outcome ? [outcome.state, outcome.error].filter(Boolean).join(". ") :
            "Found in VirusTotal. Not submitted to DropZone.";
          icons.push(window.MareIntegrationIcon({ integration: "dz", label: "DZ", status: style, tooltip }));
        }
        const currentIcons = [...cell.children];
        if (currentIcons.length !== icons.length || icons.some((icon, index) => !icon.isEqualNode(currentIcons[index]))) {
          cell.replaceChildren(...icons);
        }
      } else {
        cell.replaceChildren();
      }
    }

  }

  async function refreshLinks() {
    const requestId = ++generation;
    try {
      const response = await fetch(root.dataset.vtReports, { cache: "no-store" });
      if (!response.ok) return;
      const data = await response.json();
      if (requestId !== generation) return;
      integrations = data.integrations;
      renderLinks();
    } catch {
      // Report badges are supplemental to the Indicators editor.
    }
  }

  root.addEventListener("indicator-rows-rendered", renderLinks);
  root.addEventListener("dropzone-status-updated", renderLinks);
  root.addEventListener("indicators-saved", dialog ? refresh : refreshLinks);
  if (!dialog) {
    refreshLinks();
    return;
  }

  function render(data) {
    integrations = data.integrations;
    renderLinks();
    const job = data.assessment;
    const running = ["queued", "running"].includes(job?.status);
    open.disabled = Boolean(data.disabled_reason);
    trigger.tabIndex = open.disabled ? 0 : -1;
    const explanation = data.disabled_reason || "";
    trigger.title = explanation;
    reason.textContent = explanation;
    clearTimeout(timer);
    if (running) timer = setTimeout(refresh, 2500);
    if (!dialog.open) return;
    start.disabled = Boolean(explanation || running || pendingStart);
    start.title = explanation;
    const scope = `${data.eligible} eligible file hash rows across all saved indicator sections.`;
    const detail = job ? [
      `Assessment ${job.status} · ${new Date(job.started).toLocaleString()}`,
      `${job.processed}/${job.total} indicator rows processed · ${job.eligible} eligible rows`,
      `${job.unique_assessed} unique hashes assessed · ${job.unique_found} found · ${job.unique_not_found} not found · ${job.unique_failed} failed`,
      `Indicator rows: ${job.invalid} invalid hashes · ${job.unsupported} unsupported skipped`,
      ...(job.error_details || []).map(({ message, count }) => `${count} × ${message}`),
      job.message,
    ].filter(Boolean).join("\n") : "No previous assessment.";
    const summary = [scope, detail, explanation].filter(Boolean).join("\n");
    if (progress.innerText !== summary) progress.innerText = summary;
    const resultsVersion = [job?.id, job?.processed, sortField, sortDirection].join("/");
    if (rendered !== resultsVersion) {
      renderSamples(job?.samples || []);
      rendered = resultsVersion;
    }
  }

  function renderSamples(samples) {
    results.hidden = samples.length === 0;
    const sorted = [...samples].sort(({ file: left }, { file: right }) => {
      if (sortField === "size") {
        if (left.size === null) return right.size === null ? 0 : 1;
        if (right.size === null) return -1;
        return sortDirection * (left.size - right.size);
      }
      return sortDirection * left.filename.localeCompare(right.filename);
    });
    for (const button of results.querySelectorAll("[data-sort]")) {
      const header = button.closest("th");
      if (button.dataset.sort === sortField) {
        header.setAttribute("aria-sort", sortDirection === 1 ? "ascending" : "descending");
      } else {
        header.removeAttribute("aria-sort");
      }
    }
    body.replaceChildren();
    for (const { file, indicators } of sorted) {
      const row = body.insertRow();
      const values = [
        [...new Set(indicators.map(item => item.type))].join(", "),
        [...new Set(indicators.map(item => item.value))].join(", "),
        file.filename, [...new Set(indicators.map(item => item.section))].join(", "),
        file.engines ? `${file.detected}/${file.engines}` : "—",
        file.file_type, file.size === null ? "—" : file.size.toLocaleString() + " B",
        file.availability,
      ];
      for (const value of values) {
        const cell = row.insertCell();
        cell.textContent = value;
        cell.title = value;
      }
      row.insertCell().append(badge({ status: "found", url: file.report }));
      const hash = row.cells[1];
      const copy = document.createElement("button");
      copy.type = "button";
      copy.textContent = "Copy";
      copy.setAttribute("aria-label", `Copy indicators for ${file.sha256}`);
      copy.addEventListener("click", async () => {
        try {
          await navigator.clipboard.writeText(values[1]);
          copyStatus.textContent = "Indicators copied.";
        } catch {
          copyStatus.textContent = "Clipboard unavailable.";
        }
      });
      hash.prepend(copy);
    }
  }

  async function refresh() {
    clearTimeout(timer);
    const requestId = ++generation;
    try {
      const response = await fetch(dialog.dataset.endpoint, { cache: "no-store" });
      if (response.status === 403) {
        const body = response.headers.get("Content-Type")?.includes("application/json") ? await response.json() : {};
        throw new Error(body.error || "You do not have permission to view VT assessments.");
      }
      if (!response.ok) throw new Error("Assessment availability could not be loaded.");
      const data = await response.json();
      if (requestId !== generation) return;
      current = data;
      render(data);
    } catch (error) {
      if (requestId !== generation) return;
      open.disabled = true;
      trigger.tabIndex = 0;
      trigger.title = reason.textContent = error.message;
      if (dialog.open) {
        progress.textContent = error.message;
        timer = setTimeout(refresh, 5000);
      }
    }
  }

  open.addEventListener("click", () => {
    dialog.showModal();
    if (current) render(current);
    refresh();
  });

  for (const button of results.querySelectorAll("[data-sort]")) {
    button.addEventListener("click", () => {
      sortDirection = button.dataset.sort === sortField ? -sortDirection : 1;
      sortField = button.dataset.sort;
      if (current) render(current);
    });
  }
  start.addEventListener("click", async () => {
    pendingStart = start.disabled = true;
    const form = new FormData();
    form.set("csrf", root.dataset.csrf);
    try {
      const response = await fetch(dialog.dataset.endpoint, { method: "POST", body: form });
      const data = response.headers.get("Content-Type")?.includes("application/json") ? await response.json() : {};
      if (!response.ok) throw new Error(data.error || "Could not start the assessment.");
      pendingStart = false;
      await refresh();
    } catch (error) {
      progress.textContent = error.message;
      start.disabled = false;
    } finally {
      pendingStart = false;
    }
  });
  refresh();
})();
