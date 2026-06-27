"""Provider registry. Add new providers here as v2.5+ lands."""
from __future__ import annotations

from app.providers.base import GenerationProvider
from app.providers.jimeng import JimengProvider
from app.providers.openai_image import OpenAIImageProvider

_PROVIDERS: dict[str, type[GenerationProvider]] = {
    "jimeng": JimengProvider,
    "openai_image": OpenAIImageProvider,
}


def get_provider(name: str) -> GenerationProvider:
    """Return a fresh provider instance by name. Raises KeyError if unknown."""
    try:
        cls = _PROVIDERS[name]
    except KeyError:
        raise KeyError(f"未知的 provider: {name} (支持: {', '.join(_PROVIDERS)})") from None
    return cls()


def known_providers() -> list[str]:
    return list(_PROVIDERS)
