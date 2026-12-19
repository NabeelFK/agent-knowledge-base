// The folder for capture files. Browsers let extensions save only inside the download folder.

export const DEFAULT_FOLDER = "AKB Capture";

const RESERVED = /^(con|prn|aux|nul|com\d|lpt\d)(\..*)?$/i;

// Returns { folder } with forward slashes, or { error } with a sentence for the user.
export function checkFolder(value) {
  const text = value.trim().replace(/\\/g, "/");
  if (/^([a-z]:|\/|~)/i.test(text)) {
    return {
      error:
        "Enter a folder name inside your browser's download folder, not a full path. " +
        "To save elsewhere, change the download folder in your browser's settings.",
    };
  }
  const parts = text.replace(/\/+$/, "").split("/").map((part) => part.trim());
  if (!parts[0]) return { error: "Enter a folder name." };
  const bad = (part) =>
    !part ||
    part.startsWith(".") ||
    part.endsWith(".") ||
    RESERVED.test(part) ||
    /[<>:"|?*%~\u0000-\u001f\u007f-\u009f\u200b-\u200f\u202a-\u202e\u2066-\u2069]/.test(part);
  if (parts.some(bad) || text.length > 120) {
    return { error: "Use up to 120 characters, without . at the start or end of a name or any of < > : \" | ? * % ~" };
  }
  return { folder: parts.join("/") };
}

export async function savedFolder() {
  const { folder } = await chrome.storage.local.get("folder");
  const checked = checkFolder(folder ?? DEFAULT_FOLDER);
  return checked.folder ?? DEFAULT_FOLDER;
}

// The command for AKB, or null if a shell could change a character of the path.
export function akbCommand(path) {
  return /["$`%!\r\n]/.test(path) ? null : `akb config set capture.directory "${path}"`;
}

export function parentFolder(file) {
  return file.replace(/[\\/][^\\/]*$/, "");
}
