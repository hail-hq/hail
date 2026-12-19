import { DocsBody, DocsPage, DocsTitle } from "fumadocs-ui/page";
import type { Metadata } from "next";
import Link from "next/link";
import { notFound } from "next/navigation";
import type { ComponentProps } from "react";
import { OpenAPIPage } from "@/components/openapi-page";
import { openapi } from "@/lib/openapi";
import { getMDXComponents } from "@/mdx-components";
import { deriveDescription } from "@/lib/derive-meta";
import { apiSource } from "@/lib/source";
import { docsPath, pageMetadata } from "../../../../shared/site-metadata";
import { JsonLd } from "../../../../shared/JsonLd";
import { articleSchema } from "../../../../shared/structured-data";

// The /docs/api root has no generated page, so render an index that lists every
// operation. Deeper slugs render the generated OpenAPI page for one endpoint.
function ApiIndex() {
  const pages = apiSource
    .getPages()
    .slice()
    .sort((a, b) => a.data.title.localeCompare(b.data.title));
  return (
    <DocsPage>
      <JsonLd
        data={articleSchema({
          title: "API Reference",
          description:
            "Read Hail’s REST API reference for calls, SMS, email, and phone numbers. Find request fields, response formats, and the OpenAPI spec.",
          path: "/docs/api",
          image: "/docs/opengraph-image",
        })}
      />
      <DocsBody>
        <h1>API Reference</h1>
        <p>
          Hail exposes a REST API at <code>https://api.hail.so</code>. Every
          endpoint below is generated from <code>openapi/openapi.yaml</code>,
          the canonical contract that CI verifies against the live service, so
          this reference never drifts from the code.
        </p>
        <p>
          Machine-readable spec:{" "}
          <a href="/docs/api/openapi.yaml">openapi.yaml</a> ·{" "}
          <a href="/docs/api/openapi.json">openapi.json</a>
        </p>
        <p>
          Try every endpoint in Postman. Fork the public collection, paste your
          key into <code>api_key</code>, then open <strong>Start here</strong>.
        </p>
        <p>
          <a href="https://app.getpostman.com/run-collection/59134891-d34d3c4a-00eb-43f8-853d-8fc7859696b2?action=collection%2Ffork&source=rip_html&collection-url=entityId%3D59134891-d34d3c4a-00eb-43f8-853d-8fc7859696b2%26entityType%3Dcollection%26workspaceId%3Daeb5d784-d1b6-4e09-a7ad-0d2e5b442d08">
            <img
              src="https://run.pstmn.io/button.svg"
              alt="Run in Postman"
              width={128}
              height={32}
            />
          </a>
        </p>
        <p>
          Every page below (and every guide) is also available as plain markdown
          — append <code>.md</code> to its URL, or fetch{" "}
          <a href="/docs/llms.txt">llms.txt</a> (index) or{" "}
          <a href="/docs/llms-full.txt">llms-full.txt</a> (everything,
          concatenated).
        </p>
        <ul>
          {pages.map((page) => (
            <li key={page.url}>
              <Link href={page.url}>{page.data.title}</Link>
            </li>
          ))}
        </ul>
      </DocsBody>
    </DocsPage>
  );
}

export default async function Page(props: {
  params: Promise<{ slug?: string[] }>;
}) {
  const { slug } = await props.params;
  if (!slug || slug.length === 0) return <ApiIndex />;

  const page = apiSource.getPage(slug);
  if (!page) notFound();

  // The generated MDX renders <OpenAPIPage document operations/>, but the client
  // component needs the bundled schema too. Preload it on the server and inject.
  const { preloaded } = await openapi.preloadOpenAPIPage(page);
  const PreloadedOpenAPIPage = (p: ComponentProps<typeof OpenAPIPage>) => (
    <OpenAPIPage {...p} preloaded={preloaded} />
  );

  const MDX = page.data.body;
  return (
    <DocsPage toc={page.data.toc} full={page.data.full}>
      <JsonLd
        data={articleSchema({
          title: page.data.title,
          description: operationDescription(page.data),
          path: docsPath(page.url),
          image: "/docs/opengraph-image",
        })}
      />
      <DocsTitle>{page.data.title}</DocsTitle>
      <DocsBody>
        <MDX
          components={getMDXComponents({ OpenAPIPage: PreloadedOpenAPIPage })}
        />
      </DocsBody>
    </DocsPage>
  );
}

/** An operation's first paragraph is its summary, like a guide's lead. The
 * meta tag and the structured data both use it. */
function operationDescription(data: {
  title: string;
  description?: string;
}): string {
  return (
    deriveDescription(data.description ?? "") ??
    `Read the request fields and responses for ${data.title} in Hail’s REST API.`
  );
}

export function generateStaticParams() {
  return apiSource.generateParams();
}

export async function generateMetadata(props: {
  params: Promise<{ slug?: string[] }>;
}): Promise<Metadata> {
  const { slug } = await props.params;
  if (!slug || slug.length === 0) {
    return pageMetadata({
      title: "API reference | hail.so",
      description:
        "Read Hail’s REST API reference for calls, SMS, email, and phone numbers. Find request fields, response formats, and the OpenAPI spec.",
      path: "/docs/api",
      image: "/docs/opengraph-image",
    });
  }
  const page = apiSource.getPage(slug);
  if (!page) notFound();
  return pageMetadata({
    title: `${page.data.title} | hail.so`,
    description: operationDescription(page.data),
    path: docsPath(page.url),
    image: "/docs/opengraph-image",
  });
}
