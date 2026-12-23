from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, replace
from types import MappingProxyType
from typing import Literal, Self

from pratfall.adapters import (
    amp,
    antigravity,
    claude,
    codex,
    copilot,
    cortex,
    crush,
    cursor,
    devin,
    droid,
    gemini,
    goose,
    grok,
    hermes,
    kilo,
    kimi,
    kiro,
    openclaw,
    opencode,
    pi,
    qwen,
    reasonix,
    vibe,
    warp,
)
from pratfall.adapters.providers import OPENROUTER_KEY
from pratfall.consumer import ConsumerFactory, decode_with
from pratfall.models import DecodedOutput, Invocation, PreparedSchema, ResolvedProfile


def _whole_document(factory: ConsumerFactory) -> Callable[[str], DecodedOutput]:
    def decoder(stdout: str) -> DecodedOutput:
        return decode_with(factory, stdout)

    return decoder


@dataclass(frozen=True)
class Adapter:
    build: Callable[[ResolvedProfile, bytes], Invocation]
    validate: Callable[[ResolvedProfile], None]
    prompt_delivery: Literal["stdin", "argument"]
    prompt_prefix: str = ""
    whole_document: Callable[[str], DecodedOutput] | None = None
    consumer: ConsumerFactory | None = None
    schema_transport: Literal["inline", "file"] | None = None
    schema_whole_document: Callable[[str], DecodedOutput] | None = None
    schema_consumer: ConsumerFactory | None = None
    validate_schema: Callable[[PreparedSchema], None] | None = None
    for_version: Callable[[str], "Adapter"] | None = None
    warnings: Callable[[ResolvedProfile], tuple[str, ...]] | None = None
    provider_key: str | None = None
    estimated_cost: bool = False
    decode: Callable[[str], DecodedOutput] = field(init=False)

    def for_schema(self, enabled: bool) -> Self:
        if not enabled:
            return self
        if self.schema_transport is None:
            raise ValueError("adapter does not support schema output")
        return replace(
            self, whole_document=self.schema_whole_document, consumer=self.schema_consumer
        )

    def __post_init__(self) -> None:
        if self.whole_document is not None and self.consumer is None:
            object.__setattr__(self, "decode", self.whole_document)
        elif self.consumer is not None and self.whole_document is None:
            object.__setattr__(self, "decode", _whole_document(self.consumer))
        else:
            raise TypeError("adapter needs exactly one of whole_document or consumer")


def _opencode_for_version(version: str) -> Adapter:
    if opencode.major_version(version) >= opencode.V2_MAJOR:
        return ADAPTER_VARIANTS["opencode"]["2"]
    return _OPENCODE


_OPENCODE_V2 = Adapter(
    build=opencode.build_v2,
    validate=opencode.validate_v2,
    prompt_delivery="stdin",
    consumer=opencode.consumer_v2,
)
_OPENCODE = Adapter(
    build=opencode.build,
    validate=opencode.validate,
    prompt_delivery="stdin",
    consumer=opencode.consumer,
    for_version=_opencode_for_version,
)


ADAPTERS: Mapping[str, Adapter] = MappingProxyType(
    {
        "claude": Adapter(
            build=claude.build,
            validate=claude.validate,
            prompt_delivery="stdin",
            whole_document=claude.decode,
            schema_transport="inline",
            schema_whole_document=claude.decode_schema,
            provider_key=OPENROUTER_KEY,
            estimated_cost=True,
        ),
        "codex": Adapter(
            build=codex.build,
            validate=codex.validate,
            prompt_delivery="stdin",
            consumer=codex.consumer,
            schema_transport="file",
            schema_consumer=codex.schema_consumer,
            provider_key=OPENROUTER_KEY,
        ),
        "gemini": Adapter(
            build=gemini.build,
            validate=gemini.validate,
            prompt_delivery="argument",
            prompt_prefix=gemini.PROMPT_PREFIX,
            whole_document=gemini.decode,
        ),
        "antigravity": Adapter(
            build=antigravity.build,
            validate=antigravity.validate,
            prompt_delivery="stdin",
            consumer=antigravity.consumer,
        ),
        "copilot": Adapter(
            build=copilot.build,
            validate=copilot.validate,
            prompt_delivery="argument",
            prompt_prefix=copilot.PROMPT_PREFIX,
            consumer=copilot.consumer,
        ),
        "kiro": Adapter(
            build=kiro.build,
            validate=kiro.validate,
            prompt_delivery="argument",
            whole_document=kiro.decode,
        ),
        "cursor": Adapter(
            build=cursor.build,
            validate=cursor.validate,
            prompt_delivery="argument",
            whole_document=cursor.decode,
            warnings=cursor.warnings,
        ),
        "openclaw": Adapter(
            build=openclaw.build,
            validate=openclaw.validate,
            prompt_delivery="stdin",
            whole_document=openclaw.decode,
        ),
        "hermes": Adapter(
            build=hermes.build,
            validate=hermes.validate,
            prompt_delivery="stdin",
            whole_document=hermes.decode,
        ),
        "opencode": _OPENCODE,
        "kimi": Adapter(
            build=kimi.build,
            validate=kimi.validate,
            prompt_delivery="argument",
            prompt_prefix=kimi.PROMPT_PREFIX,
            consumer=kimi.consumer,
        ),
        "goose": Adapter(
            build=goose.build,
            validate=goose.validate,
            prompt_delivery="stdin",
            whole_document=goose.decode,
        ),
        "kilo": Adapter(
            build=kilo.build,
            validate=kilo.validate,
            prompt_delivery="stdin",
            consumer=kilo.consumer,
        ),
        "warp": Adapter(
            build=warp.build,
            validate=warp.validate,
            prompt_delivery="argument",
            prompt_prefix=warp.PROMPT_PREFIX,
            consumer=warp.consumer,
        ),
        "qwen": Adapter(
            build=qwen.build,
            validate=qwen.validate,
            prompt_delivery="stdin",
            consumer=qwen.consumer,
            schema_transport="file",
            schema_consumer=qwen.schema_consumer,
            validate_schema=qwen.validate_schema,
        ),
        "amp": Adapter(
            build=amp.build, validate=amp.validate, prompt_delivery="stdin", consumer=amp.consumer
        ),
        "reasonix": Adapter(
            build=reasonix.build,
            validate=reasonix.validate,
            prompt_delivery="stdin",
            whole_document=reasonix.decode,
        ),
        "droid": Adapter(
            build=droid.build,
            validate=droid.validate,
            prompt_delivery="stdin",
            whole_document=droid.decode,
        ),
        "vibe": Adapter(
            build=vibe.build,
            validate=vibe.validate,
            prompt_delivery="stdin",
            whole_document=vibe.decode,
        ),
        "crush": Adapter(
            build=crush.build,
            validate=crush.validate,
            prompt_delivery="stdin",
            whole_document=crush.decode,
        ),
        "devin": Adapter(
            build=devin.build,
            validate=devin.validate,
            prompt_delivery="argument",
            whole_document=devin.decode,
        ),
        "cortex": Adapter(
            build=cortex.build,
            validate=cortex.validate,
            prompt_delivery="stdin",
            whole_document=cortex.decode,
        ),
        "grok": Adapter(
            build=grok.build,
            validate=grok.validate,
            prompt_delivery="argument",
            prompt_prefix=grok.PROMPT_PREFIX,
            whole_document=grok.decode,
        ),
        "pi": Adapter(
            build=pi.build, validate=pi.validate, prompt_delivery="stdin", consumer=pi.consumer
        ),
    }
)

ADAPTER_VARIANTS: Mapping[str, Mapping[str, Adapter]] = MappingProxyType(
    {"opencode": MappingProxyType({"2": _OPENCODE_V2})}
)
