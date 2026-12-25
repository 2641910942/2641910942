"""Bridge from the company gateway to the pinned 1214 router and model probe."""
import sys

from llm.deepseek1214 import MODEL
from llm.deepseek1214.sources import UP

sys.path.insert(0, str(UP / "deploy"))
import standalone_4x2_router as upstream
import tf500_dual_proxy as dp

__all__ = ["ModelProbe", "dp", "upstream"]


class ModelProbe(dp.BackendModeProbe):
    def _probe_models(self, port, auth_key=None):
        ok, name = super()._probe_models(port, auth_key)
        return ok and name == MODEL, name
