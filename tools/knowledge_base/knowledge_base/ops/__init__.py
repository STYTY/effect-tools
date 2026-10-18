"""Backend operations, grouped by domain and registered through :mod:`~knowledge_base.ops.registry`.

Importing this package is also what *builds* the registry: each mixin module applies ``@op`` to
its methods at import time, so ``OPS``/``LIGHT_OPS``/``HEAVY_OPS`` are complete once this module
has finished importing. ``service.py`` imports it before it composes ``BackendService``, and
nothing else should read the registry directly.

The mixins carry no state of their own: they are mixed into ``BackendService``, which owns the
database and the embedder, so an operation reaches them as ``self.db`` exactly as it did when all
of this lived in one class. Splitting by domain is possible because the methods only ever shared
that instance state, never local variables.
"""

from knowledge_base.ops.agent import AgentOps
from knowledge_base.ops.analysis import AnalysisOps
from knowledge_base.ops.api import ApiOps
from knowledge_base.ops.browse import BrowseOps
from knowledge_base.ops.export import ExportOps
from knowledge_base.ops.library import LibraryOps
from knowledge_base.ops.maintenance import MaintenanceOps
from knowledge_base.ops.model import ModelOps
from knowledge_base.ops.optimization import OptimizationOps
from knowledge_base.ops.registry import HEAVY_OPS, LIGHT_OPS, OPS, Operation, Progress, op
from knowledge_base.ops.review import ReviewOps
from knowledge_base.ops.staging import StagingOps
from knowledge_base.ops.watch import WatchOps

__all__ = [
    "OPS",
    "HEAVY_OPS",
    "LIGHT_OPS",
    "AgentOps",
    "AnalysisOps",
    "ApiOps",
    "BrowseOps",
    "ExportOps",
    "LibraryOps",
    "MaintenanceOps",
    "ModelOps",
    "Operation",
    "OptimizationOps",
    "Progress",
    "ReviewOps",
    "StagingOps",
    "WatchOps",
    "op",
]
