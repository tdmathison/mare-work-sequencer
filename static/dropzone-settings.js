(() => {
  const input = document.getElementById("dropzone-archive-password");
  const button = document.getElementById("dropzone-show-password");
  if (!input || !button) return;
  button.addEventListener("click", () => {
    const reveal = input.type === "password";
    input.type = reveal ? "text" : "password";
    button.textContent = reveal ? "Hide password" : "Show password";
    button.setAttribute("aria-pressed", String(reveal));
  });
})();

(() => {
  const form = document.getElementById("dropzone-connection-test");
  const result = document.getElementById("dropzone-connection-result");
  if (!form || !result) return;
  const button = form.querySelector("button");
  let testing = false;

  form.addEventListener("submit", async event => {
    if (event.defaultPrevented) return;
    event.preventDefault();
    if (testing || button.disabled) return;

    testing = true;
    button.disabled = true;
    button.textContent = "Testing connection…";
    result.textContent = "Testing DropZone connection…";
    form.setAttribute("aria-busy", "true");
    try {
      const response = await fetch(form.action, {
        method: "POST",
        body: new FormData(form),
        headers: { Accept: "application/json" },
        redirect: "error",
      });
      if (!response.headers.get("content-type")?.includes("application/json")) {
        result.textContent = response.status === 403
          ? "Connection test rejected. Refresh the page and sign in if needed."
          : "DropZone connection test returned an unexpected application response.";
        return;
      }
      const data = await response.json();
      result.textContent = typeof data.message === "string"
        ? data.message : "DropZone connection test returned an unexpected application response.";
    } catch {
      result.textContent = "Could not reach MWS to test the DropZone connection. Refresh the page and retry.";
    } finally {
      testing = false;
      button.disabled = false;
      button.textContent = "Test Connection";
      form.removeAttribute("aria-busy");
    }
  });
})();
