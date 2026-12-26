const fs = require("node:fs/promises");
const path = require("node:path");
const { randomUUID } = require("node:crypto");
async function createText(root, text) {
  const dir = path.join(root, "Documents");
  await fs.mkdir(dir, { recursive: true, mode: 0o700 });
  if (!(await fs.lstat(dir)).isDirectory())
    throw Error("Invalid document directory.");
  const file = path.join(dir, randomUUID() + ".txt");
  await fs.writeFile(file, text, { flag: "wx", mode: 0o600 });
  if ((await fs.readFile(file, "utf8")) !== text)
    throw Error("File verification failed.");
  return file;
}
module.exports = { createText };
