from pratfall.errors import PratError
from pratfall.models import Options

OPENROUTER_KEY = "OPENROUTER_API_KEY"
KEY_AGENTS = frozenset({"claude", "codex"})
UNVERIFIED_COST_AGENTS = frozenset({"claude"})
_MODEL_PREFIX = "openrouter/"


def prefixed_model(options: Options) -> str | None:
    model = options.model
    if options.provider is None or model is None or model.startswith(_MODEL_PREFIX):
        return model
    return _MODEL_PREFIX + model


def require_model(options: Options, label: str) -> None:
    if options.provider is not None and options.model is None:
        raise PratError(
            f"{label} needs a model with a provider; set --model or model",
            code="invalid_arguments",
            option="provider",
        )


def native_provider(options: Options) -> tuple[str, ...]:
    return () if options.provider is None else ("--provider", options.provider)
