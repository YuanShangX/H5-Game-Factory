"""Validated controls, provider identities and credential reuse rules shared by saves and probes."""

import json
from decimal import Decimal
from typing import Annotated, Literal
from uuid import UUID

from pydantic import Field, SecretStr, model_validator

from app.ai.gateway import Record
from app.config import Settings, provider_url
from app.credentials import protect, unprotect
from app.errors import AppError
from app.harness.files import fingerprint

Amount = Annotated[Decimal, Field(ge=0, max_digits=18, decimal_places=6)]
Unit = Annotated[str, Field(pattern=r"^[A-Z]{3}$")]
Name = Annotated[str, Field(max_length=256, pattern=r"^[^\x00-\x1f\x7f]*$")]
Transport = Literal["httpx", "curl"]
Revision = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
Kind = Literal["llm", "image"]


def subset(model: type[Record], obj: Record | Settings) -> dict:
    return {key: getattr(obj, key) for key in model.model_fields}


class Controls(Record):
    llm_timeout: float = Field(gt=0, le=1800)
    step_timeout: int = Field(ge=5, le=7200)
    worker_count: int = Field(ge=1, le=12)
    source_limit: int = Field(ge=4096, le=10_000_000)
    receipt_poll_seconds: int = Field(ge=10, le=86400)
    default_budget: Amount | None
    default_unit: Unit


class TextOptions(Record):
    llm_model: Name
    llm_vision_model: Name
    llm_response_format: Literal["json_schema", "json_object"]
    llm_transport: Transport
    price_currency: Unit | None
    input_per_million: Amount | None
    output_per_million: Amount | None


class ImageOptions(Record):
    image_model: Name
    image_usage_terms: str = Field(max_length=4000)
    image_cost: Amount | None
    image_unit: Unit


class Options(Controls, TextOptions, ImageOptions):
    """The legacy non-secret API contract and v1 file schema."""

    @model_validator(mode="after")
    def prices(self):
        if self.price_currency == "TOK":
            raise ValueError("TOK 按实际用量计算，不需要金额单价")
        if self.default_unit != "TOK" and (
            self.default_unit != self.price_currency
            or self.input_per_million is None
            or self.output_per_million is None
        ):
            raise ValueError("默认金额预算需设置同币种的输入和输出单价")
        return self

    @classmethod
    def from_settings(cls, settings: Settings):
        return cls.model_validate(subset(cls, settings))

    @property
    def revision(self):
        return fingerprint(self.model_dump(mode="json"))


class Provider(Record):
    id: UUID
    name: str = Field(min_length=1, max_length=64, pattern=r"^[^\x00-\x1f\x7f]+$")
    base_url: str = Field(max_length=2048, repr=False)
    receipt_path: str = Field(default="", max_length=160, pattern=r"^([A-Za-z0-9_-]+/)*$")
    enabled: bool = Field(default=True, strict=True)
    api_key: SecretStr | None = Field(default=None, exclude=True, repr=False)
    confirm_key: bool = Field(default=False, exclude=True, strict=True)
    clear_key: bool = Field(default=False, exclude=True, strict=True)

    @property
    def key(self) -> SecretStr:
        return self.api_key or SecretStr("")

    def public(self) -> dict:
        raw = self.key.get_secret_value()
        hint = ("•••• " + raw[-4:] if len(raw) >= 12 else "••••") if raw else ""
        return {**self.model_dump(mode="json"), "key_hint": hint}

    def resolve(self, saved: "Provider | None", *, switching: bool):
        """A key is scoped to one provider ID, service kind and exact normalised API root."""
        try:
            url = provider_url(self.base_url)
        except ValueError:
            raise AppError(
                422,
                "provider_url",
                "Base URL 需使用 HTTPS 或本机 HTTP，不能包含账号、查询参数或片段",
            ) from None
        raw = self.key.get_secret_value()
        if raw and (
            not url
            or self.clear_key
            or len(raw) > 4096
            or not raw.isascii()
            or not raw.isprintable()
            or any(c.isspace() for c in raw)
            or set(raw) == {"*"}
        ):
            raise AppError(
                422, "provider_key", "请核对地址并粘贴有效的 API Key，无需填写 Bearer 前缀"
            )
        if saved and saved.key and not raw and not self.clear_key:
            if url != saved.base_url:
                raise AppError(422, "key_required", "地址已改变，请重新输入该地址的 API Key")
            if switching and not self.confirm_key:
                raise AppError(422, "confirm_key", "切换供应商前请确认使用目标供应商的已存密钥")
            raw = saved.key.get_secret_value()
        # Prevent accidental pastes into fields that are sent back to the browser.
        if (
            raw
            and len(raw) >= 8
            and any(raw in value for value in self.model_dump().values() if isinstance(value, str))
        ):
            raise AppError(422, "key_in_field", "请只在 API Key 输入框填写密钥")
        return self.model_copy(
            update={
                "base_url": url,
                "api_key": SecretStr(raw) if raw else None,
                "confirm_key": False,
                "clear_key": False,
            }
        )


class Language(Provider, TextOptions):
    pass


class Picture(Provider, ImageOptions):
    image_transport: Transport


class Providers(Record):
    """The first entry in each independent list is selected. Only selected entries reach jobs."""

    controls: Controls
    llm: list[Language] = Field(min_length=1, max_length=32)
    image: list[Picture] = Field(min_length=1, max_length=32)

    @classmethod
    def initial(cls, base: Settings, opts: Options):
        return cls(
            controls=Controls(**subset(Controls, opts)),
            llm=[
                Language(
                    id=UUID(int=1),
                    name="默认 LLM",
                    base_url=base.llm_base_url,
                    api_key=base.llm_api_key if base.llm_base_url else None,
                    receipt_path=base.llm_receipt_path,
                    **subset(TextOptions, opts),
                )
            ],
            image=[
                Picture(
                    id=UUID(int=2),
                    name="默认 Image",
                    base_url=base.image_base_url,
                    api_key=base.image_api_key if base.image_base_url else None,
                    receipt_path=base.image_receipt_path,
                    image_transport=base.image_transport or opts.llm_transport,
                    **subset(ImageOptions, opts),
                )
            ],
        )

    @property
    def options(self) -> Options:
        return Options(
            **self.controls.model_dump(),
            **subset(TextOptions, self.llm[0]),
            **subset(ImageOptions, self.image[0]),
        )

    def with_options(self, options: Options):
        return self.model_copy(
            update={
                "controls": Controls(**subset(Controls, options)),
                "llm": [self.llm[0].model_copy(update=subset(TextOptions, options)), *self.llm[1:]],
                "image": [
                    self.image[0].model_copy(update=subset(ImageOptions, options)),
                    *self.image[1:],
                ],
            }
        )

    def selected(self):
        # A disabled account should not leave a redundant copy of its key in the queue.
        def active(item: Provider):
            return item if item.enabled else item.model_copy(update={"api_key": None})

        return self.model_copy(
            update={"llm": [active(self.llm[0])], "image": [active(self.image[0])]}
        )

    def seal(self, purpose: str) -> bytes:
        # Secrets are excluded from every normal Pydantic serialisation, including nested dumps.
        data = self.model_dump(mode="json")
        for group in ("llm", "image"):
            for item, meta in zip(getattr(self, group), data[group], strict=True):
                meta["api_key"] = item.key.get_secret_value()
        return protect(
            json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode(), purpose
        )

    @classmethod
    def open(cls, payload: bytes, purpose: str):
        try:
            return cls.model_validate_json(unprotect(payload, purpose))
        except ValueError:
            raise AppError(503, "settings_invalid", "配置格式无效，请核对设置备份") from None

    def settings(self, base: Settings) -> Settings:
        values = self.options.model_dump()
        values["image_transport"] = self.image[0].image_transport
        for kind in ("llm", "image"):
            item = getattr(self, kind)[0]
            values[kind + "_base_url"] = item.base_url if item.enabled else ""
            values[kind + "_api_key"] = item.key if item.enabled else SecretStr("")
            values[kind + "_receipt_path"] = item.receipt_path if item.enabled else ""
        return base.model_copy(update=values)

    def public(self) -> dict:
        return {
            "controls": self.controls.model_dump(mode="json"),
            "llm": [item.public() for item in self.llm],
            "image": [item.public() for item in self.image],
        }

    def check_public_fields(self, previous: "Providers") -> None:
        """Protect both API versions, including pastes into a different or replacement profile."""
        secrets = {
            item.key.get_secret_value()
            for book in (previous, self)
            for item in book.llm + book.image
            if item.key
        }
        for item in self.llm + self.image:
            for value in item.model_dump().values():
                if not isinstance(value, str):
                    continue
                if any(len(key) >= 8 and key in value for key in secrets):
                    raise AppError(422, "key_in_field", "请只在 API Key 输入框填写密钥")

    def resolve(self, saved: "Providers", removed: set[UUID]):
        result = {}
        seen = set()
        before = {p.id for p in saved.llm + saved.image}
        for kind in ("llm", "image"):
            old = getattr(saved, kind)
            existing = {p.id: p for p in old}
            names = set()
            resolved = []
            for i, item in enumerate(getattr(self, kind)):
                if item.id in seen or item.id in before and item.id not in existing:
                    raise AppError(422, "provider_id", "供应商编号重复或服务类型不匹配")
                if item.name.casefold() in names:
                    raise AppError(422, "provider_name", "同类供应商名称不可重复")
                names.add(item.name.casefold())
                seen.add(item.id)
                if kind == "llm" and item.price_currency == "TOK":
                    raise AppError(422, "price_currency", "使用 TOK 时请留空计价币种")
                switching = i == 0 and (item.id != old[0].id or item.enabled and not old[0].enabled)
                resolved.append(item.resolve(existing.get(item.id), switching=switching))
            result[kind] = resolved
        if before - seen != removed:
            raise AppError(422, "provider_removed", "请明确确认删除的供应商后再保存")
        updated = self.model_copy(update=result)
        try:
            _ = updated.options
        except ValueError:
            raise AppError(422, "pricing", "默认金额预算需设置同币种的输入和输出单价") from None
        return updated
