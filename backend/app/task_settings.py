"""Keep the selected configuration for an entire task, including recovery and late receipts."""

from uuid import UUID

from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from app.config import Settings
from app.db.models import Operation, Run, Task, TaskSettings
from app.db.operations import TERMINAL
from app.db.tasks import FINAL
from app.errors import AppError
from app.harness.files import fingerprint
from app.providers import Providers


def pin(db: Session, task_id: UUID, providers: Providers) -> None:
    # No database URL, storage path or inactive credential belongs in a task snapshot.
    sealed = providers.selected().seal(f"task/{task_id}")
    db.add(TaskSettings(task_id=task_id, protected=sealed))


def for_task(db: Session, base: Settings, task_id: UUID) -> Settings:
    protected = db.scalar(select(TaskSettings.protected).where(TaskSettings.task_id == task_id))
    if protected is None:
        # Pre-upgrade operations and directly constructed step contexts use the bootstrap
        # settings, never an unrelated supplier selected since the original operation.
        return base
    return Providers.open(protected, f"task/{task_id}").settings(base)


def _pending():
    return (
        select(Operation.id)
        .where(Operation.task_id == Task.id, Operation.status.not_in(TERMINAL))
        .exists()
    )


def rebind(db: Session, task: Task, providers: Providers) -> None:
    """Only on a reviewed retry. Never redirect an outstanding operation to another key."""
    if task.status != "needs_review" or task.resume_data.get("gate_thread"):
        raise AppError(409, "settings_locked", "只有待复核且没有未完成确认的任务可以更换配置")
    if db.scalar(select(Task.id).where(Task.id == task.id, _pending())):
        raise AppError(409, "settings_pending", "仍有待核对的原操作，不能更换配置")
    # Partial success within the current step is replayed by provider + input hash. A
    # key rotation at that endpoint can be safe, changing that provider would break replay.
    text, image = providers.llm[0], providers.image[0]
    compatible = set()
    if text.enabled:
        for name in (text.llm_model, text.llm_vision_model):
            compatible.add(f"chat:{fingerprint(text.base_url)[:16]}:{name}")
    if image.enabled:
        compatible.add(f"images:{fingerprint(image.base_url)[:16]}:{image.image_model}")
    successful = select(Operation.provider).where(
        Operation.task_id == task.id,
        Operation.req_no == task.req_no,
        Operation.step_no == task.step_no,
        Operation.status == "succeeded",
    )
    if any(
        p.startswith(("chat:", "images:")) and p not in compatible for p in db.scalars(successful)
    ):
        raise AppError(
            409, "settings_replay", "当前步骤已有成功调用，请保留对应的原服务地址和模型再重试"
        )
    current = db.get(TaskSettings, task.id)
    if current is None:
        pin(db, task.id, providers)
    else:
        current.protected = providers.selected().seal(f"task/{task.id}")


def pin_legacy(db: Session, original: Providers) -> None:
    """Before the first edit, keep old jobs and outstanding receipts on the bootstrap profile."""
    started = select(Run.id).where(Run.task_id == Task.id).exists()
    ids = db.scalars(
        select(Task.id).where(
            ~select(TaskSettings.task_id).where(TaskSettings.task_id == Task.id).exists(),
            (started & Task.status.not_in(FINAL)) | _pending(),
        )
    )
    for key in ids:
        pin(db, key, original)


def retire(db: Session) -> None:
    """A finished task may still need an old key for an unresolved external operation."""
    closed = select(Task.id).where(Task.status.in_(FINAL), ~_pending())
    db.execute(
        delete(TaskSettings)
        .where(TaskSettings.task_id.in_(closed))
        .execution_options(synchronize_session=False)
    )
