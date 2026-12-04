(() => {
  window.MareIntegrationIcon = function ({ integration, label, status, tooltip, url, allowHttp = false }) {
    let destination;
    if (url) {
      try {
        const candidate = new URL(url);
        const supported = candidate.protocol === "https:" ||
          (integration === "dz" && allowHttp && candidate.protocol === "http:");
        if (supported && !candidate.username && !candidate.password) {
          destination = candidate;
        }
      } catch {
        // The icon remains informational when its report URL is invalid.
      }
    }
    const icon = document.createElement(destination ? "a" : "span");
    icon.className = "integration-icon";
    icon.dataset.integration = integration;
    icon.dataset.status = status;
    icon.title = tooltip;
    icon.setAttribute("aria-label", `${label}: ${tooltip}`);
    icon.textContent = label;
    if (destination) {
      icon.href = destination.href;
      icon.target = "_blank";
      icon.rel = "noopener noreferrer";
      icon.classList.add("indicator-integration-link");
    } else {
      icon.tabIndex = 0;
      icon.setAttribute("role", "img");
    }
    return icon;
  };
})();
