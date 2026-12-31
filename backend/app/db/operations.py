"""Reserve before calling a provider and reconcile even when the original run has expired."""

from dataclasses import dataclass
from decimal import Decimal
from typing import Any
from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from .models import Batch, Operation, Run, Task
from .tasks import Claim, _event

TERMINAL = {"succeeded", "failed", "cancelled"}


def requires_receipt():
    """Use with the original run joined. Active requests still belong to that run."""
    return Operation.status.not_in(TERMINAL) & (Run.status != "running")


class BudgetExceeded(ValueError):
    """The caller can put this one task on hold and continue other work."""


@dataclass(frozen=True)
class Reservation:
    operation_id: UUID
    status: str
    created: bool


def _check_amount(amount: Decimal) -> None:
    if (
        not amount.is_finite()
        or not 0 <= amount < 10**12
        or amount != amount.quantize(Decimal("0.000001"))
    ):
        raise ValueError("金额必须为非负数，最多 12 位整数和 6 位小数")


def _lock_budget(session: Session, task_id: UUID) -> tuple[Batch, Task]:
    # Both reservations and settlements acquire locks in the same order.
    batch = session.scalar(
        select(Batch)
        .join(Task, Task.batch_id == Batch.id)
        .where(Task.id == task_id)
        .with_for_update(of=Batch)
        .execution_options(populate_existing=True)
    )
    task = session.get(Task, task_id, with_for_update=True, populate_existing=True)
    if batch is None or task is None or task.batch_id != batch.id:
        raise ValueError("任务或批次无效")
    return batch, task


def batch_usage(session: Session, batch_id: UUID) -> tuple[Decimal, Decimal]:
    spent, held = session.execute(
        select(
            func.coalesce(func.sum(Operation.actual_cost), 0),
            func.coalesce(func.sum(Operation.reserved_cost), 0),
        )
        .join(Task, Task.id == Operation.task_id)
        .where(Task.batch_id == batch_id)
    ).one()
    return spent, held


def failed_actions(session: Session, task: Task) -> dict[str, UUID]:
    """Find failures that have not been superseded by an authorized replacement."""
    replaced = task.resume_data.get("replacement_keys", {})
    failures = session.execute(
        select(Operation.op_key, Operation.id).where(
            Operation.task_id == task.id,
            Operation.req_no == task.req_no,
            Operation.step_no == task.step_no,
            Operation.status.in_(("failed", "cancelled")),
        )
    )
    latest = {}
    # A successfully billed but unusable design remains a successful payment.
    # Only the server-side asset validator may nominate it for replacement.
    invalid = task.resume_data.get("invalid_action")
    if invalid and task.stage == "assets" and invalid.startswith("model:asset:"):
        operation_id = session.scalar(
            select(Operation.id).where(
                Operation.task_id == task.id,
                Operation.req_no == task.req_no,
                Operation.step_no == task.step_no,
                Operation.op_key == replaced.get(invalid, invalid),
                Operation.status == "succeeded",
            )
        )
        if operation_id:
            latest[invalid] = operation_id
    for name, op_id in failures:
        original = name.split(":retry:", 1)[0]
        if replaced.get(original, original) == name:
            latest[original] = op_id
    return latest


def replace_failed(saved: dict, failures: dict[str, UUID]) -> dict:
    # Changing only the failed action keeps successful calls in the same step reusable.
    replacements = {
        **saved.get("replacement_keys", {}),
        **{k: f"{k}:retry:{v}" for k, v in failures.items()},
    }
    return {**saved, "replacement_keys": replacements}


def reserve_operation(
    session: Session,
    claim: Claim,
    *,
    op_key: str,
    provider: str,
    input_hash: str,
    amount: Decimal,
) -> Reservation:
    """Only a newly committed reservation authorizes a first external request."""
    _check_amount(amount)
    if not op_key.strip() or not provider.strip():
        raise ValueError("业务动作和服务商不能为空")
    batch, task = _lock_budget(session, claim.task_id)
    if (
        task.status != "running"
        or task.active_run_id != claim.run_id
        or task.req_no != claim.req_no
        or task.step_no != claim.step_no
        or task.lease_until is None
        or task.lease_until <= session.scalar(select(func.clock_timestamp()))
    ):
        raise ValueError("执行已失效")
    prior = session.scalar(
        select(Operation)
        .where(
            Operation.task_id == task.id,
            Operation.req_no == claim.req_no,
            Operation.step_no == claim.step_no,
            Operation.op_key == op_key,
        )
        .execution_options(populate_existing=True)
    )
    if prior is not None:
        if prior.provider != provider or prior.input_hash != input_hash:
            raise ValueError("已有调用的服务商或输入摘要不匹配")
        return Reservation(prior.id, prior.status, False)
    if batch.budget is not None and amount:
        spent, held = batch_usage(session, batch.id)
        if spent + held + amount > batch.budget:
            raise BudgetExceeded(
                f"批次剩余 {batch.budget - spent - held} {batch.currency}，本次需预留 {amount} {batch.currency}"
            )
    operation = Operation(
        task_id=task.id,
        req_no=claim.req_no,
        step_no=claim.step_no,
        first_run_id=claim.run_id,
        op_key=op_key,
        input_hash=input_hash,
        provider=provider,
        status="reserved",
        reserved_cost=amount,
    )
    session.add(operation)
    session.flush()
    _event(session, task, "operation.reserved", run_id=claim.run_id, operation_id=str(operation.id))
    session.flush()
    return Reservation(operation.id, operation.status, True)


def lock_operation(session: Session, operation_id: UUID) -> tuple[Batch, Task, Operation]:
    task_id = session.scalar(select(Operation.task_id).where(Operation.id == operation_id))
    if task_id is None:
        raise ValueError("调用不存在")
    batch, task = _lock_budget(session, task_id)
    op = session.get(Operation, operation_id, with_for_update=True, populate_existing=True)
    return batch, task, op


def record_operation(
    session: Session,
    operation_id: UUID,
    *,
    status: str,
    external_id: str | None = None,
    actual_cost: Decimal | None = None,
    result: dict[str, Any] | None = None,
    claim: Claim | None = None,
) -> bool:
    """Record a provider response without advancing the workflow. False denotes a replay."""
    if status not in TERMINAL | {"submitted", "unknown"}:
        raise ValueError("无效的调用状态")
    if (status in TERMINAL) != (actual_cost is not None):
        raise ValueError("仅终态回执需要填写实际费用")
    if actual_cost is not None:
        _check_amount(actual_cost)
    _, task, op = lock_operation(session, operation_id)
    if claim is not None and (
        status != "submitted"
        or op.status != "reserved"
        or task.id != claim.task_id
        or task.status != "running"
        or task.active_run_id != claim.run_id
        or claim.run_id != op.first_run_id
        or (task.req_no, task.step_no) != (claim.req_no, claim.step_no)
        or task.lease_until <= session.scalar(select(func.clock_timestamp()))
    ):
        raise ValueError("提交前执行权已失效")
    if status == "submitted" and op.status == "unknown":
        raise ValueError("结果未知的请求不能重新提交")
    if status == "unknown" and result and op.result:
        # Retain the original pricing and media contract for later reconciliation.
        result = {**op.result, **result}
    if op.external_id and external_id and op.external_id != external_id:
        raise ValueError("外部请求编号不匹配")
    if op.status in TERMINAL:
        if (
            op.status != status
            or op.actual_cost != actual_cost
            or (result is not None and result != op.result)
        ):
            raise ValueError("回执与已结算的记录冲突")
        return False
    if (
        op.status == status
        and (not external_id or op.external_id == external_id)
        and (result is None or op.result == result)
    ):
        return False
    op.status = status
    op.external_id = external_id or op.external_id
    if result is not None:
        op.result = result
    if status in TERMINAL:
        op.reserved_cost = Decimal(0)
        op.actual_cost = actual_cost
    op.updated_at = func.clock_timestamp()
    _event(
        session,
        task,
        f"operation.{status}",
        run_id=op.first_run_id,
        operation_id=str(op.id),
        operation_req_no=op.req_no,
        operation_step_no=op.step_no,
    )
    session.flush()
    return True
