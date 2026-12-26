const destructive =
  /rm\s+-[a-z]*(?:r[a-z]*f|f[a-z]*r)|\bsudo\b|\bmkfs\b|\bdd\s+if=|:\(\)\s*\{|\bdiskutil\s+erase|csrutil\s+disable/i;
const windows =
  /(?:^|[;&|({'\r\n"]|\b(?:cmd|powershell|pwsh)(?:\.exe)?\s+(?:[/-]\w+\s+)*)\s*@?(?:[\w.:/\\-]*[/\\])?(?:(?:del|erase|rd|rmdir|deltree|diskpart|shutdown|taskkill|bcdedit|remove-item|ri|rm|clear-disk|initialize-disk|format-volume|remove-partition|remove-volume|stop-computer|restart-computer|stop-process|invoke-expression|iex)(?:\.exe)?(?=[\s/;"']|$)|format(?:\.com|\.exe)?\s+(?:[a-z]:|\/)|sc(?:\.exe)?\s+delete\b|reg(?:\.exe)?\s+(?:delete|import|restore)\b|vssadmin(?:\.exe)?\s+delete\b|(?:powershell|pwsh)(?:\.exe)?\s+(?:-\w+\s+)*-e(?:nc(?:odedcommand)?)?\s)/i;
const fetcher = /\b(?:curl|wget)\b/i;
const shell = /(?:\b(?:(?:ba|z|da|k|a|c|tc|mk|ya)?sh|fish)|\$\{?shell)\b/i;
function remoteScript(line) {
  const at = line.search(fetcher);
  if (at < 0) return false;
  const pipe = line.slice(at).search(/(?<!\|)\|(?!\|)|>\(/);
  if (pipe >= 0 && shell.test(line.slice(at + pipe))) return true;
  const before = line.slice(0, at);
  return (
    /[$<=]\(|\x60/.test(before) &&
    (shell.test(before) || /\b(?:eval|source)\b/.test(before))
  );
}
function blocked(text, platform) {
  const plain = text
    .normalize("NFKC")
    .replace(/\$\{IFS\}|\$IFS|\\\r?\n/g, " ")
    .replace(/\$'([\w./-]*)'/g, "$1")
    .replace(/(['"])([\w./-]*)\1/g, "$2")
    .replace(/\\(?=[a-z0-9])/gi, "");
  return (
    destructive.test(plain) ||
    plain.split(/[\r\n]/).some(remoteScript) ||
    (platform === "win32" && windows.test(plain))
  );
}

function verdict(step, platform = process.platform) {
  if (step.action === "type") {
    if (blocked(step.text, platform)) return "deny";
    if (/[\p{Cc}\p{Cf}\u2028\u2029]/u.test(step.text)) return "confirm";
  }
  if (step.action === "press") {
    const mac = platform === "darwin";
    const keys = step.text
      .toLowerCase()
      .replace(/\s/g, "")
      .replaceAll("primary", mac ? "meta" : "ctrl")
      .split("+");
    const key = keys.pop();
    const cmd = keys.includes("meta"),
      shift = keys.includes("shift");
    if (
      key === "enter" ||
      (mac &&
        cmd &&
        (["delete", "backspace"].includes(key) || (shift && key === "d"))) ||
      (!mac &&
        ((shift && key === "delete") || (keys.includes("alt") && key === "s")))
    )
      return "confirm";
  }
  return "allow";
}

function inspect(steps, platform = process.platform) {
  let typed = "";
  const decisions = steps.map((step) => {
    if (step.action === "type") {
      typed += step.text;
      if (blocked(typed, platform)) return "deny";
    } else if (step.action !== "wait") typed = "";
    return verdict(step, platform);
  });
  return decisions;
}
module.exports = { inspect, verdict };
