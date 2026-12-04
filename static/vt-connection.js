(() => {
  const form = document.getElementById("vt-connection-test");
  if (!form) return;
  const button = form.querySelector("button");
  const label = button.textContent;
  let testing = false;

  form.addEventListener("submit", event => {
    if (event.defaultPrevented) return;
    if (testing) {
      event.preventDefault();
      return;
    }
    testing = true;
    button.disabled = true;
    button.textContent = "Testing connection…";
    form.setAttribute("aria-busy", "true");
  });
  window.addEventListener("pageshow", () => {
    if (!testing) return;
    testing = false;
    button.disabled = false;
    button.textContent = label;
    form.removeAttribute("aria-busy");
  });
})();

(() => {
  const form = document.getElementById("dz-settings");
  if (!form) return;
  const button = document.getElementById("dz-test");
  const status = document.getElementById("dz-test-status");
  const verified = document.getElementById("dz-verified");
  const label = button.textContent;

  button.addEventListener("click", async () => {
    if (button.disabled) return;
    button.disabled = true;
    button.textContent = "Testing connection…";
    status.hidden = false;
    status.textContent = "Testing connection…";
    status.setAttribute("aria-busy", "true");
    try {
      const response = await fetch(form.dataset.test, {
        method: "POST",
        body: new FormData(form),
        cache: "no-store",
        headers: { Accept: "application/json" },
      });
      if (response.redirected || response.status === 403) {
        status.textContent = "Refresh the Features page and sign in again if prompted.";
      } else if (response.headers.get("Content-Type")?.includes("application/json")) {
        const result = await response.json();
        status.textContent = result.message || `MWS returned an unexpected response (HTTP ${response.status}).`;
        if (response.ok && result.verified) verified.textContent = result.verified;
      } else {
        status.textContent = `MWS returned an unexpected response (HTTP ${response.status}).`;
      }
    } catch {
      status.textContent = "MWS could not complete the connection test. Try again.";
    } finally {
      status.removeAttribute("aria-busy");
      button.textContent = label;
      button.disabled = false;
    }
  });

  const origin = form.elements?.namedItem("origin");
  const warning = document.getElementById("dz-http-warning");
  if (origin && warning) {
    const updateWarning = () => { warning.hidden = !/^http:\/\//i.test(origin.value.trim()); };
    origin.addEventListener("input", updateWarning);
    updateWarning();
  }

  status.hidden = true;
  button.disabled = false;
})();
