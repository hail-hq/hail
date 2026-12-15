/**
 * Keep source Markdown relative. Resolve repository files only in rendered HTML.
 *
 * Fumadocs resolves a guide link only when it starts with `./` or `../`, so a
 * bare `agents.md` would reach the browser as written. Give every relative
 * path that prefix first; absolute URLs, root paths, and fragments stay as is.
 */
export function repositoryLink(
  href: string | undefined,
  pagePath: string,
): string | undefined {
  if (!href || /^([a-z][a-z\d+.-]*:|[/#?])/i.test(href)) return href;
  const relative =
    href.startsWith("./") || href.startsWith("../") ? href : `./${href}`;
  const repository = new URL("https://github.com/hail-hq/hail/blob/main/");
  const document = new URL(`docs/public/${pagePath}`, repository);
  const target = new URL(relative, document);
  // Published guide links stay with Fumadocs. Only other repository files go to GitHub.
  if (
    !target.pathname.startsWith(repository.pathname) ||
    target.pathname.startsWith(new URL("docs/public/", repository).pathname)
  )
    return relative;
  return target.href;
}
