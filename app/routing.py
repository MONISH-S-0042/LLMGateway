from dataclasses import dataclass

from app.auth import Caller
from app.config import AliasEntry, AliasRule, ModelEntry
from app.errors import ModelNotFoundError, PermissionDeniedError
from app.schemas import ChatCompletionRequest


@dataclass(frozen=True)
class RequestFeatures:
    prompt_tokens: int
    has_images: bool
    has_tools: bool
    wants_json: bool


def describe(body: ChatCompletionRequest) -> RequestFeatures:
    chars = 0
    has_images = False
    for message in body.messages:
        content = message.content
        if isinstance(content, str):
            chars += len(content)
        elif isinstance(content, list):
            for part in content:
                if part.get("type") == "text":
                    chars += len(str(part.get("text", "")))
                elif part.get("type") == "image_url":
                    has_images = True
    extras = body.model_extra or {}
    response_format = extras.get("response_format")
    return RequestFeatures(
        prompt_tokens=chars // 4,
        has_images=has_images,
        has_tools=bool(extras.get("tools")),
        wants_json=isinstance(response_format, dict)
        and response_format.get("type") in ("json_object", "json_schema"),
    )


def _matches(rule: AliasRule, features: RequestFeatures) -> bool:
    checks = [
        rule.prompt_tokens_over is None
        or features.prompt_tokens >= rule.prompt_tokens_over,
        rule.has_images is None or rule.has_images == features.has_images,
        rule.has_tools is None or rule.has_tools == features.has_tools,
        rule.wants_json is None or rule.wants_json == features.wants_json,
    ]
    return all(checks)


def resolve_model(
    body: ChatCompletionRequest,
    catalog: dict[str, ModelEntry],
    aliases: dict[str, AliasEntry],
    providers: dict,
    caller: Caller,
) -> ModelEntry:
    alias = aliases.get(body.model)
    if alias is None:
        entry = catalog.get(body.model)
        if entry is None:
            raise ModelNotFoundError(f"Model '{body.model}' not found", param="model")
        caller.check_model(entry.id)
        if entry.provider not in providers:
            raise ModelNotFoundError(
                f"Model '{body.model}' is not available", param="model"
            )
        return entry

    features = describe(body)
    preferred = [rule.use for rule in alias.rules if _matches(rule, features)] + [
        alias.default
    ]
    blocked = False
    for model_id in preferred:
        entry = catalog[model_id]
        if entry.provider not in providers:
            continue
        if not caller.allows(model_id):
            blocked = True
            continue
        return entry
    if blocked:
        raise PermissionDeniedError(
            f"This API key cannot use any model behind '{alias.name}'", param="model"
        )
    raise ModelNotFoundError(
        f"No model is currently available for '{alias.name}'", param="model"
    )
