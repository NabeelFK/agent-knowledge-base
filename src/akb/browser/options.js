import { DEFAULT_FOLDER, akbCommand, checkFolder, parentFolder, savedFolder } from "./folder.js";

const find = (id) => document.getElementById(id);
const buttons = document.querySelectorAll("#form button");

function say(message, error = false) {
  find("status").textContent = message;
  find("status").classList.toggle("error", error);
}

function showPath(path) {
  const command = akbCommand(path);
  find("path").textContent = path;
  find("command").textContent = command ?? "";
  find("with-command").hidden = !command;
  find("without-command").hidden = Boolean(command);
  find("connect").hidden = false;
}

// Only the browser knows where its download folder is. A small file, removed at once, tells us.
// It also creates the folder, which AKB expects to exist.
async function locate(folder) {
  const id = await chrome.downloads.download({
    url: "data:text/plain,Send%20to%20AKB%20folder%20check",
    filename: `${folder}/akb-folder-check.txt`,
    saveAs: false,
  });
  for (;;) {
    const [item] = await chrome.downloads.search({ id });
    if (item?.state === "complete") {
      await chrome.downloads.removeFile(id).catch(() => {});
      await chrome.downloads.erase({ id });
      return parentFolder(item.filename);
    }
    if (item?.state !== "in_progress") {
      await chrome.downloads.erase({ id });
      throw new Error("interrupted");
    }
    await new Promise((resolve) => setTimeout(resolve, 200));
  }
}

async function save(value) {
  const { folder, error } = checkFolder(value);
  if (error) {
    say(error, true);
    find("folder").focus();
    return;
  }
  for (const button of buttons) button.disabled = true;
  find("connect").hidden = true;
  say("Checking the folder. If your browser asks where to save, choose Save.");
  try {
    const path = await locate(folder);
    await chrome.storage.local.set({ folder, path });
    find("folder").value = folder;
    showPath(path);
    say("Saved.");
  } catch {
    say("The browser could not write to that folder, so nothing was changed.", true);
  } finally {
    for (const button of buttons) button.disabled = false;
  }
}

find("form").addEventListener("submit", (event) => {
  event.preventDefault();
  save(find("folder").value);
});
find("reset").addEventListener("click", () => save(DEFAULT_FOLDER));
find("copy").addEventListener("click", async () => {
  try {
    await navigator.clipboard.writeText(find("command").textContent);
    say("Command copied.");
  } catch {
    say("The browser did not allow copying. Select the command and copy it.", true);
  }
});

find("folder").value = await savedFolder();
const { path } = await chrome.storage.local.get("path");
if (path) showPath(path);
else say("Choose Save to see the full path and connect AKB.");
