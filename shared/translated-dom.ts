// A copy of lib/translated-dom.ts in hail-website, which the main site runs.
// Change both together.
//
// Keeps React working on a page the browser translates.
//
// Google Translate (built into Chrome) takes each text node out of the page
// and puts a <font> with the translation in its place. React still holds the
// text node it made, so on the next change:
//   - removing that text, or putting something before it, throws
//     "NotFoundError", and the whole page falls to its error screen;
//   - new text goes into the node nobody sees, so the page keeps showing the
//     old one: an old price, an old status.
//
// This records which <font> stands in for which text node. React's calls then
// act on the <font>, and text React changes goes back on the page, where
// Translate translates it again. Calls about any other node stay as they are,
// and still throw when they are wrong.
// https://github.com/facebook/react/issues/11538

const installed = new WeakSet<Document>();

export function keepReactWorkingWhenTranslated(doc: Document): void {
  const win = doc.defaultView;
  if (!win || installed.has(doc)) return;
  installed.add(doc);

  // Text node taken out of the page, and the element that stands in for it.
  const standIns = new WeakMap<Node, Element>();
  const isFont = (n: Node | null): n is Element => n?.nodeName === "FONT";

  const observer = new win.MutationObserver(read);
  function read(records: MutationRecord[]) {
    for (const r of records) {
      if (r.type === "characterData") {
        putBack(r.target);
        continue;
      }
      for (const node of r.removedNodes) {
        if (node.nodeType !== 3 || node.parentNode) continue;
        // Translate adds the <font> beside the text, then removes the text.
        const font = [r.previousSibling, r.nextSibling, ...r.addedNodes].find(isFont);
        if (!font || font.parentNode !== r.target) continue;
        standIns.set(node, font);
        // The page observer does not see a node outside the page.
        observer.observe(node, { characterData: true });
      }
    }
  }
  /** React changed a text that is out of the page: show it again. */
  function putBack(node: Node) {
    const font = standIns.get(node);
    if (!font || node.parentNode || !font.parentNode) return;
    standIns.delete(node);
    replaceChild.call(font.parentNode, node, font);
  }
  /** The node now in `parent` at the place of `node`. Reads the changes not
   * yet reported first: React can act right after Translate did. */
  function inPage<T extends Node | null>(parent: Node, node: T): T | Element {
    if (!node || node.parentNode === parent) return node;
    read(observer.takeRecords());
    if (node.parentNode === parent) return node;
    const font = standIns.get(node);
    return font?.parentNode === parent ? font : node;
  }

  /** The text itself is back on the page. React moved it: its <font> goes.
   * Inside its own <font>, Translate is showing the original page again and
   * removes that <font> itself. */
  function dropStandIn(node: Node) {
    const font = standIns.get(node);
    standIns.delete(node);
    if (font?.parentNode && !font.contains(node)) removeChild.call(font.parentNode, font);
  }

  const { appendChild, removeChild, insertBefore, replaceChild } = win.Node.prototype;
  win.Node.prototype.appendChild = function <T extends Node>(this: Node, node: T): T {
    appendChild.call(this, node);
    dropStandIn(node);
    return node;
  };
  win.Node.prototype.removeChild = function <T extends Node>(this: Node, child: T): T {
    const shown = inPage(this, child);
    if (shown === child) return removeChild.call(this, child) as T;
    standIns.delete(child);
    removeChild.call(this, shown);
    return child;
  };
  win.Node.prototype.insertBefore = function <T extends Node>(this: Node, node: T, before: Node | null): T {
    insertBefore.call(this, node, inPage(this, before));
    dropStandIn(node);
    return node;
  };
  win.Node.prototype.replaceChild = function <T extends Node>(this: Node, node: Node, child: T): T {
    const shown = inPage(this, child);
    if (shown === child) return replaceChild.call(this, node, child) as T;
    standIns.delete(child);
    replaceChild.call(this, node, shown);
    return child;
  };

  observer.observe(doc, { childList: true, subtree: true });
}
