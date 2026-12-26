/** Plain product copy shared by the website, directory listings, and footer snapshots. */
export const PRODUCT_COPY = {
  heading: "Get an AI agent that answers calls, texts, and email.",
  actions: "Run an AI receptionist, support agent, sales agent, or personal assistant. Or build on MCP and the API.",
  // The owner's brand line, word for word (23 December 2026): the footer, the closing heading of
  // the developer page, social bios and the share card. The home page title is its short form.
  tagline: "Phone numbers and email inboxes for AI agents and high agency people.",
  // Its short form, the owner's words (24 December 2026): the home page title and the heading of the share card and banners.
  taglineShort: "Phone & email for AI agents and high agency people",
  // The owner's footer line after the brand line, word for word (24 December 2026).
  uses: "Receptionist for your business, support for your customers, outbound calls for sales and personal assistants.",
  assistant: "Get an AI agent that answers your customers by call, text, and email 24/7, as your receptionist or support team. It books appointments and follows up with leads before they go to a competitor. As your personal assistant, it calls companies for you, like booking a table or chasing a refund. It passes a call to you or your team when a person is needed. Already have your own AI? Give it a phone number and email inbox with MCP, API, and webhooks.",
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
