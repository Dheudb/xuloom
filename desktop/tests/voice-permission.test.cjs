const test = require("node:test");
const assert = require("node:assert/strict");
const path = require("node:path");
const { pathToFileURL } = require("node:url");
const { allowMicrophone, trustedDocument } = require("../electron/permission-policy.cjs");

const indexFile = path.resolve(__dirname, "../dist/index.html");
const productionURL = pathToFileURL(indexFile).href;
const request = (requestingUrl, extra = {}) => ({
  owner: true, permission: "media", indexFile,
  details: { isMainFrame: true, mediaTypes: ["audio"], requestingUrl, ...extra },
});

test("microphone access is limited to the trusted main application document", () => {
  assert.equal(allowMicrophone(request(productionURL)), true);
  assert.equal(allowMicrophone(request(productionURL + "?voice=1#composer")), true);
  assert.equal(allowMicrophone(request("https://example.test/")), false);
  assert.equal(allowMicrophone(request(pathToFileURL(path.resolve(__dirname, "other.html")).href)), false);
  assert.equal(allowMicrophone(request("not a URL")), false);
  assert.equal(allowMicrophone(request(undefined)), false);
});

test("subframes, video and other permission owners remain denied", () => {
  assert.equal(allowMicrophone(request(productionURL, { isMainFrame: false })), false);
  assert.equal(allowMicrophone(request(productionURL, { mediaTypes: ["audio", "video"] })), false);
  assert.equal(allowMicrophone({ ...request(productionURL), owner: false }), false);
  assert.equal(allowMicrophone({ ...request(productionURL), permission: "camera" }), false);
  assert.equal(allowMicrophone({ ...request(productionURL), details: undefined }), false);
});

test("development trusts only the exact loopback Vite origin", () => {
  const options = { development: true, indexFile };
  assert.equal(trustedDocument("http://127.0.0.1:5178/chat", options), true);
  assert.equal(trustedDocument("http://127.0.0.1:5178.evil.test/", options), false);
  assert.equal(trustedDocument("http://localhost:5178/", options), false);
  assert.equal(trustedDocument("https://127.0.0.1:5178/", options), false);
  assert.equal(trustedDocument(productionURL, options), false);
  assert.equal(allowMicrophone({ ...request("http://127.0.0.1:5178/"), development: true }), true);
});
