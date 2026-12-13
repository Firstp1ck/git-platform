ROUTES = frozenset(
    {
        "openai-api",
        "openai-codex",
        "google-api",
        "google-antigravity",
        "anthropic-api",
        "anthropic-claude-code",
    }
)


def parse_routes(value):
    routes = value.split(",") if value else []
    if len(routes) != len(set(routes)) or not ROUTES.issuperset(routes):
        raise ValueError("Expected distinct review routes.")
    return sorted(routes)
