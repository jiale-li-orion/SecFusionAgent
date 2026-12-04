"""Read all recorded provider attempts on the configured database, including system-only work."""

import argparse
import asyncio
import json
from datetime import UTC, datetime
from typing import cast

from apps.application.queries.observatory import WINDOW_HOURS, model_usage_by_purpose, window_start
from apps.application.views.observatory import ObservationWindow
from packages.shared.db import create_engine, create_session_factory


async def report(window: ObservationWindow) -> None:
    end = datetime.now(UTC)
    start = window_start(window, end)
    engine = create_engine()
    try:
        async with create_session_factory(engine)() as session:
            rows = await model_usage_by_purpose(session, start=start, end=end, principal=None)
        print(
            json.dumps(
                {
                    "scope": "all_recorded_model_attempts",
                    "starts_at": start.isoformat(),
                    "ends_at": end.isoformat(),
                    "token_source": "provider_exact",
                    "money_source": "provider_cost_receipts_only",
                    "model_by_purpose": [row.model_dump() for row in rows],
                },
                ensure_ascii=False,
                indent=2,
            )
        )
    finally:
        await engine.dispose()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--window", choices=tuple(WINDOW_HOURS), default="24h")
    asyncio.run(report(cast(ObservationWindow, parser.parse_args().window)))
