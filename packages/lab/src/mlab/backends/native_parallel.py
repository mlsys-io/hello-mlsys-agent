"""Lab's W7900D profile and the v2 wire records. The simulator owns all experiment construction."""

from typing import Literal

from pydantic import Field, model_validator

from ..contracts import NativeStrategy
from ..contracts.simulator import EffectiveConfig, RunRequest, RunResponse
from ..core.io import require

PROFILE = "native-w7900d-v1"
SCHEMA = "mlab.simulator.v2"
CATALOG = "w7900d-main-world-size-v1"
EXPERIMENT_SHA256 = "sha256:0dec7cdb3dada53488a175b7a760ef17b6cc530cebcac038e5aa767082835f3b"
TASKS = {"9.2": ("open_loop", {"qwen3-4b"}), "9.3": ("dag", {"qwen3-4b", "qwen3-0.6b"})}
NOTICE = (
    "Single node with eight W7900D GPUs. Analytical simulation using the simulator's world-size "
    "communication fits. End-to-end performance is unverified. Task 9.3 extrapolates to Qwen3-0.6B. "
    "Choose exclusive GPUs in replica, pipeline stage, then tensor rank order. KV budget is per GPU."
)


class NativeRequest(RunRequest):
    schema_: Literal[SCHEMA] = Field(alias="schema")
    catalog_version: Literal[CATALOG]
    experiment_sha256: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")
    strategy: NativeStrategy

    @model_validator(mode="after")
    def native_limits(self):
        devices = [d for node in self.infra.nodes for d in node.devices]
        if (
            len(self.infra.nodes) != 1
            or [d.id for d in devices] != [f"gpu{i}" for i in range(8)]
            or any(d.hardware != "w7900d" for d in devices)
        ):
            raise ValueError("Expected one node with W7900D devices gpu0 through gpu7")
        strategy = self.strategy
        if TASKS.get(self.task) != (
            self.workload.mode,
            {d.model for d in strategy.deployments},
        ):
            raise ValueError("Use the native task's workload mode and Qwen3 model pools")
        for d in strategy.deployments:
            if d.weight_precision != "BF16" or d.kv_precision != "BF16" or d.parallel.tp not in (1, 2, 4, 8):
                raise ValueError("Native simulation requires BF16 and TP in 1, 2, 4, 8")
        if (
            strategy.cache.get("prefix_cache")
            or strategy.speculative
            or strategy.scheduling.get("priority", "fifo") != "fifo"
            or strategy.scheduling.get("preemption", "none") != "none"
        ):
            raise ValueError("Unsupported native scheduling or cache option")
        if strategy.serving.kv_budget_gib is None:
            raise ValueError("Provide an explicit per-GPU KV budget in GiB")
        if not strategy.serving.continuous_batching and strategy.serving.max_concurrency != 1:
            raise ValueError("FIFO execution requires max_concurrency=1")
        return self


class NativeConfig(EffectiveConfig):
    strategy: NativeStrategy


class NativeResponse(RunResponse):
    schema_: Literal[SCHEMA] = Field(alias="schema")
    effective_config: NativeConfig


def check_catalog(catalog):
    """Pin this profile to the published experiment and require both axes before accepting drafts."""
    support = catalog.get("support")
    hardware = catalog.get("hardware")
    require(
        catalog.get("schema") == "mlsys.agent.catalog.v2"
        and catalog.get("protocol") == SCHEMA
        and catalog.get("catalog_version") == CATALOG
        and catalog.get("experiment_sha256") == EXPERIMENT_SHA256
        and isinstance(catalog.get("simulator_version"), str)
        and isinstance(support, dict)
        and support.get("tp_degrees") == [1, 2, 4, 8]
        and support.get("pp_degrees") == list(range(1, 9))
        and support.get("device_order") == ["replica", "pipeline_stage", "tensor_rank"]
        and isinstance(hardware, list)
        and len(hardware) == 1
        and isinstance(hardware[0], dict)
        and hardware[0].get("id") == "w7900d"
        and hardware[0].get("device_ids") == [f"gpu{i}" for i in range(8)],
        "E_BACKEND_UNAVAILABLE",
        f"{PROFILE} needs the matching W7900D experiment and TP/PP support at /v2/catalog",
        4,
    )
