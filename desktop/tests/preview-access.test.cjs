const test = require("node:test"), assert = require("node:assert/strict");
const fs = require("node:fs"), os = require("node:os"), path = require("node:path");
const {previewParams, authorizePreview} = require("../electron/preview-access.cjs");

test("outside preview requires explicit session authorization and cannot authorize writes or siblings", async () => {
  const fixture = fs.mkdtempSync(path.join(os.tmpdir(), "preview-access-"));
  try {
    const workspace=path.join(fixture,"workspace"), output=path.join(fixture,"output"), sibling=path.join(fixture,"secret.txt");
    fs.mkdirSync(workspace);fs.mkdirSync(output);fs.writeFileSync(path.join(output,"book.txt"),"output");fs.writeFileSync(sibling,"private");
    const source={project:workspace};
    assert.equal(previewParams(source,"files.read",{path:sibling,_preview_root:fixture})._preview_root,undefined);
    assert((await authorizePreview(source, output, async()=>false)).cancelled);
    assert.equal(source.previewRoots,undefined);
    await authorizePreview(source,output,async root=>{assert.equal(root,fs.realpathSync(output));return true;});
    assert.equal(previewParams(source,"files.read",{path:path.join(output,"book.txt")})._preview_root,fs.realpathSync(output));
    assert.equal(previewParams(source,"files.reference",{path:"book.txt"}).path,path.join(output,"book.txt"));
    assert.equal(previewParams(source,"files.read",{path:sibling,_preview_root:fixture})._preview_root,undefined);
    assert.equal(previewParams(source,"files.undo",{path:path.join(output,"book.txt"),_preview_root:output})._preview_root,undefined);
    assert.equal(previewParams({project:workspace},"files.read",{path:path.join(output,"book.txt")})._preview_root,undefined);
  } finally {fs.rmSync(fixture,{recursive:true,force:true});}
});
