// Exercise advanced or legacy actions only after discovering their schemas.
// Keep each fixture's action count separate from the single discovery receipt.
const assert = require("node:assert/strict");
const discoveryPrefix = "fixture-discover-";
function actionReceipt(message) {
  return message.role === "tool" && !message.tool_call_id?.startsWith(discoveryPrefix);
}
function requestTool(body, response, name) {
  const discoveryId = discoveryPrefix + name;
  const names = body.tools.map(tool => tool.function.name);
  if (names.includes(name)) return false;
  assert(names.includes("ToolSearch"), "This fixture requires tool discovery");
  assert(!body.messages.some(m => m.tool_call_id === discoveryId), "Activation must expose " + name);
  const call = { index: 0, id: discoveryId, type: "function", function: { name: "ToolSearch",
    arguments: JSON.stringify({ query: name, activate: [name] }) } };
  response.writeHead(200, { "Content-Type": "text/event-stream" });
  const chunk = (delta, finish_reason) => "data: " + JSON.stringify({ choices: [{ index: 0, delta, finish_reason }] }) + "\n\n";
  response.end(chunk({ tool_calls: [call] }, null) + chunk({}, "tool_calls") + "data: [DONE]\n\n");
  return true;
}
module.exports = { requestTool, actionReceipt };
