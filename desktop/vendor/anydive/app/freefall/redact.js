function redact(message, key = "", env = process.env) {
  const mark = "[redacted]";
  let text = String(message).slice(0, 64 * 1024);
  const secrets = Object.keys(env)
    .filter((name) => /_(?:KEY|TOKEN|SECRET)$/i.test(name))
    .map((name) => env[name])
    .filter((v) => v?.length >= 8);
  if (key) secrets.push(key);
  for (const value of secrets.sort((a, b) => b.length - a.length))
    text = text.replaceAll(value, mark);
  return text
    .replace(/\S+/g, (token) => {
      const start = token.indexOf("://"),
        at = token.lastIndexOf("@");
      return start >= 0 && at >= start + 3
        ? token.slice(0, start + 3) + mark + token.slice(at)
        : token;
    })
    .replace(/(authorization"?\s*[:=]\s*"?)[^\r\n"']+/gi, "$1" + mark)
    .replace(/\b(Bearer|Basic)\s+[a-z0-9._~+/=-]{6,}/gi, "$1 " + mark)
    .replace(
      /([?&;](?:key|api[_-]?key|access[_-]?token|token|secret)=)[^&\s"'<>]+/gi,
      "$1" + mark,
    )
    .replace(
      /((?:x-goog-api-key|x-api-key|api[_-]?key|access[_-]?token)"?\s*[:=]\s*"?)[^\s"',;&}]+/gi,
      "$1" + mark,
    )
    .replace(
      /\b(?:sk-[\w-]{8,}|vck_[\w-]{16,}|AIza[\w-]{30,}|eyJ[\w-]{8,}\.[\w-]{4,}\.[\w-]{4,})/g,
      mark,
    );
}
module.exports = { redact };
