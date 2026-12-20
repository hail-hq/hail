"use client";
import { createOpenAPIPage } from "fumadocs-openapi/ui";
import PlaygroundClient from "fumadocs-openapi/playground/client";

// createOpenAPIPage is a client factory (it wires up the interactive schema
// viewer), so it must be constructed inside a client module. The generated
// content/api MDX pulls this in through the MDX component map.
export const OpenAPIPage = createOpenAPIPage({
  playground: {
    // The default playground, with `ph-no-capture`: PostHog session recordings
    // and autocapture skip it, so an API key someone types and the API's answer
    // (customer data) never leave the browser.
    render: ({ path, method, operation, pathItem }) => (
      <PlaygroundClient
        className="ph-no-capture"
        route={path}
        method={method}
        operation={operation}
        pathItem={pathItem}
        writeOnly
        readOnly={false}
      />
    ),
  },
});
