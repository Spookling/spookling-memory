"""Who wrote a LOG line: its `agent`. Not who is speaking, which is its `role`.

The hooks name the harness they copied the turns from. USER and MCP are the writers that are not a hook."""
ROLES = ("user", "assistant")  # who is speaking in a turn: all /v1/ingest takes
USER = "user"  # a caller of /v1/ingest that names no writer
MCP = "mcp"  # the memory_ingest tool: the reader model chose these lines, their roles and their date
