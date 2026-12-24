/** Plain product copy shared by the website, directory listings, and footer snapshots. */
export const PRODUCT_COPY = {
  heading: "Give your AI a real phone number and email inbox.",
  actions: "Run a receptionist or answering service, and handle communication with MCP, API, and webhooks.",
  // The owner's brand line, word for word (23 December 2026): the footer, the closing heading of
  // the developer page, social bios and the share card. Never a page title or meta description.
  tagline: "Phone numbers and email inboxes for AI agents and high agency people.",
  assistant: "Your AI support agent answers customers by call, text, and email 24/7 and passes calls to your team when a person is needed. Your own AI can also call companies for you.",
  context: "Keep track of conversations across calls and texts.",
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
