const path = require("node:path");
const { fileURLToPath } = require("node:url");

function sameFile(left, right) {
  const normalize = value => {
    const resolved = path.resolve(value);
    return process.platform === "win32" ? resolved.toLowerCase() : resolved;
  };
  return normalize(left) === normalize(right);
}

function trustedDocument(requestingUrl, { development = false, indexFile } = {}) {
  if (typeof requestingUrl !== "string" || !requestingUrl) return false;
  let parsed;
  try { parsed = new URL(requestingUrl); } catch { return false; }
  if (parsed.username || parsed.password) return false;
  if (development) return parsed.origin === "http://127.0.0.1:5178";
  if (parsed.protocol !== "file:" || !indexFile) return false;
  try { return sameFile(fileURLToPath(parsed), indexFile); } catch { return false; }
}

function allowMicrophone({ owner, permission, details, development, indexFile }) {
  return owner === true && permission === "media" && details?.isMainFrame === true &&
    Array.isArray(details.mediaTypes) && details.mediaTypes.includes("audio") && !details.mediaTypes.includes("video") &&
    trustedDocument(details.requestingUrl, { development, indexFile });
}

module.exports = { allowMicrophone, trustedDocument };
