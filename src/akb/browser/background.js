import { buildCapture } from "./capture.js";
import { parentFolder, savedFolder } from "./folder.js";

const MENUS = {
  page: "Send this page to AKB",
  link: "Send this link to AKB",
  selection: "Send the selected text to AKB",
};

let reset;

function show(ok, message) {
  // An earlier message must not clear this one.
  clearTimeout(reset);
  chrome.action.setBadgeBackgroundColor({ color: ok ? "#1a7f37" : "#b42318" });
  chrome.action.setBadgeText({ text: ok ? "OK" : "!" });
  chrome.action.setTitle({ title: message });
  reset = setTimeout(() => {
    chrome.action.setBadgeText({ text: "" });
    chrome.action.setTitle({ title: chrome.runtime.getManifest().action.default_title });
  }, 5000);
}

async function save(content) {
  const id = crypto.randomUUID();
  const capture = buildCapture(content, id, new Date().toISOString());
  if (!capture) {
    show(false, "Not saved. AKB accepts public web pages, links and text.");
    return;
  }
  try {
    await chrome.downloads.download({
      url: `data:application/json;charset=utf-8,${encodeURIComponent(JSON.stringify(capture))}`,
      filename: `${await savedFolder()}/${id}.akb.json`,
      saveAs: false,
    });
  } catch {
    show(false, "Not saved. The browser could not write the file.");
  }
}

// The file exists only when the download is complete, so success is reported here.
chrome.downloads.onChanged.addListener(async ({ id, state }) => {
  if (!state || state.current === "in_progress") return;
  const [item] = await chrome.downloads.search({ id });
  // The settings page handles its own check file.
  if (item?.byExtensionId !== chrome.runtime.id || item.mime === "text/plain") return;
  if (state.current === "complete") {
    show(true, "Saved for AKB. AKB collects it when it runs.");
    await chrome.storage.local.set({ path: parentFolder(item.filename) });
    // Removes the entry from the download list. The file stays.
    await chrome.downloads.erase({ id });
  } else {
    show(false, "Not saved. The browser could not write the file.");
  }
});

chrome.action.onClicked.addListener((tab) => save({ url: tab.url, title: tab.title }));

chrome.runtime.onInstalled.addListener(() => {
  chrome.contextMenus.removeAll(() => {
    for (const [id, title] of Object.entries(MENUS)) {
      chrome.contextMenus.create({ id, title, contexts: [id] });
    }
  });
});

chrome.contextMenus.onClicked.addListener((info, tab) => {
  if (info.menuItemId === "link") save({ url: info.linkUrl });
  else if (info.menuItemId === "selection")
    save({ url: info.pageUrl, text: info.selectionText, title: tab?.title });
  else save({ url: info.pageUrl, title: tab?.title });
});
