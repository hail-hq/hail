"""Integrations: a workspace connects its own tools (help desk, CRM) and its
agents use them mid-conversation.

* ``catalog``: the integrations Hail offers. A new integration is one entry.
* ``nango``: Nango keeps each workspace's sign-in (OAuth or API token),
  refreshes it, and forwards Hail's requests to the tool (its proxy).
* ``store``: the ``integration_connections`` rows and which agents use them.
* One module per kind of tool: the requests its agent tools make.
* ``accounts``: what general code asks a tool's module about the account.

Ops: docs/operations/integrations.md.
"""
