const test = require('node:test'), assert = require('node:assert/strict');
async function parse(text) {
 const [{ unified }, { default: parser }, { default: gfm }, { default: math }, { default: citations }] = await Promise.all([
  import('unified'), import('remark-parse'), import('remark-gfm'), import('remark-math'), import('../src/remark-citations.ts')]);
 const p = unified().use(parser).use(gfm).use(math).use(citations); return p.run(p.parse(text));
}
function collect(tree, type) { return [tree.type === type ? tree : null, ...(tree.children || []).flatMap(n => collect(n, type))].filter(Boolean); }
test('malformed numeric citations use real same-document definitions', async () => {
 const tree = await parse('Finding[^5^].\n\n[^5]: [Paper](https://example.org/paper)');
 assert.equal(collect(tree,'footnoteReference')[0].identifier, '5');
 assert.equal(collect(tree,'link')[0].url,'https://example.org/paper');
});
test('missing definitions are marked unresolved without inventing a link', async () => {
 const tree = await parse('Finding[^5^][^2].');
 assert.deepEqual(collect(tree,'link').map(n=>n.url),['#unresolved-citation-5','#unresolved-citation-2']);
});
test('standard footnotes, code, math and link labels preserve their meaning', async () => {
 const tree = await parse('Text[^a]. `[^5^]` $x[^5^]$ [label[^5^]](https://example.org)\n\n[^a]: A source.');
 assert.equal(collect(tree,'footnoteReference').length,1);
 assert.equal(collect(tree,'inlineCode')[0].value,'[^5^]');
 assert.equal(collect(tree,'inlineMath')[0].value,'x[^5^]');
 assert.equal(collect(tree,'link').length,1);
});
