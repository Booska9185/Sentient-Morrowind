"""Optional public opt-in free-provider guard; never checks or exchanges API keys."""
from __future__ import annotations

import os
from urllib.parse import urlsplit

LOCAL = {"127.0.0.1", "localhost", "::1"}
GEMINI = "generativelanguage.googleapis.com"


def paid_reason(url: object, model: object) -> str:
    """Why this request must not be sent, or "" if it costs nothing. Never repeats the address: it may hold a key."""
    if os.environ.get("SENTIENT_FREE_ONLY","").lower() not in ("1","true","yes"):
        return ""
    host = (urlsplit(str(url)).hostname or "").lower()
    name = str(model or "")
    if host in LOCAL or host == GEMINI:
        return ""
    if host == "openrouter.ai":
        return "" if name.endswith(":free") else f"FREE-ONLY LOCK: OpenRouter model '{name}' is not a free one (its name must end in ':free'). Nothing was sent."
    return f"FREE-ONLY LOCK: {host or 'an unknown address'} can charge money, so model '{name}' was not used. Nothing was sent."
