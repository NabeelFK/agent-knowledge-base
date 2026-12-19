// Builds capture files in the format that docs/capture.md describes. No browser API is used here.

function plain(text, limit) {
  const clean = text.toWellFormed().replace(/[\u0000-\u001f\u007f-\u009f]+/g, " ").trim();
  return [...clean].slice(0, limit).join("").trim();
}

function isWebAddress(url) {
  return /^https?:\/\//i.test(url ?? "") && [...url].length <= 2048;
}

// Returns the capture, or null if there is nothing that AKB could accept.
export function buildCapture({ url, text, title }, id, createdAt) {
  const capture = { akb_capture: 1, id, created_at: createdAt, client: "akb-browser" };
  if (text?.trim()) {
    capture.text = text
      .toWellFormed()
      .replace(/\r\n?/g, "\n")
      .replace(/[\u0000-\u0008\u000b-\u001f\u007f-\u009f]/g, "");
    // The text is the evidence. The page it came from is only a note.
    if (isWebAddress(url) && [...url].length <= 900) capture.note = `Selected on ${url}`;
  } else if (isWebAddress(url)) {
    capture.url = url;
  } else {
    return null;
  }
  const name = plain(title ?? "", 200);
  if (name) capture.title = name;
  // AKB reads at most 1 MiB for one capture file.
  return new TextEncoder().encode(JSON.stringify(capture)).length <= 1024 * 1024 ? capture : null;
}
