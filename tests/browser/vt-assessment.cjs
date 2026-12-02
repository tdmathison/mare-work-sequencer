const assert = require("node:assert/strict");
const fs = require("node:fs");
const os = require("node:os");
const path = require("node:path");
const crypto = require("node:crypto");
const { spawn, execFileSync } = require("node:child_process");
const { chromium } = require("playwright");

const directory = fs.mkdtempSync(path.join(os.tmpdir(), "mws-vt-browser-"));
const real = fs.realpathSync(directory);
const token = crypto.createHash("sha256").update(real).digest("hex").slice(0, 16);
const workspace = path.join(path.dirname(real), ".mare-backup-work-" + token);
const base = "http://127.0.0.1:8841" + (process.env.MWS_BASE_PATH || "");
const dropzoneAddress = "https://dropzone.example.test/dz";
const server = spawn(".venv/bin/python", ["tests/browser/server.py"], {
  env: { ...process.env, MWS_DROPZONE_APPROVED_URLS: dropzoneAddress, MARE_DATA_DIR: directory, MARE_EDITOR_BROWSER_TEST: "1",
    MARE_EDITOR_TEST_PORT: "8841", MWS_CREDENTIAL_ENCRYPTION_KEY: crypto.randomBytes(32).toString("base64url") + "=", MARE_EDITOR_TEST_SCRIPT_PREFIX: process.env.MWS_BASE_PATH || "" },
  stdio: ["ignore", "ignore", "pipe"],
});
let log = "";
let browser;
server.stderr.on("data", data => { log += data; });

async function main() {
  for (let attempt = 0; ; attempt++) {
    try {
      if ((await fetch(base + "/login")).ok) break;
    } catch {
      if (server.exitCode !== null) throw new Error(log);
    }
    assert.ok(attempt < 100, log.slice(-1500));
    await new Promise(resolve => setTimeout(resolve, 100));
  }
  browser = await chromium.launch({
    headless: true,
    executablePath: process.env.MARE_BROWSER_EXECUTABLE ||
      "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
  });
  const context = await browser.newContext({ viewport: { width: 1370, height: 900 } });
  const page = await context.newPage();
  const errors = [];
  page.on("pageerror", error => errors.push(error.message));
  await page.goto(base + "/login");
  await page.getByLabel("Username").fill("editor-test");
  await page.getByLabel("Password", { exact: true }).fill("temporary-editor-test-123");
  await Promise.all([page.waitForURL(base + "/"), page.getByRole("button", { name: "Sign in" }).click()]);
  await page.goto(base + "/cases/1?tab=indicators");
  assert.equal(await page.locator("#vt-assessment-open").count(), 0);
  await page.goto(base + "/settings/general");
  assert.equal(await page.locator("#user-features").count(), 0);
  assert.deepEqual(await page.locator(".settings-categories a").allTextContents(),
    ["General", "Features", "Users", "Audit", "Import & Export"]);
  await page.locator(".settings-categories").getByRole("link", { name: "Features", exact: true }).click();
  await page.waitForURL(base + "/settings/features");
  const dropzone = page.locator("#dropzone-feature");
  const dropzoneSwitch = dropzone.getByRole("switch", { name: "Enable DropZone" });
  const archivePassword = dropzone.getByLabel("Archive Password", { exact: true });
  assert.equal(await dropzoneSwitch.isChecked(), false);
  assert.equal(await archivePassword.isDisabled(), true);
  await dropzoneSwitch.press("Space");
  await dropzone.getByRole("button", { name: "Save feature setting" }).click();
  await page.waitForLoadState("load");
  assert.equal(await archivePassword.isEnabled(), true);
  const connectionButton = dropzone.getByRole("button", { name: "Test Connection", exact: true });
  const connectionResult = page.locator("#dropzone-connection-result");
  await connectionButton.click();
  await connectionResult.getByText("Save an approved DropZone server address", { exact: false }).waitFor();

  await archivePassword.fill("temporary-browser-fixture");
  await dropzone.getByRole("button", { name: "Show password" }).click();
  assert.equal(await archivePassword.getAttribute("type"), "text");
  await dropzone.getByRole("button", { name: "Hide password" }).click();
  assert.equal(await archivePassword.getAttribute("type"), "password");
  await dropzone.getByLabel("DropZone Server Address").fill(dropzoneAddress);
  await dropzone.getByLabel("DropZone API Token").fill("dropzone-browser-token-fixture");
  await dropzone.getByRole("button", { name: "Save DropZone settings" }).click();
  await dropzone.locator("#dropzone-password-status").getByText("Configured", { exact: true }).waitFor();
  assert.equal(await archivePassword.inputValue(), "");
  assert.equal(await archivePassword.getAttribute("placeholder"), "••••••••");
  assert.equal(await dropzone.getByLabel("DropZone Server Address").inputValue(), dropzoneAddress);
  await dropzone.getByRole("button", { name: "Save DropZone settings" }).click();
  await page.waitForLoadState("load");
  assert.equal(await dropzone.locator("#dropzone-token-status").textContent(), "Configured");
  const connectionUrl = base + "/account/features/dropzone/test";
  let connectionRequests = 0;
  let completeConnection;
  const waitForConnection = new Promise(resolve => { completeConnection = resolve; });
  await page.route(connectionUrl, async route => {
    connectionRequests++;
    assert.equal(route.request().method(), "POST");
    assert.equal(route.request().headers().accept, "application/json");
    assert.match(route.request().postData(), /name="csrf"/);
    if (connectionRequests === 1) {
      await waitForConnection;
      await route.fulfill({ json: { ok: true, message: "DropZone connection verified." } });
    } else {
      await route.fulfill({ status: 403, json: { ok: false, message: "The DropZone token requires files:read access." } });
    }
  });
  await connectionButton.click();
  await connectionResult.getByText("Testing DropZone connection…").waitFor();
  assert.equal(await dropzone.getByRole("button", { name: "Testing connection…" }).isDisabled(), true);
  await dropzone.locator("#dropzone-connection-test").evaluate(form => form.requestSubmit());
  completeConnection();
  await connectionResult.getByText("DropZone connection verified.").waitFor();
  assert.equal(connectionRequests, 1);
  await connectionButton.click();
  await connectionResult.getByText("The DropZone token requires files:read access.").waitFor();
  await page.unroute(connectionUrl);

  const features = page.locator("#user-features");
  const key = features.getByLabel("VirusTotal API Key");
  assert.equal(await key.isDisabled(), true);
  const toggle = features.getByRole("switch", { name: "Enable VirusTotal Assessment" });
  assert.equal(await toggle.isChecked(), false);
  const track = features.locator(".mws-switch-track");
  const appearance = () => track.evaluate(element => ({
    color: getComputedStyle(element).backgroundColor,
    thumb: getComputedStyle(element, "::after").transform,
    width: element.getBoundingClientRect().width,
    height: element.getBoundingClientRect().height,
  }));
  await page.emulateMedia({ reducedMotion: "reduce" });
  assert.deepEqual(await appearance(), { color: "rgb(89, 99, 111)", thumb: "none", width: 46, height: 26 });
  const screenshots = process.env.MWS_FEATURE_SCREENSHOTS;
  await toggle.focus();
  await toggle.press("Space");
  assert.equal(await toggle.isChecked(), true);
  assert.match((await appearance()).thumb, /20/);
  assert.notEqual((await appearance()).color, "rgb(89, 99, 111)");
  assert.equal(await track.evaluate(element => getComputedStyle(element).outlineStyle), "solid");
  await features.getByRole("button", { name: "Save feature setting" }).click();
  await features.getByRole("button", { name: "Save API Key", exact: true }).waitFor();
  assert.equal(await key.getAttribute("type"), "password");
  const fixtureKey = "browser-fixture-only";
  await key.fill(fixtureKey);
  await features.getByRole("button", { name: "Save API Key", exact: true }).click();
  await features.getByText("Configured", { exact: true }).waitFor();
  assert.equal(await key.inputValue(), "");
  assert.equal(await key.getAttribute("placeholder"), "••••••••");
  assert.equal((await page.content()).includes(fixtureKey), false);
  if (screenshots) {
    await page.reload();
    await page.locator("main").screenshot({ path: path.join(screenshots, "features-enabled.png") });
  }
  await page.waitForLoadState("load");
  const pendingState = await page.locator("#vt-connection-test").evaluate(form => {
    const button = form.querySelector("button");
    form.dispatchEvent(new SubmitEvent("submit", { cancelable: true, bubbles: true }));
    const duplicatePrevented = !form.dispatchEvent(new SubmitEvent("submit", { cancelable: true, bubbles: true }));
    return { disabled: button.disabled, label: button.textContent,
      busy: form.getAttribute("aria-busy"), duplicatePrevented };
  });
  assert.deepEqual(pendingState, {
    disabled: true, label: "Testing connection…", busy: "true", duplicatePrevented: true,
  });
  await page.reload();
  assert.equal(await features.getByRole("button", { name: "Test Connection" }).isEnabled(), true);
  const lightPalette = await page.addStyleTag({ content: ":root { --panel: #fff; --text: #111; --muted: #444; --ok: #27824b; }" });
  assert.equal((await appearance()).color, "rgb(39, 130, 75)");
  await lightPalette.evaluate(element => element.remove());
  await track.click();
  assert.equal(await toggle.isChecked(), false);
  await features.getByRole("button", { name: "Save feature setting" }).click();
  await page.reload();
  assert.equal(await toggle.isChecked(), false);
  assert.equal(await key.isDisabled(), true);
  assert.equal(await features.getByRole("button", { name: "Test Connection" }).isDisabled(), true);
  assert.equal(await features.getByRole("button", { name: "Remove API Key" }).isDisabled(), true);
  assert.equal(await key.getAttribute("placeholder"), "••••••••");
  if (screenshots) await page.locator("main").screenshot({ path: path.join(screenshots, "features-disabled.png") });
  await track.click();
  await page.locator(".settings-categories").getByRole("link", { name: "General", exact: true }).click();
  await page.getByRole("button", { name: "Save and continue" }).click();
  await page.waitForURL(base + "/settings/general");
  await page.locator(".settings-categories").getByRole("link", { name: "Features", exact: true }).click();
  assert.equal(await toggle.isChecked(), true);
  assert.equal(await key.isDisabled(), false);
  await page.goto(base + "/cases/1?tab=indicators");
  const open = page.getByRole("button", { name: "VT Assessment", exact: true });
  await page.locator("#vt-assessment-reason").filter({hasText: "No supported file hashes were found"}).waitFor();
  assert.equal(await open.isDisabled(), true);
  const csrf = await page.locator("#indicator-workspace").getAttribute("data-csrf");
  const hash = "a".repeat(64);
  const endpoint = base + "/cases/1/indicators";
  const saved = await page.request.post(endpoint, {
    form: { csrf, revision: "0", rows: JSON.stringify([["filename|sha256", "with space|fixture.exe| " + hash.toUpperCase() + " ", "Fixture"], ["filename|md5", "missing.exe|" + "b".repeat(32), ""],
      ["sha1", "c".repeat(40), ""], ["sha256", "invalid", ""], ["domain", "example.com", ""]]) },
  });
  assert.equal(saved.status(), 200);
  const classifications = JSON.parse(execFileSync(".venv/bin/python", ["-c",
    "import json; from case_tlp import METADATA; print(json.dumps(list(METADATA)))"], { encoding: "utf8" }));
  for (const tlp of classifications) {
    execFileSync(".venv/bin/python", ["-c",
      "import sqlite3,sys; c=sqlite3.connect(sys.argv[1]); c.execute('UPDATE cases SET tlp=? WHERE id=1', (sys.argv[2],)); c.commit()",
      path.join(directory, "workflow.sqlite3"), tlp]);
    await page.reload();
    await page.locator("#vt-assessment-open:enabled").waitFor();
    assert.equal(await page.locator("#vt-assessment-reason").innerText(), "");
  }
  const { sections } = await saved.json();
  const section = sections[0];
  const indicator = {
    indicator_id: section.row_meta[0].id, type: section.rows[0][0], value: section.rows[0][1], description: "Fixture",
    section_id: section.id, section: section.title,
  };
  const report = `https://www.virustotal.com/gui/file/${hash}`;
  let started = false;
  let posts = 0;
  let pendingShown = false;
  const statusFor = (index, status, fields = {}) => ({
    [section.row_meta[index].id]: { type: section.rows[index][0], value: section.rows[index][1], status, ...fields },
  });
  await page.route(endpoint + "/vt-assessment", async route => {
    if (route.request().method() === "POST") {
      posts++;
      started = true;
      await route.fulfill({ status: 202, json: { id: "job", status: "queued" } });
      return;
    }
    const pending = started && !pendingShown;
    if (pending) pendingShown = true;
    const payload = {
      eligible: 3,
      disabled_reason: null,
      assessment: started ? {
        id: "job", status: pending ? "running" : "completed", started: "2026-01-01T00:00:00Z",
        total: 5, processed: pending ? 2 : 5, assessed: 3, eligible: 3, unique_assessed: 3,
        unique_found: 1, unique_not_found: 1, unique_failed: 1, invalid: 1, matches: 1, downloadable: 0, unverified: 1,
        not_found: 1, unsupported: 1, errors: 1, message: null,
        samples: pending ? [] : [{
          file: { ...indicator, sha256: hash, report, filename: "<img src=x onerror=alert(1)>",
            file_type: "Fixture", size: 16, detected: 1, engines: 2, availability: "Unverified" },
          indicators: [indicator],
        }],
      } : null,
      integrations: {
        ...statusFor(0, pending ? "pending" : started ? "found" : "not_assessed", { url: report, sha256: hash }),
        ...statusFor(1, started ? "not_found" : "not_assessed"),
        ...statusFor(2, started ? "failed" : "not_assessed", { message: started ? "Fixture service error." : null }),
        ...statusFor(3, "invalid"),
      },
    };
    await route.fulfill({ json: payload });
  });
  await page.reload();
  const tableRow = page.locator("#indicator-sections tbody tr").first();
  await tableRow.waitFor();
  await tableRow.locator('[data-status="not_assessed"]').waitFor();
  const beforeHeight = (await tableRow.boundingBox()).height;
  await open.click();
  const modal = page.getByRole("dialog", { name: "VT Assessment" });
  await modal.getByRole("button", { name: "Start new assessment" }).click();
  await tableRow.locator('[data-status="pending"]').waitFor({ state: "attached" });
  await modal.getByRole("cell", { name: "Unverified", exact: true }).waitFor();
  assert.equal(posts, 1);
  assert.equal(await modal.locator("img").count(), 0);
  assert.equal(await modal.getByText("<img src=x onerror=alert(1)>", { exact: true }).count(), 1);
  await modal.getByRole("button", { name: "Size", exact: true }).click();
  assert.equal(await modal.getByRole("columnheader", { name: "Size" }).getAttribute("aria-sort"), "ascending");
  const dialogWidth = await modal.evaluate(element => element.getBoundingClientRect().width);
  await modal.getByRole("button", { name: "Close", exact: true }).click();
  const badge = tableRow.getByRole("link", { name: "VT: Found in VirusTotal. Click to open file report." });
  await badge.waitFor();
  assert.equal(await badge.getAttribute("href"), report);
  assert.equal(await badge.getAttribute("target"), "_blank");
  const dz = tableRow.getByRole("img", { name: "DZ: Found in VirusTotal. Not submitted to DropZone." });
  await dz.waitFor();
  assert.equal(await dz.evaluate(icon => icon.previousElementSibling.dataset.integration), "vt");
  const dropzoneSubmit = page.getByRole("button", { name: "Submit to DropZone", exact: true });
  const dropzoneDialog = page.getByRole("dialog", { name: "Review DropZone files" });
  const reportsUrl = endpoint + "/vt-reports";
  assert.equal(await dropzoneSubmit.isEnabled(), true);
  await page.evaluate(url => {
    const fetch = window.fetch;
    window.fetch = (input, options) => {
      if (input !== url) return fetch(input, options);
      window.fetch = fetch;
      return new Promise((resolve, reject) => {
        options.signal.addEventListener("abort", () => {
          document.getElementById("dropzone-selection").dataset.reviewAborted = "true";
          reject(new DOMException("Review canceled", "AbortError"));
        }, { once: true });
      });
    };
  }, await page.locator("#indicator-workspace").getAttribute("data-vt-reports"));
  await dropzoneSubmit.click();
  await dropzoneDialog.getByText("Loading saved VirusTotal results…").waitFor();
  await dropzoneDialog.getByRole("button", { name: /^(Close|Cancel selection)$/ }).click();
  await page.locator('#dropzone-selection[data-review-aborted="true"]').waitFor({ state: "attached" });

  await dropzoneSubmit.click();
  await dropzoneDialog.getByText("No eligible saved VirusTotal file results.").waitFor();
  await dropzoneDialog.getByRole("button", { name: /^(Close|Cancel selection)$/ }).click();
  await page.route(reportsUrl, route => route.fulfill({ status: 503 }));
  await dropzoneSubmit.click();
  await dropzoneDialog.getByText("Could not load saved VirusTotal results.", { exact: false }).waitFor();
  await dropzoneDialog.getByRole("button", { name: /^(Close|Cancel selection)$/ }).click();
  await page.unroute(reportsUrl);
  execFileSync(".venv/bin/python", ["-c",
    "import json,sqlite3,sys; c=sqlite3.connect(sys.argv[1]); c.executemany('INSERT INTO vt_indicator_reports(case_id,indicator_id,observable,report,assessed,actor) VALUES(1,?,?,?,?,?)', [(row_id,json.dumps(['files', fingerprint]),sys.argv[3],'2026-01-01T00:00:00Z','fixture') for row_id,fingerprint in json.loads(sys.argv[2])]); c.commit()",
    path.join(directory, "workflow.sqlite3"),
    JSON.stringify([[section.row_meta[0].id, hash], [section.row_meta[1].id, "b".repeat(32)]]), report]);
  let reviewRequests = 0;
  const mutationsDuringReview = [];
  const trackReview = request => {
    if (request.url().startsWith(base) && !["GET", "HEAD"].includes(request.method())) {
      mutationsDuringReview.push(request.method());
    }
    if (request.url() === reportsUrl) {
      assert.equal(request.method(), "GET");
      reviewRequests++;
    }
  };
  page.on("request", trackReview);
  await dropzoneSubmit.click();
  await dropzoneDialog.getByRole("cell", { name: hash, exact: true }).waitFor();
  assert.equal(await dropzoneDialog.locator("tbody tr").count(), 1);
  assert.equal(await dropzoneDialog.evaluate(element => element.getBoundingClientRect().width), dialogWidth);
  const hashCell = dropzoneDialog.getByRole("cell", { name: hash, exact: true });
  assert.equal(await hashCell.getAttribute("title"), hash);
  assert.equal(await hashCell.evaluate(cell => getComputedStyle(cell).whiteSpace), "nowrap");
  const scrollRegion = dropzoneDialog.getByRole("region", { name: "DropZone file selection" });
  assert.equal(await scrollRegion.evaluate(element => element.scrollWidth <= element.clientWidth), true);
  await page.setViewportSize({ width: 460, height: 700 });
  assert.equal(await dropzoneDialog.evaluate(element => {
    const { left, right } = element.getBoundingClientRect();
    return left >= 0 && right <= innerWidth && Math.abs(left - (innerWidth - right)) <= 1;
  }), true);
  assert.equal(await scrollRegion.evaluate(element => {
    element.scrollLeft = 150;
    return element.scrollLeft > 0 && element.scrollWidth > element.clientWidth;
  }), true);
  await page.setViewportSize({ width: 1370, height: 900 });
  assert.equal(await dropzoneDialog.locator("summary").filter({ hasText: /^2$/ }).count(), 1);
  assert.equal(await dropzoneDialog.getByRole("cell", { name: "Not submitted", exact: true }).count(), 1);
  assert.equal(await dropzoneDialog.getByRole("checkbox", { name: /^Select / }).isChecked(), false);
  await dropzoneDialog.getByText("Sample transfers are unavailable.", { exact: false }).waitFor();
  assert.equal(await dropzoneDialog.getByRole("button", { name: /^Submit selected files/ }).isDisabled(), true);
  await dropzoneDialog.getByRole("checkbox", { name: /^Select / }).check();
  await dropzoneDialog.getByText("1 selected for review.").waitFor();
  assert.equal(reviewRequests, 1);
  assert.deepEqual(mutationsDuringReview, []);
  await dropzoneDialog.getByRole("button", { name: "Cancel selection", exact: true }).click();
  assert.equal(await dropzoneDialog.isVisible(), false);
  assert.deepEqual(mutationsDuringReview, []);
  page.off("request", trackReview);

  const jobsUrl = base + "/cases/1/dropzone/jobs";
  let mockJobReads = 0;
  let mockSubmissions = 0;
  let mockFailed = false;
  let finishRejectedRequest;
  const rejectedRequest = new Promise(resolve => { finishRejectedRequest = resolve; });
  await page.route(jobsUrl, async route => {
    if (route.request().method() === "POST") {
      mockSubmissions++;
      const payload = route.request().postData();
      assert.match(payload, /name="confirmed"\r\n\r\n1/);
      assert.match(payload, new RegExp(hash));
      assert.match(payload, /name="csrf"/);
      assert.ok(payload.includes(dropzoneAddress));
      if (mockSubmissions === 1) {
        await rejectedRequest;
        await route.fulfill({ status: 409, json: { error: "The saved file changed. Refresh and try again." } });
        return;
      }
      await route.fulfill({ status: 202, json: { id: "fixture", state: "Queued" } });
      return;
    }
    const state = mockFailed ? "Failed" : ++mockJobReads === 1 ? "Processing" : "Completed";
    await route.fulfill({ json: { reason: null, destination: dropzoneAddress, jobs: mockSubmissions > 1 ? [{
      id: "fixture", state, destination: dropzoneAddress,
      files: [{ state, sha256: hash, indicator_ids: [section.row_meta[0].id, section.row_meta[1].id] }],
    }] : [] } });
  });
  await dropzoneSubmit.click();
  await dropzoneDialog.getByRole("cell", { name: hash, exact: true }).waitFor();
  const send = dropzoneDialog.getByRole("button", { name: /^Submit selected files/ });
  assert.equal(await send.isDisabled(), true);
  await dropzoneDialog.getByRole("checkbox", { name: `Select ${hash} for review`, exact: true }).check();
  assert.equal(await send.isDisabled(), true);
  await dropzoneDialog.getByRole("checkbox", { name: "Confirm selected files and destination" }).check();
  assert.equal(await send.textContent(), "Submit selected files (1)");
  await send.dblclick();
  const busy = dropzoneDialog.getByRole("button", { name: "Submitting…" });
  assert.equal(await busy.isDisabled(), true);
  try {
    await busy.evaluate(button => button.click());
  } finally {
    finishRejectedRequest();
  }
  await dropzoneDialog.getByText("The saved file changed. Refresh and try again.", { exact: true }).waitFor();
  assert.equal(mockSubmissions, 1);
  assert.equal(await dropzoneDialog.getByRole("checkbox", { name: /^Select / }).isChecked(), true);
  await dropzoneDialog.getByText("1 selected for review.").waitFor();
  mockJobReads = 0;
  await send.click();
  await tableRow.locator('[data-integration="dz"][data-status="pending"]').waitFor({state: "attached"});
  await dropzoneDialog.getByText("Latest job Completed", {exact: false}).waitFor();
  await dropzoneDialog.getByRole("button", { name: /^(Close|Cancel selection)$/ }).click();
  assert.equal(await tableRow.locator('[data-integration="dz"][data-status="found"]').getAttribute("href"), null);
  assert.equal(mockSubmissions, 2);
  mockFailed = true;
  await dropzoneSubmit.click();
  await dropzoneDialog.getByText("Latest job Failed", {exact: false}).waitFor();
  await dropzoneDialog.getByRole("button", { name: /^(Close|Cancel selection)$/ }).click();
  await tableRow.locator('[data-integration="dz"][data-status="failed"]').waitFor();
  await page.unroute(jobsUrl);
  await tableRow.locator('td[data-column="2"]').press("Tab");
  assert.equal(await badge.evaluate(link => document.activeElement === link), true);
  assert.equal((await tableRow.boundingBox()).height, beforeHeight);
  const indicators = page.locator("#indicator-sections tbody tr");
  const crossed = indicators.nth(1).locator('[data-status="not_found"]');
  assert.equal(await crossed.evaluate(icon => icon.tagName), "SPAN");
  assert.notEqual(await crossed.evaluate(icon => getComputedStyle(icon, "::after").transform), "none");
  assert.match(await crossed.getAttribute("aria-label"), /not found/i);
  assert.equal(await badge.evaluate(icon => getComputedStyle(icon).backgroundColor), "rgb(23, 104, 61)");
  assert.match(await indicators.nth(2).locator('[data-status="failed"]').getAttribute("title"), /Fixture service error/);
  assert.equal(await indicators.nth(3).locator('[data-status="invalid"]').count(), 1);
  assert.equal(await indicators.nth(4).locator(".integration-icon").count(), 0);
  await page.reload();
  await crossed.waitFor();
  const signedOut = await page.request.post(base + "/logout", { form: { csrf }, maxRedirects: 0 });
  assert.equal(signedOut.status(), 302);
  await page.goto(base + "/login");
  await page.getByLabel("Username").fill("editor-test");
  await page.getByLabel("Password", { exact: true }).fill("temporary-editor-test-123");
  await Promise.all([page.waitForURL(base + "/"), page.getByRole("button", { name: "Sign in" }).click()]);
  await page.goto(base + "/settings/features");
  assert.equal(await toggle.isChecked(), true);
  await features.getByText("Configured", { exact: true }).waitFor();
  assert.equal(await dropzoneSwitch.isChecked(), true);
  assert.equal(await dropzone.getByLabel("DropZone Server Address").inputValue(), dropzoneAddress);
  assert.equal(await archivePassword.inputValue(), "");
  assert.equal(await archivePassword.getAttribute("placeholder"), "••••••••");
  assert.deepEqual(errors, []);
  console.log("PASS: VT assessment modal, gating, report rendering, sorting, and compact badge");
}

main().catch(error => { console.error(log.slice(-3500), error); process.exitCode = 1; })
  .finally(async () => {
    if (browser) await browser.close();
    server.kill();
    fs.rmSync(directory, { recursive: true, force: true });
    fs.rmSync(workspace, { recursive: true, force: true });
  });
