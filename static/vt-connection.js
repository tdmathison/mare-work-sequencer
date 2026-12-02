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
