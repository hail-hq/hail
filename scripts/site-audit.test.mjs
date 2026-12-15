import assert from "node:assert/strict";
import { existsSync, readdirSync, readFileSync } from "node:fs";
import test from "node:test";
import { parse } from "yaml";
import { deriveDescription } from "../docs-site/lib/derive-meta.ts";
import { repositoryLink } from "../docs-site/lib/repository-link.ts";
import { docsPath, pageMetadata } from "../shared/site-metadata.ts";

const root = new URL("../", import.meta.url);

test("each docs path has its own canonical and complete social metadata", () => {
  const paths = JSON.parse(
    readFileSync(new URL("docs-site/urls.json", root), "utf8"),
  );
  paths.push("/docs/api", "/docs/api/create_call_v1_calls_post");
  for (const path of paths) {
    const loaderPath = path === "/docs" ? "/" : path.slice(5);
    assert.equal(docsPath(loaderPath), path);
    const metadata = pageMetadata({
      title: "Guide | hail.so",
      description: "Guide",
      path,
      image: "/docs/opengraph-image",
    });
    assert.equal(metadata.alternates.canonical, `https://hail.so${path}`);
    assert.equal(metadata.openGraph.url, metadata.alternates.canonical);
    assert.deepEqual(metadata.twitter.images, metadata.openGraph.images);
  }
});

test("audited source links stay relative and render as valid repository URLs", () => {
  for (const path of [
    "docs/public/cli.md",
    "docs/public/self-host/telnyx.md",
    "docs/public/self-host/didww.md",
  ]) {
    const markdown = readFileSync(new URL(path, root), "utf8");
    assert.doesNotMatch(
      markdown,
      /https:\/\/github\.com\/hail-hq\/hail\/blob\/main\//,
    );
    let links = 0;
    for (const [, href] of markdown.matchAll(/\]\(([^)]+)\)/g)) {
      const rendered = repositoryLink(href, path.slice("docs/public/".length));
      if (!rendered.startsWith("https://github.com/")) continue;
      links++;
      const target = new URL(rendered).pathname.slice(
        "/hail-hq/hail/blob/main/".length,
      );
      assert.ok(existsSync(new URL(target, root)), `${path}: ${target}`);
    }
    assert.ok(links > 0, path);
  }
});

test("guide, external, fragment, and unsafe traversal links remain unchanged", () => {
  for (const href of [
    "./twilio.md",
    "../mcp.md",
    "https://example.com",
    "#setup",
    undefined,
    "../../../../outside.md",
  ]) {
    assert.equal(repositoryLink(href, "self-host/telnyx.md"), href);
  }
  for (const href of [
    "mailto:help@example.com",
    "/docs/api",
    "//example.com",
    "?q=1",
  ]) {
    assert.equal(repositoryLink(href, "README.md"), href);
  }
  assert.equal(
    repositoryLink(
      "../../../core/hailhq/core/carrier_routing.py#L1",
      "self-host/telnyx.md",
    ),
    "https://github.com/hail-hq/hail/blob/main/core/hailhq/core/carrier_routing.py#L1",
  );
});

test("bare guide links get the ./ prefix Fumadocs needs to resolve them", () => {
  assert.equal(repositoryLink("agents.md", "README.md"), "./agents.md");
  assert.equal(
    repositoryLink("webhooks.md#call-summarized", "agents.md"),
    "./webhooks.md#call-summarized",
  );
  assert.equal(
    repositoryLink("twilio.md", "self-host/README.md"),
    "./twilio.md",
  );
});

test("every relative link in the published docs points to a file that exists", () => {
  const dir = new URL("docs/public/", root);
  const pages = readdirSync(dir, { recursive: true }).filter((file) =>
    file.endsWith(".md"),
  );
  assert.ok(pages.length > 10);
  for (const page of pages) {
    const markdown = readFileSync(new URL(page, dir), "utf8").replace(
      /```[\s\S]*?```|`[^`\n]*`/g,
      "",
    );
    for (const [, href] of markdown.matchAll(/\]\(([^)\s]+)\)/g)) {
      const rendered = repositoryLink(href, page);
      if (rendered === href && !href.startsWith(".")) continue;
      const target = rendered.startsWith("https://github.com/")
        ? new URL(
            new URL(rendered).pathname.slice("/hail-hq/hail/blob/main/".length),
            root,
          )
        : new URL(rendered.replace(/#.*$/, ""), new URL(page, dir));
      assert.ok(existsSync(target), `${page}: ${href}`);
    }
  }
});

for (const [zone, origin] of [
  ["docs", process.env.DOCS_TEST_ORIGIN],
  ["costs", process.env.COSTS_TEST_ORIGIN],
]) {
  test(
    `${zone} sitemap pages render self canonicals and social URLs`,
    { skip: !origin },
    async () => {
      const response = await fetch(`${origin}/${zone}/sitemap.xml`);
      assert.equal(response.status, 200);
      const sitemap = await response.text();
      const urls = [...sitemap.matchAll(/<loc>(.*?)<\/loc>/g)].map(([, url]) =>
        url.replaceAll("&amp;", "&"),
      );
      assert.ok(urls.length > 1);
      assert.equal(new Set(urls).size, urls.length);
      for (let start = 0; start < urls.length; start += 6) {
        await Promise.all(
          urls.slice(start, start + 6).map(async (url) => {
            const path = new URL(url).pathname;
            const page = await fetch(`${origin}${path}`);
            assert.equal(page.status, 200, url);
            const html = await page.text();
            if (
              zone === "docs" &&
              ["/docs/self-host/telnyx", "/docs/self-host/didww"].includes(path)
            ) {
              assert.ok(
                html.includes(
                  'href="https://github.com/hail-hq/hail/blob/main/core/hailhq/core/carrier_routing.py"',
                ),
                `${url}: source link`,
              );
              assert.ok(
                html.includes('href="/docs/self-host/twilio"'),
                `${url}: sibling guide`,
              );
              assert.ok(
                !/href="\/(?:core|openapi)\//.test(html),
                `${url}: broken source route`,
              );
            }
            const title = html.match(/<title>(.*?)<\/title>/)?.[1];
            assert.ok(title && title.length <= 60, `${url}: title length`);
            const canonical = html.match(
              /<link[^>]*rel="canonical"[^>]*href="([^"]+)"/,
            );
            assert.equal(canonical?.[1], url, `${url}: canonical`);
            const ogUrl = html.match(
              /<meta[^>]*property="og:url"[^>]*content="([^"]+)"/,
            );
            assert.equal(ogUrl?.[1], url, `${url}: og:url`);
            assert.ok(html.includes('property="og:image"'), `${url}: og:image`);
            assert.ok(
              html.includes('name="twitter:image"'),
              `${url}: twitter:image`,
            );
            assert.ok(
              !html.includes('href="/wallet"') &&
                !html.includes('href="https://hail.so/wallet"'),
              `${url}: broken wallet link`,
            );
          }),
        );
      }
    },
  );
}

test("every docs page and API operation starts with a summary short enough for search results", () => {
  // Search results show about 160 characters. The guide's lead paragraph and
  // the operation's first docstring paragraph are the meta description, so
  // write them short; the details go in the next paragraph.
  const dir = new URL("docs/public/", root);
  const pages = readdirSync(dir, { recursive: true }).filter((file) =>
    file.endsWith(".md"),
  );
  for (const page of pages) {
    const lead = deriveDescription(readFileSync(new URL(page, dir), "utf8"));
    assert.ok(!lead || lead.length <= 160, `${page}: ${lead?.length}`);
  }
  const spec = parse(
    readFileSync(new URL("openapi/openapi.yaml", root), "utf8"),
  );
  let operations = 0;
  for (const methods of Object.values(spec.paths)) {
    for (const operation of Object.values(methods)) {
      if (!operation?.description) continue;
      operations++;
      const summary = deriveDescription(operation.description);
      assert.ok(
        !summary || summary.length <= 160,
        `${operation.operationId}: ${summary?.length}`,
      );
    }
  }
  assert.ok(pages.length > 10 && operations > 100);
});

test("a derived description keeps underscores inside names", () => {
  assert.equal(
    deriveDescription("# T\n\nSet `voice_config.language` and _stress_ it.\n"),
    "Set voice_config.language and stress it.",
  );
});
