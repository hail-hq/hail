/** Plain product copy shared by the website, directory listings, and footer snapshots. */
export const PRODUCT_COPY = {
  heading: "Give your AI a real phone number and email inbox.",
  actions: "Run an AI receptionist or answering service, and handle calls, texts, and email with MCP, API, and webhooks.",
  // The owner's brand line, word for word (23 December 2026): the footer, the closing heading of
  // the developer page, social bios and the share card. The home page title is its short form.
  tagline: "Phone numbers and email inboxes for AI agents and high agency people.",
  // Its short form, the owner's words (24 December 2026): the home page title and the heading of the share card and banners.
  taglineShort: "Phone & email for AI agents and high agency people",
  // The owner's footer line after the brand line, word for word (24 December 2026).
  uses: "Receptionist for your business, support for your customers, outbound calls for sales and personal assistants.",
  assistant: "Your AI support agent answers customers by call, text, and email 24/7. It passes calls to your team when a person is needed. Your own AI can also call companies for you.",
  context: "When a customer texts and then calls, your agent can pick up from the earlier text.",
  numbers: "Get phone numbers in 120+ countries.",
  voice: "Choose a voice or bring your own.",
  availability: "Open source, or hosted with monthly plans and pay as you go.",
} as const;

export const PRODUCT_SHORT_DESCRIPTION = `${PRODUCT_COPY.heading} ${PRODUCT_COPY.actions}`;

export const PRODUCT_LONG_DESCRIPTION = [
  PRODUCT_COPY.assistant,
  PRODUCT_COPY.context,
  PRODUCT_COPY.numbers,
  PRODUCT_COPY.voice,
  PRODUCT_COPY.availability,
].join(" ");
