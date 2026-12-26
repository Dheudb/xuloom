const instructions =
  " Never use Run, scripts, services, management consoles or elevation. Stop at protected windows and permission prompts.";
const restricted =
  /^(?:(?:[\w.:/\\ -]+[\\/])?(?:cmd|powershell|pwsh|wt|regedit|regedt32|mmc|taskmgr|runas|msconfig|control|wscript|cscript|diskpart|schtasks|netsh|wmic|bcdedit)(?:\.exe)?(?:\s|$)|(?:sc(?:\.exe)?|net(?:\.exe)?)\s+(?:start|stop|create|delete|config|query)\b|[\w-]+\.(?:msc|cpl)\b|ms-settings:|(?:windows (?:powershell|terminal)|services|task manager|computer management|device manager|服务|终端|命令提示符|任务管理器|计算机管理|设备管理器|注册表编辑器|以管理员身份运行)$)/iu;

// Check the whole batch, including predicted steps after an observation.
function validateWindows(steps) {
  const held = new Set();
  let typed = "";
  for (const { action, text } of steps) {
    if (action === "keydown") held.add(text);
    if (action === "keyup") held.delete(text);
    if (action === "release") held.clear();
    if (action === "type" || action === "paste") {
      typed += text;
      if (typed.split(/\r?\n/).some((line) => restricted.test(line.trim())))
        throw Error("Blocked unsafe shell input.");
    } else typed = "";
    if (action !== "press" && action !== "hotkey") continue;
    const keys = new Set([...held, ...text.toLowerCase().split(/\s*\+\s*/)]);
    const key = text.split("+").at(-1).trim().toLowerCase();
    if (
      (keys.has("meta") && ["r", "x", "i", "u", "pause"].includes(key)) ||
      ((keys.has("ctrl") || keys.has("primary")) &&
        keys.has("shift") &&
        ["escape", "enter"].includes(key)) ||
      (keys.has("ctrl") && keys.has("alt") && key === "delete")
    )
      throw Error("Blocked unsafe shell input.");
  }
}
module.exports = { instructions, validateWindows };
