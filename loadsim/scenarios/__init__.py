from .base import Param, Scenario
from .connection_storm import ConnectionStorm
from .cpu_spike import CpuSpike
from .lock_contention import LockContention
from .long_transaction import LongTransaction
from .storage_growth import StorageGrowth

from ..ddb.scenarios import DDB_SCENARIOS  # noqa: E402  (DynamoDB scenarios build on .base)

SCENARIOS: dict[str, type[Scenario]] = {
    s.name: s for s in (CpuSpike, StorageGrowth, ConnectionStorm, LongTransaction, LockContention, *DDB_SCENARIOS)
}

__all__ = ["SCENARIOS", "Scenario", "Param"]
