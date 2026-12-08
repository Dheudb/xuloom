import type { Root, RootContent, PhrasingContent } from "mdast";

// Repair only numeric footnote spelling. Never guess a source URL from a number.
export default function remarkCitations() {
  return (tree: Root) => {
    const defined = new Set<string>();
    function definitions(node: Root | RootContent) {
      if (node.type === "footnoteDefinition") defined.add(node.identifier);
      if ("children" in node) node.children.forEach(definitions);
    }
    definitions(tree);
    function visit(node: Root | RootContent) {
      if (node.type === "link" || node.type === "linkReference") return;
      if (!("children" in node)) return;
      const children: typeof node.children = [];
      for (const child of node.children) {
        if (child.type !== "text") { visit(child); children.push(child as never); continue; }
        let offset = 0;
        for (const match of child.value.matchAll(/\[\^(\d{1,4})\^?\]/g)) {
          if (match.index > offset) children.push({ type: "text", value: child.value.slice(offset, match.index) } as never);
          const id = match[1];
          const citation: PhrasingContent = defined.has(id)
            ? { type: "footnoteReference", identifier: id, label: id }
            : { type: "link", url: "#unresolved-citation-" + id, children: [{ type: "text", value: id }] };
          children.push(citation as never);
          offset = match.index + match[0].length;
        }
        if (offset < child.value.length) children.push({ type: "text", value: child.value.slice(offset) } as never);
      }
      node.children = children as never;
    }
    visit(tree);
  };
}
