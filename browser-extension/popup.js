const captureButton = document.getElementById("capture");
const trackerUrlInput = document.getElementById("tracker-url");
const saveTrackerUrlButton = document.getElementById("save-tracker-url");
const statusMessage = document.getElementById("status");
const defaultTrackerUrl = "http://127.0.0.1:8000";

function normalizeTrackerUrl(value) {
  let url;
  try {
    url = new URL(value.trim());
  } catch {
    throw new Error("Enter the tracker website address.");
  }
  const isLocalHttp =
    url.protocol === "http:" &&
    ["localhost", "127.0.0.1"].includes(url.hostname);
  if (url.protocol !== "https:" && !isLocalHttp) {
    throw new Error("Use an HTTPS address for a deployed tracker.");
  }
  if (url.username || url.password || url.pathname !== "/" || url.search || url.hash) {
    throw new Error("Enter only the tracker website address, without a path or login details.");
  }
  return url.origin;
}

chrome.storage.local.get("trackerUrl").then(({trackerUrl}) => {
  trackerUrlInput.value = trackerUrl || defaultTrackerUrl;
}).catch(error => {
  statusMessage.textContent = error.message || "Could not load the saved tracker address.";
});

saveTrackerUrlButton.addEventListener("click", async () => {
  try {
    const trackerUrl = normalizeTrackerUrl(trackerUrlInput.value);
    await chrome.storage.local.set({trackerUrl});
    trackerUrlInput.value = trackerUrl;
    statusMessage.textContent = "Tracker address saved.";
  } catch (error) {
    statusMessage.textContent = error.message || "Could not save the tracker address.";
  }
});

captureButton.addEventListener("click", async () => {
  captureButton.disabled = true;
  statusMessage.textContent = "Reading visible product details…";
  try {
    const trackerUrl = normalizeTrackerUrl(trackerUrlInput.value);
    await chrome.storage.local.set({trackerUrl});
    const [tab] = await chrome.tabs.query({active: true, currentWindow: true});
    if (!tab?.id) throw new Error("Could not access the current browser tab.");
    const [result] = await chrome.scripting.executeScript({
      target: {tabId: tab.id},
      func: scrapeVisibleProduct,
    });
    const capture = result?.result;
    if (!capture || capture.error) throw new Error(capture?.error || "No product details were found.");
    const fragment = encodeURIComponent(JSON.stringify(capture));
    await chrome.tabs.create({url: `${trackerUrl}/#browser-capture=${fragment}`});
    statusMessage.textContent = "Captured. Sign in to the tracker and choose the product to compare.";
  } catch (error) {
    statusMessage.textContent = error.message || "Could not capture this product page.";
  } finally {
    captureButton.disabled = false;
  }
});
