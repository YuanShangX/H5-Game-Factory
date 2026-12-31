"""The frozen, executable game contract. No JavaScript or selector evaluation in plans."""

from math import isfinite
from typing import Annotated, Literal
from uuid import UUID

from pydantic import Field, model_validator

from app.ai.gateway import Record
from app.production.brief import Note

Key = Annotated[str, Field(pattern=r"^[a-z][a-z0-9_-]{0,39}$")]
Anchor = Annotated[str, Field(pattern=r"^[A-Za-z][A-Za-z0-9_-]{0,59}$")]
CORE = ("load", "play", "finish", "restart")


class Device(Record):
    name: Key
    width: int = Field(ge=280, le=2560)
    height: int = Field(ge=320, le=1600)
    touch: bool


DEVICES = (
    Device(name="phone", width=390, height=844, touch=True),
    Device(name="compact", width=320, height=568, touch=True),
    Device(name="desktop", width=1280, height=720, touch=False),
)


class Performance(Record):
    first_frame_ms: int = Field(ge=100, le=20000)
    p95_frame_ms: int = Field(ge=10, le=150)
    max_bytes: int = Field(ge=10240, le=100_000_000)


class AssetSpec(Record):
    key: Key
    method: Literal["draw", "image", "sfx", "reuse"]
    description: Note
    phase: Literal["prototype", "polish"]
    width: int = Field(ge=1, le=2048)
    height: int = Field(ge=1, le=2048)
    reference: str | None = Field(
        default=None, description="复用时填写素材库 UUID，其他方式为 null"
    )

    @model_validator(mode="after")
    def check_asset(self):
        from uuid import UUID

        if self.method == "reuse":
            if not self.reference:
                raise ValueError("复用需要指定素材编号")
            UUID(self.reference)
        elif self.reference:
            raise ValueError("只有复用可选择已有素材")
        if self.method in {"image", "draw"} and min(self.width, self.height) < 8:
            raise ValueError("图片的宽高至少为 8 像素")
        return self


class Action(Record):
    op: Literal["tap", "drag", "wait", "drag_tap"]
    target: Anchor
    path: list[Anchor] = Field(
        max_length=16,
        description="drag 依次经过真实的 DOM 元素 id，可重复同一组锚点表示多圈，最后一个是松手位置。drag_tap 首项是副指按钮，后面为主指路径。其余操作填 []。禁止占位符",
    )
    hold_ms: int = Field(ge=0, le=5000, description="移动或松手前按住的时长")
    duration_ms: int = Field(ge=0, le=120000, description="移动不超过 8 秒，等待最长 120 秒")

    @model_validator(mode="after")
    def validate_path(self):
        if (self.op in {"drag", "drag_tap"}) != bool(self.path):
            raise ValueError("只有拖拽需要非空路径")
        if self.op == "drag_tap" and len(self.path) < 2:
            raise ValueError("双指拖动的首项为第二指按钮，其后是主指经过的路径")
        if self.op != "wait" and self.duration_ms > 8000:
            raise ValueError("拖动时间不能超过 8 秒")
        if self.op in {"drag", "drag_tap", "wait"} and not self.duration_ms:
            raise ValueError("移动和等待应指定时长")
        return self


class Probe(Record):
    target: Anchor
    kind: Literal["visible", "hidden", "text", "contains", "number", "delta", "at_least", "changed"]
    value: str = Field(max_length=120, description="文本或数值字符串，无参数时填空字符串")

    @model_validator(mode="after")
    def validate_value(self):
        if self.kind in {"number", "delta", "at_least"} and not isfinite(float(self.value)):
            raise ValueError("比较数值必须有限")
        if self.kind in {"text", "contains"} and not self.value:
            raise ValueError("文本预期不能为空")
        return self


class Scenario(Record):
    key: Key
    initial: Note
    # A full round can require e.g. 20 throws and 20 separate flight waits.
    # The total duration is still bounded independently below.
    actions: list[Action] = Field(max_length=48)
    expected: Note
    checks: list[Probe] = Field(min_length=1, max_length=12)

    @model_validator(mode="after")
    def meaningful(self):
        if self.key in {"play", "restart"} and not any(a.op != "wait" for a in self.actions):
            raise ValueError("玩法和重开用例必须包含真实输入")
        if self.key == "play" and all(c.kind in {"visible", "hidden"} for c in self.checks):
            raise ValueError("核心玩法应核对实际数值或状态变化")
        if self.key == "finish" and not any(
            c.kind == "visible" and c.target == "restart" for c in self.checks
        ):
            raise ValueError("结算必须检查 restart 按钮可见")
        if self.key == "restart" and not any(
            c.kind in {"number", "text", "changed", "hidden"} for c in self.checks
        ):
            raise ValueError("重开需要核对状态已重置")
        if self.key == "restart" and not any(
            a.op == "tap" and a.target == "restart" for a in self.actions
        ):
            raise ValueError("必须实际点击重开按钮")
        if self.key in CORE and any(a.op == "drag_tap" for a in self.actions):
            raise ValueError("双指手势需作为独立触摸用例，不能替代鼠标主流程")
        if sum(a.hold_ms + a.duration_ms for a in self.actions) > 180000:
            raise ValueError("单个场景的动作时间过长")
        return self


class Attraction(Record):
    """Observables for a 3D attraction and release mechanic. No scripting or state setters."""

    seed: int = Field(ge=1, le=2147483647)
    actor: Anchor = Field(description="可拖拽的引力中心锚点")
    bodies: list[Anchor] = Field(
        min_length=2,
        max_length=12,
        description="单独跟踪的初始物体，吞噬或喷出后仍保留 DOM 定位信息",
    )
    camera: Anchor = Field(description="真实切换视角按钮")
    mass: Anchor
    speed: Anchor
    absorbed: Anchor = Field(description="累计吞噬物体计数")
    launched: Anchor = Field(description="累计实际喷出物体数")
    position_tolerance: float = Field(
        ge=0, le=0.25, description="同轨迹比较的三维位置绝对误差上限，按世界单位计"
    )
    speed_tolerance: float = Field(ge=0, le=0.25)
    particles: bool = Field(description="是否要求每次吞噬发生短时粒子效果")
    lifetime_ms: int = Field(ge=150, le=1500, description="粒子寿命上限，关闭效果时也填写")

    @model_validator(mode="after")
    def unique_anchors(self):
        names = [
            self.actor,
            *self.bodies,
            self.camera,
            self.mass,
            self.speed,
            self.absorbed,
            self.launched,
        ]
        if len(set(names)) != len(names):
            raise ValueError("物体、相机及读数需要不同的 DOM 标识")
        return self


class Blueprint(Record):
    title: str = Field(min_length=1, max_length=64)
    engine: Literal["canvas2d", "three"]
    concept: Note
    controls: Note
    rules: list[Note] = Field(min_length=2, max_length=20)
    feedback: Note
    art: Note
    round_end: Note
    assets: list[AssetSpec] = Field(max_length=24)
    performance: Performance
    scenarios: list[Scenario] = Field(min_length=4, max_length=16)
    attraction: Attraction | None = Field(
        default=None, description="只在 three 引力吞噬并喷射的玩法中指定，其他游戏填 null"
    )

    @model_validator(mode="after")
    def validate_keys(self):
        # Existing snapshots remain readable, including old invalid proposals that
        # must be opened in order to correct them. All new designs enter as Blueprint.
        if type(self) is Blueprint:
            for scene in self.scenarios:
                anchors = (
                    [a.target for a in scene.actions]
                    + [p for a in scene.actions for p in a.path]
                    + [c.target for c in scene.checks]
                )
                if any(
                    "placeholder" in name.casefold() or name.casefold() in {"todo", "tbd"}
                    for name in anchors
                ):
                    raise ValueError(
                        f"用例 {scene.key} 不得使用占位名称，请用实际界面锚点完整描述操作和检查"
                    )
        for items in (self.scenarios, self.assets):
            if len({v.key for v in items}) != len(items):
                raise ValueError("素材和用例各自的标识必须唯一")
        if tuple(s.key for s in self.scenarios[:4]) != CORE:
            raise ValueError("按顺序声明 load、play、finish、restart 一局用例")
        if any("__" in c.key for c in self.scenarios):
            raise ValueError("用例标识中双下划线保留给设备组合")
        if any(c.key in {"motion", "baseline", "report"} for c in self.scenarios):
            raise ValueError("用例名称与平台验收记录重名")
        if self.attraction:
            observed = self.attraction
            moves = self.scenarios[1].actions
            if (
                self.engine != "three"
                or any(a.op not in {"tap", "wait"} for a in self.scenarios[0].actions)
                or len(moves) != 1
                or moves[0].op != "drag"
                or moves[0].target != observed.actor
            ):
                raise ValueError("三维吞噬的 play 必须是一次以引力中心为目标的连续拖拽并松手")
            if not any(
                a.op == "tap" and a.target == observed.camera
                for scene in self.scenarios[4:]
                for a in scene.actions
            ):
                raise ValueError("需要独立的切换视角用例")
        return self


class FrozenPlan(Blueprint):
    schema_version: Literal[1]
    motion_base: UUID | None = None
    devices: list[Device] = Field(min_length=2, max_length=6)
    constraints: list[str]

    @model_validator(mode="after")
    def require_motion_controls(self):
        if self.motion_base and not self.attraction:
            raise ValueError("轨迹基线需要已声明的三维交互参数")
        if self.attraction and all(device.touch for device in self.devices):
            raise ValueError("固定轨迹重放需要一个鼠标设备")
        return self

    def for_device(self, device: Device):
        return [
            s for s in self.scenarios if device.touch or all(a.op != "drag_tap" for a in s.actions)
        ]

    def cases(self):
        for i, device in enumerate(self.devices):
            for scenario in self.for_device(device):
                key = scenario.key if i == 0 else f"{scenario.key}__{device.name}"
                yield key, {"device": device.model_dump(), **scenario.model_dump()}
