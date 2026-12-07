(() => {
  const root = document.getElementById("indicator-workspace");
  if (!root?.dataset.dzStatus) return;
  const open = document.getElementById("dz-open");
  const dialog = document.getElementById("dz-dialog");
  const confirm = document.getElementById("dz-confirm");
  const cancel = document.getElementById("dz-cancel");
  const refresh = document.getElementById("dz-refresh");
  const feedback = document.getElementById("dz-feedback");
  const labels = {
    confirmed: "Confirmed DropZone file",
    pending: "DropZone file confirmation pending",
    failed: "DropZone request failed",
    rejected: "DropZone request rejected",
    uncertain: "DropZone outcome uncertain. Refresh DropZone requests when available or contact your administrator.",
    cancelled: "DropZone request cancelled",
  };
  function describe(row) {
    const action = row.recovery === "retry" ? "Eligible for user-initiated retry." :
      row.recovery === "blocked" ? "Retry unavailable. Resolve the reported issue and verify API access if applicable." : "";
    return [labels[row.state], row.error?.replaceAll("_", " "), action].filter(Boolean).join(" ");
  }

  let state;
  let generation = 0;
  let busy = false;

  function renderBadges() {
    const rows = new Map(state?.rows.map(row => [row.indicator_id, row]));
    for (const cell of root.querySelectorAll(".indicator-integrations")) {
      const row = rows.get(cell.dataset.indicatorId);
      const current = cell.querySelector('[data-integration="dz"]');
      if (!row?.state || row.type !== cell.dataset.type || row.value !== cell.dataset.value) {
        current?.remove();
        continue;
      }
      const icon = window.MareIntegrationIcon({
        integration: "dz", label: "DZ", url: row.url, allowHttp: true,
        status: { confirmed: "found", pending: "pending", uncertain: "uncertain" }[row.state] || "failed",
        tooltip: describe(row),
      });
      if (current && !current.isEqualNode(icon)) current.replaceWith(icon);
      if (!current) cell.append(icon);
    }
  }

  async function load() {
    const requestId = ++generation;
    const response = await fetch(root.dataset.dzStatus, { cache: "no-store" });
    if (!response.ok) throw new Error();
    const result = await response.json();
    if (requestId !== generation) return;
    state = result;
    renderBadges();
    refresh.hidden = !state.pending.length;
    const history = document.getElementById("dz-history");
    history.hidden = !state.history.length;
    history.querySelector("ul").replaceChildren(...state.history.map(row => {
      const item = document.createElement("li");
      item.textContent = [row.requested, row.digest, row.origin, labels[row.state],
        row.detached ? "Indicator changed or removed" : "", row.error?.replaceAll("_", " ")].filter(Boolean).join(" · ");
      return item;
    }));
    if (open) {
      const reason = state.reason || (!state.rows.some(row => row.vt === "found") ? "No VirusTotal matches are eligible for submission." : "");
      open.disabled = Boolean(reason);
      document.getElementById("dz-readiness").textContent = reason;
    }
    return true;
  }

  function reload() {
    return load().catch(() => {
      if (open) open.disabled = true;
      feedback.textContent = "DropZone status could not be loaded.";
    });
  }

  function eligible(row) {
    return row.vt === "found" && !row.blocked;
  }

  async function post(url, fields) {
    const response = await fetch(url, {
      method: "POST", cache: "no-store",
      body: new URLSearchParams({ csrf: root.dataset.csrf, ...fields }),
    });
    const result = await response.json();
    if (!response.ok) throw new Error(result.error || "DropZone operation could not be completed.");
    return result;
  }

  refresh.addEventListener("click", async () => {
    refresh.disabled = true;
    let failed = 0;
    for (const requestId of state.pending) {
      try {
        await post(root.dataset.dzPoll, { request_id: requestId });
      } catch {
        failed++;
      }
    }
    feedback.textContent = failed ? `Could not verify ${failed} DropZone request(s).` : "DropZone requests refreshed.";
    await reload();
    refresh.disabled = false;
  });

  root.addEventListener("indicator-rows-rendered", renderBadges);
  root.addEventListener("indicators-saved", reload);
  root.addEventListener("vt-integrations-updated", reload);
  reload();
  if (!dialog) return;

  const table = dialog.querySelector("tbody");
  const message = document.getElementById("dz-submit-status");
  function selection() {
    return Array.from(table.querySelectorAll("input:checked"));
  }
  function count() {
    const selected = selection().length;
    document.getElementById("dz-count").textContent = `${selected} selected`;
    confirm.disabled = busy || selected === 0;
  }

  function renderChoices() {
    document.getElementById("dz-destination").textContent = `${state.origin} · ${state.tlp}`;
    const choices = state.rows.filter(row => row.vt === "found");
    const rows = choices.map(row => {
      const tr = document.createElement("tr");
      const input = document.createElement("input");
      input.type = "checkbox";
      input.value = row.indicator_id;
      input.dataset.digest = row.digest;
      input.disabled = !eligible(row);
      input.setAttribute("aria-label", `Select ${row.value}`);
      tr.insertCell().append(input);
      for (const value of [row.type, row.value, row.digest, "Found", describe(row) || (row.blocked ? "A request already covers this hash." : "No request")]) {
        tr.insertCell().textContent = value;
      }
      return tr;
    });
    table.replaceChildren(...rows);
    dialog.dataset.origin = state.origin;
    dialog.dataset.tlp = state.tlp;
    count();
  }

  open.addEventListener("click", async () => {
    if (!await reload() || open.disabled || dialog.open) return;
    renderChoices();
    cancel.textContent = "Cancel";
    message.textContent = "";
    dialog.showModal();
  });
  table.addEventListener("change", event => {
    const input = event.target;
    if (input.checked) {
      for (const other of selection()) {
        if (other !== input && other.dataset.digest === input.dataset.digest) other.checked = false;
      }
    }
    count();
  });
  dialog.addEventListener("cancel", event => { if (busy) event.preventDefault(); });
  confirm.addEventListener("click", async () => {
    if (busy) return;
    const selected = selection();
    busy = true;
    count();
    cancel.disabled = true;
    table.querySelectorAll("input").forEach(input => { input.disabled = true; });
    const outcomes = [];
    for (const input of selected) {
      message.textContent = `Submitting ${outcomes.length + 1} of ${selected.length}…`;
      try {
        const result = await post(root.dataset.dzStatus, {
          confirmed: "1", origin: dialog.dataset.origin, tlp: dialog.dataset.tlp,
          indicator_id: input.value, digest: input.dataset.digest,
        });
        outcomes.push(`${input.dataset.digest} · ${describe(result) || result.state}`);
      } catch (error) {
        outcomes.push(error instanceof SyntaxError || error instanceof TypeError
          ? "MWS could not confirm the outcome. Refresh status before taking further action." : error.message);
      }
      input.checked = false;
    }
    message.textContent = outcomes.join(" ");
    busy = false;
    cancel.disabled = false;
    cancel.textContent = "Close";
    count();
    if (await reload() && !state.reason) renderChoices();
  });
})();
