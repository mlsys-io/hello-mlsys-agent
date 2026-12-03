"""Optional analytical alpha-beta coefficients keyed by primitive and world size."""
from .schema import InfraSpec, SimulationError


def coefficients(infra: InfraSpec, primitive: str, world_size: int) -> tuple[float, float]:
    if world_size <= 1:
        return infra.link_latency_us, infra.link_bandwidth_gbps
    if not infra.communication_costs:
        return infra.link_latency_us, infra.link_bandwidth_gbps
    for cost in infra.communication_costs:
        if cost.primitive == primitive and cost.world_size == world_size:
            return cost.latency_us, cost.bandwidth_gbps
    raise SimulationError("OUT_OF_COMMUNICATION_CALIBRATION_DOMAIN",
                          f"No {primitive} communication coefficients for world size {world_size}")
