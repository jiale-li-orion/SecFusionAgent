"""Read-only runtime coordinates exposed to domain orchestration.

Return values, never ORM rows; mutation remains with budget/model owners.
"""

from datetime import datetime
from decimal import Decimal

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from packages.runtime.budget import BudgetExceeded as BudgetExceeded
from packages.runtime.budget import BudgetGovernor
from packages.runtime.model.storage import ModelRequestModel
from packages.runtime.storage.models import BudgetAccountModel, ExecutionRunModel
from packages.task_runtime.contracts.execution import ExecutionEnvelope


async def budget_limits(session: AsyncSession, account_id: str) -> dict[str, str] | None:
    account = await session.get(BudgetAccountModel, account_id)
    return dict(account.limits) if account is not None else None


async def remaining_model_tokens(session: AsyncSession, account_id: str) -> Decimal | None:
    """A legacy account without a token dimension has no reservation coordinate."""
    snapshot = await BudgetGovernor().snapshot(session, account_id)
    return snapshot.remaining.get("model_tokens")


async def execution_deadline(session: AsyncSession, execution_id: str) -> datetime | None:
    execution = await session.get(ExecutionRunModel, execution_id)
    return (
        ExecutionEnvelope.model_validate(execution.envelope_json).deadline_at if execution else None
    )


async def model_request_count(session: AsyncSession, *, task_run_id: str, purpose: str) -> int:
    return int(
        await session.scalar(
            select(func.count(ModelRequestModel.model_request_id)).where(
                ModelRequestModel.task_run_id == task_run_id,
                ModelRequestModel.purpose == purpose,
            )
        )
        or 0
    )
