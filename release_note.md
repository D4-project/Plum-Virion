# Unreleased

- Negotiate asynchronous search pages through `search_help`; poll the same MCP
  `search` tool with `search_id`, preserving synchronous older controllers.
  Distinguish queue saturation, busy compute slots and unavailable backends
  through bounded, allowlisted error-code handling. Restart Virion after an
  Island upgrade to refresh capabilities. No config/dependency changes.

- Add `count` for distinct IP totals across a structured search window.
  Large counts run on Island and can be polled by ID through the same MCP tool.

- Advertise the structured `limit:N` keyword for controllers that support it.
  MCP `search` can request a total number of distinct IPs across pages while its
  numeric `limit` argument controls the size of each page.

- Initial read-only stdio MCP server with structured search, token search and
  IPv4/IPv6 scan evidence, plus deployed tag/header catalogues and query help.
- Require Plum Discovery API v1; preserve controller query and hostname scopes.
- Add private YAML configuration, authenticated HTTP with one token renewal,
  bounded calls/results and explicit errors. No credentials in Codex config.
- Add `bash install.sh --codex` and CLI connection/config checks; document
  explicit registration and troubleshooting when Virion is absent from `/mcp`.
- Adopt Plum-Island coding/documentation requirements and protocol/auth/installer tests.
