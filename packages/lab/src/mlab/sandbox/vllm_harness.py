"""Measure designs on a real GPU with vLLM. Standalone: it runs inside a `vllm/vllm-openai` container, where `mlab`
is not installed, so it uses only the standard library plus what that image ships (aiohttp, torch, vllm, huggingface_hub).

    measure({"spec": <mlab RunSpec>, "requests": [<workload rows>], "label": str}) -> <mlab.executor.v1 MeasurementRecord>
    measure_many([{"id", "spec", "requests"? | "trace"?, "label"?}, ...], requests, deadline_s=3300) -> {"results", "summary"}

The record is exactly what `mlab.executors.base.MeasurementRecord` validates: one observation per request, memory
peaks, a complete hardware/software identity and `source.kind == "measured"`, plus where the weights came from and how
long each phase took.

BATCHING. `measure_many` downloads (or finds in a read-only cache) each model revision once, starts one vLLM server per
distinct engine configuration, and replays each distinct workload on it once; designs that share both get the same
measurement under their own ids. A GPU session has a time limit, so a design is only started when the time left fits
its estimated startup and replay; the rest come back `not_measured`, never half-measured.

TRACES AND RESAMPLES. A design may name its workload as `"trace": {"text", "sha256", "resample"?}`, the exact JSONL
text of the trace file and its `sha256:<hex>`, instead of `requests` rows. The text is hashed here and refused unless it
matches, then parsed exactly as the simulator parses the same file (`mlab.backends.simulator_backend.request_bytes`), so
a measurement and a simulation that report the same `trace_sha256` replayed the same bytes. A resampled workload (a
fresh prompt mix that `mlab.core.workloads.write_resample` drew from the development trace, outside the sandbox) is a
trace with `"resample": {"seed", "variant"}`; at most MAX_RESAMPLES distinct ones per GPU session, so a session's GPU
time stays bounded. The record of a trace carries `trace_sha256` (and `resample_seed` / `resample_variant`).

ENERGY. Each replay also reports the GPU energy it used (`energy_fields`), from the best source the container has:
NVML's total-energy counter (`nvmlDeviceGetTotalEnergyConsumption`, mJ, Volta and newer) read every POWER_PERIOD_S,
else NVML's power reading (`nvmlDeviceGetPowerUsage`, mW) sampled every POWER_PERIOD_S and integrated, else
`nvidia-smi --query-gpu=power.draw` sampled the same way, else on AMD `amdsmi`'s socket power
(`amdsmi_get_power_info`, `amdsmi_power`) sampled the same way, else the amdgpu hwmon power (whole SoC on an APU)
sampled the same way, else nothing (`energy_source: "unavailable"` and no numbers: a missing energy is absent, never
0). The NVML bindings are nvidia-ml-py's `pynvml` or the copy vLLM vendors (`vllm.third_party.pynvml`); the ROCm
images ship `amdsmi` already, so nothing extra is installed for it. Before each replay the server, loaded and with
nothing running, is sampled for IDLE_S seconds (`power_w_idle`). The replay window runs from the first request's
release to the moment the last request finished, so `energy_j_per_req` is the whole card's energy over that window
divided by the requests replayed, idle draw included; `energy_j_per_req_net` subtracts the idle draw over the same
window.

AMD (ROCm). The counters come from `amdsmi` when it is installed, else the amdgpu sysfs files: the card's name, UUID
and driver (`amdsmi_get_gpu_asic_info`, `amdsmi_get_gpu_device_uuid`, `/sys/module/amdgpu/version`); memory in use
from `amdsmi_get_gpu_memory_usage` of the GTT pool on a unified-memory APU (the Radeon 8060S, where the working set
lives in GTT) or of VRAM on a discrete card, else the matching `mem_info_*_used` sysfs file. An AMD card that
answers neither costs no GPU time: `measure_many` marks its designs failed with the reason.

HONESTY RULE. A design is measured as designed or not at all. vLLM cannot reproduce some settings the exercises allow
(non-continuous batching beyond one request, a KV fraction, speculative decoding, multi-GPU placement); those raise
`Unsupported` naming the setting, so a student is never shown a measurement of something other than their choice.
"""
import asyncio
import functools
import glob
import hashlib
import itertools
import json
import math
import os
import platform
import re
import signal
import socket
import subprocess
import sys
import threading
import time
import zlib

MODELS = {"llm-0.6b": "Qwen/Qwen3-0.6B", "llm-1.7b": "Qwen/Qwen3-1.7B", "llm-4b": "Qwen/Qwen3-4B",
          "qwen3-0.6b": "Qwen/Qwen3-0.6B", "qwen3-1.7b": "Qwen/Qwen3-1.7B", "qwen3-4b": "Qwen/Qwen3-4B"}
# Model revisions are pinned (Hugging Face commit hashes): "Qwen/Qwen3-1.7B" moves, a measurement must not.
REVISIONS = {"Qwen/Qwen3-0.6B": "c1899de289a04d12100db370d81485cdf75e47ca",
             "Qwen/Qwen3-1.7B": "70d244cc86ccca08cf5af4e1e306ecf908b1ad5e",
             "Qwen/Qwen3-4B": "1cfa9a7208912126459214e8b04321603b3df60c"}
STARTUP_TIMEOUT_S = 900
RUN_TIMEOUT_S = 600
DEADLINE_S = 3300  # a GPU session is killed at 3600 s; stop starting servers early enough to report what was measured
OUT_OF_TIME = "out of time in this GPU session"
RO_CACHE_ENV, RO_CACHE_DEFAULT = "MLAB_HF_RO_CACHE", "/cache/hf"  # a read-only Hugging Face hub cache, if mounted
OFFLINE_ENV = {"HF_HUB_OFFLINE": "1", "TRANSFORMERS_OFFLINE": "1"}  # served from the cache: no network at all
VOCAB_LOW, VOCAB_HIGH = 1000, 100000  # token ids that exist in every Qwen3 tokenizer
MAX_RESAMPLES = 2  # distinct resampled workloads per GPU session: each one is another replay on the card
SHA256_RE = re.compile(r"^sha256:[0-9a-f]{64}$")
POWER_PERIOD_S = 0.1  # energy counter / power sampling period during a GPU session
IDLE_S = 5.0  # idle baseline before each replay: the server loaded, nothing running
ENERGY_SOURCES = ("nvml_counter", "nvml_power", "nvidia_smi", "amdsmi_power", "rocm_hwmon", "unavailable")  # best first
NVML_MODULES = ("pynvml", "vllm.third_party.pynvml")  # nvidia-ml-py, else the copy vLLM vendors
AMD_SYSFS_DRM = "/sys/class/drm"  # the amdgpu sysfs root (power and memory files), also read at an AMD card


class Unsupported(Exception):
    """The design uses a setting the sandbox cannot reproduce faithfully."""


UNIFIED_MAX_SHARE = 0.5


def plan(spec):
    """The vLLM engine arguments for a design, or Unsupported naming what cannot be reproduced."""
    strategy = spec["strategy"]
    deployments = strategy["deployments"]
    serving = strategy.get("serving") or {}
    if len(deployments) != 1:
        raise Unsupported("the sandbox serves one deployment on one GPU; this design has %d" % len(deployments))
    deployment = deployments[0]
    parallel = deployment.get("parallel") or {}
    if deployment.get("replicas", 1) != 1 or parallel.get("degree", 1) != 1 or "tp" in parallel or "pp" in parallel:
        raise Unsupported("the sandbox has one GPU per run: replicas and parallelism are not available")
    if deployment["weight_precision"] != "BF16" or deployment.get("kv_precision", "BF16") != "BF16":
        raise Unsupported("only BF16 weights and KV cache are available")
    model = MODELS.get(deployment["model"])
    if model is None:
        raise Unsupported("no model is published for %r" % deployment["model"])
    concurrency = int(serving.get("max_concurrency", 1))
    if not serving.get("continuous_batching", False) and concurrency > 1:
        raise Unsupported("vLLM always batches continuously; a design that turns it off with concurrency above 1 "
                          "cannot be measured")
    if serving.get("kv_fraction") is not None:
        raise Unsupported("a KV-cache fraction is not a vLLM setting; use the memory utilization or a KV budget")
    if strategy.get("speculative"):
        raise Unsupported("speculative decoding is not available in the sandbox")
    # A GB10 (arm64, unified memory) shares one memory with its host: vLLM's share is of the WHOLE box, and a kernel OOM
    # there panics it (2026-12-13, gx10-548e). So on arm64 the server may take at most UNIFIED_MAX_SHARE, and a design
    # that leaves the share at vLLM's 0.8 default is refused too (2026-12-15). 0.5 is the task decision space's floor
    # (serving.gpu_memory_utilization 0.5-0.95), so it is the one share a GB10 runs: ~60 of 121 GB, one design per box.
    share = float(serving.get("gpu_memory_utilization", 0.8))
    if platform.machine() in ("aarch64", "arm64") and share > UNIFIED_MAX_SHARE:
        raise Unsupported("on a unified-memory GPU (GB10) the server may use at most %g of the box's memory, so it "
                          "never starves the host; this design asks %g" % (UNIFIED_MAX_SHARE, share))
    context = int(deployment["context_tokens"])
    chunk = serving.get("chunked_prefill_tokens")
    args = ["--dtype", "bfloat16", "--max-model-len", str(context),
            "--gpu-memory-utilization", str(serving.get("gpu_memory_utilization", 0.8)),
            "--max-num-seqs", str(concurrency), "--seed", "0",
            # a per-step token budget of the whole context is, in effect, unchunked prefill
            "--max-num-batched-tokens", str(int(chunk) if chunk else max(context, 2048)),
            "--enable-prefix-caching" if (strategy.get("cache") or {}).get("prefix_cache") else "--no-enable-prefix-caching"]
    if chunk:
        args.append("--enable-chunked-prefill")
    if serving.get("kv_budget_gib") is not None:
        args += ["--kv-cache-memory-bytes", str(int(float(serving["kv_budget_gib"]) * 1024 ** 3))]
    return {"model": model, "args": args, "context": context, "revision": REVISIONS[model]}


def smi(*fields):
    """nvidia-smi --query-gpu=<fields> for the first card, or [] when there is no nvidia-smi (an AMD host) or it has
    no GPU to name."""
    try:
        out = subprocess.run(["nvidia-smi", "--query-gpu=" + ",".join(fields), "--format=csv,noheader,nounits"],
                             capture_output=True, text=True, timeout=30).stdout.strip().splitlines()
    except (OSError, subprocess.SubprocessError):
        return []
    return [part.strip() for part in out[0].split(",")] if out else []


# --- AMD (ROCm) readers -------------------------------------------------------------------------------------------

def _import_amdsmi():
    import importlib
    try:
        return importlib.import_module("amdsmi")
    except Exception:  # noqa: BLE001 - ImportError, or a broken install: no amdsmi
        return None


@functools.cache
def amdsmi_module():
    """The amdsmi Python bindings a ROCm image ships (imported but not initialised), or None. The ROCm wheels put
    amdsmi under <site-packages>/_rocm_sdk_core/share/amd_smi and name that directory in PYTHONPATH; find it anyway
    when PYTHONPATH was replaced."""
    found = _import_amdsmi()
    if found is not None:
        return found
    for base in list(sys.path):
        for folder in sorted(glob.glob(os.path.join(base, "_rocm_sdk*", "share", "amd_smi"))):
            if folder not in sys.path and os.path.isdir(os.path.join(folder, "amdsmi")):
                sys.path.append(folder)
                found = _import_amdsmi()
                if found is not None:
                    return found
    return None


class _Handles:
    """amdsmi's GPU processor handles, initialised once per process: the memory sampler reads every 0.5 s."""

    def __init__(self):
        self.amdsmi = amdsmi_module()
        self.handles = None
        if self.amdsmi is not None:
            try:
                self.amdsmi.amdsmi_init()
                self.handles = list(self.amdsmi.amdsmi_get_processor_handles()) or None
            except Exception:  # noqa: BLE001 - no driver, no device: no amdsmi
                self.handles = None

    def first(self):
        return self.handles[0] if self.handles else None


@functools.cache
def amd_handles():
    """The process's amdsmi handle reader: `first()` is the first GPU's handle after amdsmi_init, or None (no
    driver, no device), `amdsmi` the module."""
    return _Handles()



def amd_gpu():
    """(name, uuid, driver) of the first AMD GPU, or [] when there is none. The driver is the kernel's amdgpu
    version (`/sys/module/amdgpu/version`), or `rocm-<hip>` from torch when that file cannot be read."""
    reading = amd_handles()
    handle = reading.first()
    if handle is None:
        return []
    amdsmi = reading.amdsmi
    try:
        info = amdsmi.amdsmi_get_gpu_asic_info(handle)
        name = str(info.get("market_name") or "unknown")
        uuid = str(amdsmi.amdsmi_get_gpu_device_uuid(handle) or "unknown")
    except Exception:  # noqa: BLE001 - an API without these calls: unknown identity, still a GPU
        name, uuid = "unknown", "unknown"
    try:
        with open("/sys/module/amdgpu/version") as version_file:
            driver = version_file.read().strip()
    except OSError:
        try:
            import torch
            driver = "rocm-" + (torch.version.hip or "unknown")
        except Exception:  # noqa: BLE001
            driver = "unknown"
    return [name, uuid, driver]


def amd_is_unified(amdsmi=None, handle=None):
    """True when the AMD GPU is an integrated APU sharing the box's memory with the host (gfx1151 / Radeon 8060S):
    its GTT pool is larger than its VRAM carve-out. amdsmi's totals when a handle is given, else the sysfs files."""
    if amdsmi is not None and handle is not None:
        try:
            vram = int(amdsmi.amdsmi_get_gpu_memory_total(handle, amdsmi.AmdSmiMemoryType.VRAM))
            gtt = int(amdsmi.amdsmi_get_gpu_memory_total(handle, amdsmi.AmdSmiMemoryType.GTT))
            return gtt > vram
        except Exception:  # noqa: BLE001 - fall back to sysfs
            pass
    for card in sorted(glob.glob(AMD_SYSFS_DRM + "/card*")):
        try:
            with open(os.path.join(card, "device", "mem_info_vram_total")) as a, \
                    open(os.path.join(card, "device", "mem_info_gtt_total")) as b:
                return int(b.read().strip()) > int(a.read().strip())
        except (OSError, ValueError):
            continue
    return False


def amd_memory_used_mib():
    """GPU memory in use (MiB) on an AMD card: amdsmi's GTT pool on a unified-memory APU (where the working set
    lives) or VRAM on a discrete card, else the matching amdgpu sysfs file. None when nothing answers."""
    reading = amd_handles()
    handle = reading.first()
    if handle is not None:
        amdsmi = reading.amdsmi
        try:
            kind = "GTT" if amd_is_unified(amdsmi, handle) else "VRAM"
            used = amdsmi.amdsmi_get_gpu_memory_usage(handle, getattr(amdsmi.AmdSmiMemoryType, kind))
            if used is not None and int(used) >= 0:
                return int(used) / 1048576
        except Exception:  # noqa: BLE001 - fall back to sysfs
            pass
    file = "mem_info_gtt_used" if amd_is_unified() else "mem_info_vram_used"
    for card in sorted(glob.glob(AMD_SYSFS_DRM + "/card*")):
        try:
            with open(os.path.join(card, "device", file)) as handle:
                return int(handle.read().strip()) / 1048576
        except (OSError, ValueError):
            continue
    return None


def amd_hwmon_power_w():
    """The AMD card's hwmon power in watts (the whole SoC on an APU, CPU included), or None when no file answers."""
    for hwmon in sorted(glob.glob(AMD_SYSFS_DRM + "/card*/device/hwmon/hwmon*")):
        for name in ("power1_average", "power1_input"):
            try:
                with open(os.path.join(hwmon, name)) as handle:
                    return int(handle.read().strip()) / 1_000_000  # uW -> W
            except (OSError, ValueError):
                continue
    return None


def gpu_memory_used_mib():
    """GPU memory in use (MiB): the NVIDIA card via nvidia-smi, else the AMD card via amdsmi / sysfs."""
    used = smi("memory.used")
    if used:
        return float(used[0])
    amd = amd_memory_used_mib()
    if amd is None:
        raise OSError("no NVIDIA or AMD GPU memory reading")
    return amd


def gpu_identity():
    """(name, uuid, driver) of the GPU nvidia-smi names, else the first AMD GPU, else ("unknown", "unknown",
    "unknown"): the record's identity and the one `energy_reader` looks the card up by."""
    smi_gpu = (smi("name", "uuid", "driver_version") + ["unknown"] * 3)[:3]
    if smi_gpu[0] != "unknown":
        return tuple(smi_gpu)
    return tuple((amd_gpu() + ["unknown"] * 3)[:3])


class MemorySampler(threading.Thread):
    """Peak GPU memory in use (MiB), sampled while the server runs. `take_peak` closes one window and opens the next,
    so two workloads served by the same server each get their own peak."""

    def __init__(self):
        super().__init__(daemon=True)
        self.peak_mib, self.stop, self.lock = 0.0, threading.Event(), threading.Lock()

    def run(self):
        while not self.stop.is_set():
            try:
                used = gpu_memory_used_mib()
                with self.lock:
                    self.peak_mib = max(self.peak_mib, used)
            except (ValueError, IndexError, OSError, subprocess.SubprocessError):
                pass
            self.stop.wait(0.5)

    def take_peak(self):
        with self.lock:
            peak, self.peak_mib = self.peak_mib, 0.0
        return peak


# --- energy --------------------------------------------------------------------------------------------------------

def nvml_module():
    """The NVML Python bindings this image ships (see NVML_MODULES), imported but not initialised, or None."""
    import importlib
    found = None
    for name in NVML_MODULES:
        try:
            found = importlib.import_module(name)
        except Exception:  # noqa: BLE001 - ImportError, or a broken install: try the next one
            found = None
        if found is not None:
            break
    return found


def energy_reader(uuid=None, nvml=None):
    """(source, read) for the GPU with this uuid (else the first one visible): `read()` returns the cumulative energy
    in joules for `nvml_counter`, the power in watts for `nvml_power` / `nvidia_smi`, and None when a reading fails.
    The first source that answers wins; ("unavailable", None) when none does."""
    nvml = nvml_module() if nvml is None else nvml
    handle = None
    if nvml is not None:
        try:
            nvml.nvmlInit()
            if uuid and uuid != "unknown":
                try:
                    handle = nvml.nvmlDeviceGetHandleByUUID(uuid)
                except Exception:  # noqa: BLE001 - NVMLError: fall back to the first visible GPU
                    handle = None
            if handle is None:
                handle = nvml.nvmlDeviceGetHandleByIndex(0)
        except Exception:  # noqa: BLE001 - no driver, no device: no NVML
            handle = None
    if handle is not None:
        for source, name in (("nvml_counter", "nvmlDeviceGetTotalEnergyConsumption"),
                             ("nvml_power", "nvmlDeviceGetPowerUsage")):
            call = getattr(nvml, name, None)
            try:
                float(call(handle))  # NVML_ERROR_NOT_SUPPORTED on a card without it
                answers = True
            except Exception:  # noqa: BLE001
                answers = False
            if not answers:
                continue

            def read(call=call):
                try:
                    return float(call(handle)) / 1000  # mJ -> J, mW -> W
                except Exception:  # noqa: BLE001
                    return None
            return source, read

    def smi_power():
        try:
            return float(smi("power.draw")[0])
        except (ValueError, IndexError, OSError, subprocess.SubprocessError):
            return None  # "[N/A]" on a card that does not report it
    if smi_power() is not None:
        return "nvidia_smi", smi_power

    # AMD (ROCm): amdsmi's socket power, else the amdgpu hwmon file. Both read the first card only; the harness
    # serves one card. Only when amdsmi sees an AMD GPU: a box with an NVIDIA card and an idle amdgpu iGPU (the dev
    # boxes) would otherwise report the iGPU's draw as the card's.
    reading = amd_handles()
    handle = reading.first()
    if handle is not None:
        amdsmi = reading.amdsmi

        def amdsmi_power():
            try:
                info = amdsmi.amdsmi_get_power_info(handle)
                value = info.get("socket_power", info.get("average_socket_power"))
                return float(value) if value not in (None, "N/A") else None
            except Exception:  # noqa: BLE001 - an API without power: try the next source
                return None
        if amdsmi_power() is not None:
            return "amdsmi_power", amdsmi_power
        if amd_hwmon_power_w() is not None:
            return "rocm_hwmon", amd_hwmon_power_w
    return "unavailable", None


def _at(points, t):
    """Linear interpolation of time-ordered (t, value) points at t (within their span)."""
    for (t1, v1), (t2, v2) in itertools.pairwise(points):
        if t1 <= t <= t2:
            return v1 if t2 == t1 else v1 + (v2 - v1) * (t - t1) / (t2 - t1)
    return points[-1][1]


class EnergyMeter(threading.Thread):
    """The GPU's energy over time windows. A thread samples the source every `period_s`; `mark()` takes one more
    sample now and returns its time, so a window can start and end exactly where the caller says."""

    def __init__(self, uuid=None, period_s=POWER_PERIOD_S, nvml=None):
        super().__init__(daemon=True)
        self.source, self.read = energy_reader(uuid, nvml)
        self.period_s, self.samples, self.stop, self.lock = period_s, [], threading.Event(), threading.Lock()

    @property
    def available(self):
        return self.source != "unavailable"

    def run(self):
        while self.available and not self.stop.is_set():
            self.mark()
            self.stop.wait(self.period_s)

    def mark(self):
        """Sample now; the sample's time (monotonic s), or None when the reading failed."""
        if not self.available:
            return None
        before = time.monotonic()
        value = self.read()
        if value is None or not math.isfinite(value):
            return None
        at = (before + time.monotonic()) / 2  # nvidia-smi takes tens of ms to answer
        with self.lock:
            self.samples.append((at, value))
        return at

    def energy_j(self, start, end):
        """Joules the GPU used between two monotonic times, or None when the samples do not cover the window: the
        counter's difference, or the trapezoid integral of the sampled power."""
        with self.lock:
            points = sorted(self.samples, key=lambda point: point[0])  # stable: ties keep their order
        if not points or end <= start or points[0][0] > start or points[-1][0] < end:
            return None
        if self.source == "nvml_counter":
            joules = _at(points, end) - _at(points, start)
            return joules if joules >= 0 else None  # a counter that went backwards (driver reload) is no reading
        knots = [(start, _at(points, start))] + [p for p in points if start < p[0] < end] + [(end, _at(points, end))]
        return sum((t2 - t1) * (w1 + w2) / 2 for (t1, w1), (t2, w2) in itertools.pairwise(knots))

    def idle_w(self, seconds=IDLE_S):
        """The average power over the next `seconds` (the caller makes sure nothing runs), or None."""
        if not self.available:
            return None
        start = self.mark()
        time.sleep(seconds)
        end = self.mark()
        joules = self.energy_j(start, end) if start is not None and end is not None else None
        return joules / (end - start) if joules is not None else None


def energy_fields(source, energy_j, window_s, requests, idle_w=None):
    """A replay's energy fields for its record: `energy_source` always; `energy_j`, `energy_window_s`,
    `energy_j_per_req` and `power_w_avg` only when the window was measured; `power_w_idle` and
    `energy_j_per_req_net` (idle draw over the window subtracted) only when the idle baseline was too. A source that
    could not measure this window is reported as unavailable, never as 0 J."""
    if source not in ENERGY_SOURCES or source == "unavailable" or energy_j is None or not window_s \
            or window_s <= 0 or not requests:
        return {"energy_source": "unavailable"}
    out = {"energy_source": source, "energy_j": round(energy_j, 3), "energy_window_s": round(window_s, 3),
           "energy_j_per_req": round(energy_j / requests, 4), "power_w_avg": round(energy_j / window_s, 2)}
    if idle_w is not None:
        out["power_w_idle"] = round(idle_w, 2)
        out["energy_j_per_req_net"] = round((energy_j - idle_w * window_s) / requests, 4)
    return out


def free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def prompt_ids(row, seed=7):
    """A deterministic prompt of exactly `input_tokens` token ids (the traces carry lengths, not text)."""
    state = (zlib.crc32(row["request_id"].encode()) & 0xFFFF) ^ seed  # stable across processes
    ids = []
    for _ in range(int(row["input_tokens"])):
        state = (state * 1103515245 + 12345) & 0x7FFFFFFF
        ids.append(VOCAB_LOW + state % (VOCAB_HIGH - VOCAB_LOW))
    return ids


async def replay(port, model, requests, t0, deadline):
    import aiohttp
    url = f"http://127.0.0.1:{port}/v1/completions"

    async def one(session, row):
        ready = float(row.get("arrival_ms", 0))
        await asyncio.sleep(max(0.0, t0 + ready / 1000 - time.monotonic()))
        target = int(row["output_tokens_target"])
        obs = {"request_id": row["request_id"], "ready_ms": ready, "started_ms": ready, "first_token_ms": None,
               "finished_ms": None, "output_tokens": 0, "output_tokens_target": target, "status": "failed",
               "service_ms": None}
        body = {"model": model, "prompt": prompt_ids(row), "max_tokens": target, "min_tokens": target,
                "temperature": 0, "ignore_eos": True, "stream": True, "stream_options": {"include_usage": True}}
        try:
            async with session.post(url, json=body, timeout=aiohttp.ClientTimeout(total=max(5.0, deadline - time.monotonic()))) as response:
                if response.status != 200:
                    obs["failure_code"] = "HTTP_%d" % response.status
                    return obs
                async for raw in response.content:
                    line = raw.decode().strip()
                    if not line.startswith("data:") or line.endswith("[DONE]"):
                        continue
                    event = json.loads(line[5:])
                    now = (time.monotonic() - t0) * 1000
                    if event.get("choices") and obs["first_token_ms"] is None and event["choices"][0].get("text") is not None:
                        obs["first_token_ms"] = max(now, ready)
                    if event.get("usage"):
                        obs["output_tokens"] = int(event["usage"]["completion_tokens"])
                    obs["finished_ms"] = max(now, ready)
            ok = obs["output_tokens"] == target and obs["first_token_ms"] is not None
            obs["status"] = "completed" if ok else "truncated"
            if ok:
                obs["service_ms"] = obs["finished_ms"] - obs["started_ms"]
        except asyncio.TimeoutError:
            obs["status"], obs["failure_code"] = "timed_out", "TIMEOUT"
        except aiohttp.ClientError as error:
            obs["failure_code"] = type(error).__name__
        return obs

    connector = aiohttp.TCPConnector(limit=0)
    async with aiohttp.ClientSession(connector=connector) as session:
        rows = await asyncio.gather(*(one(session, row) for row in requests))
    return list(rows)


def log_why(server, width=300):
    """vLLM's own words for why it stopped: the last exception lines of its log (else its last lines), or ''.
    A python task's container is gone when the record is read, so the record has to carry it."""
    try:
        rows = [re.sub(r"^\(\w+ pid=\d+\) (?:[A-Z]+ [\d-]+ [\d:]+ \[[^\]]+\] )?", "", row.strip())
                for row in server.log_text().splitlines() if row.strip()]
    except (OSError, AttributeError):
        return ""
    errors = [row for row in rows if re.match(r"^\w*(?:Error|Exception)\b: ", row) and "See root cause above" not in row]
    return " | ".join(dict.fromkeys((errors or rows)[-2:]))[-width:]


def wait_ready(port, process, deadline):
    import urllib.request
    while time.monotonic() < deadline:
        if process.poll() is not None:
            raise RuntimeError("vLLM exited with status %s during startup" % process.returncode)
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=2):
                return
        except OSError:
            time.sleep(2)
    raise RuntimeError("vLLM did not become ready in %d s" % STARTUP_TIMEOUT_S)


class KVSampler(threading.Thread):
    """Peak KV-cache usage (0..1) the engine reports while requests are in flight."""
    GAUGES = ("vllm:kv_cache_usage_perc", "vllm:gpu_cache_usage_perc")  # the second is the pre-V1 name

    def __init__(self, port):
        super().__init__(daemon=True)
        self.port, self.peak, self.stop = port, 0.0, threading.Event()

    def run(self):
        import urllib.request
        while not self.stop.is_set():
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{self.port}/metrics", timeout=2) as response:
                    for line in response.read().decode().splitlines():
                        if line.startswith(self.GAUGES):
                            self.peak = max(self.peak, float(line.split()[-1]))
            except (OSError, ValueError):
                pass
            self.stop.wait(0.2)


def kv_reserved_gib(log_text, engine_args=()):
    """KV memory the engine reserved: the explicit budget when the design set one, else what vLLM logged.
    None when neither is known: a missing number is reported as missing, never guessed."""
    args = list(engine_args)
    if "--kv-cache-memory-bytes" in args:
        return int(args[args.index("--kv-cache-memory-bytes") + 1]) / 1024 ** 3
    found = re.search(r"(?:Available KV cache memory|KV cache memory)[:=]?\s*([0-9.]+)\s*GiB", log_text)
    return float(found.group(1)) if found else None


def kv_lines(log_text, limit=6):
    """Every log line that mentions the KV cache, kept in the record so the format is never a guess."""
    return [line.strip()[:240] for line in log_text.splitlines() if "KV cache" in line][:limit]


def build_record(*, observations, vram_peak_mib, kv_usage_peak, log_text, engine, revision, gpu, versions, ready_s, label):
    """The mlab.executor.v1 MeasurementRecord for one run. Pure, so tests can validate it against the lab's contract.

    gpu = (name, uuid, driver); versions = {"vllm": ..., "torch": ...}."""
    reserved = kv_reserved_gib(log_text, engine["args"])
    name, uuid, driver = gpu
    return {
        "observations": observations,
        "vram_peak_gib": round(vram_peak_mib / 1024, 3),
        "kv_peak_gib": round(reserved * kv_usage_peak, 3) if reserved is not None and kv_usage_peak else None,
        "identity": {"model_revision": f"{engine['model']}@{revision}", "devices": [name],
                     "runtime": {"name": "vllm", "version": versions["vllm"]}, "weight_dtype": "bfloat16",
                     "kv_dtype": "bfloat16", "activation_dtype": "bfloat16", "driver": driver,
                     "torch": versions["torch"], "gpu_uuid": uuid, "engine_args": engine["args"],
                     "model_revision_full": engine["revision"]},
        "source": {"kind": "measured", "reference": f"vllm-{versions['vllm']}/{uuid}/{label}"},
        "step_records": [],
        "logs": ["server ready after %.0f s (download + startup)" % ready_s] + kv_lines(log_text)
                + log_text.strip().splitlines()[-12:],
    }


# --- weights -------------------------------------------------------------------------------------------------------

REQUIRED_FILES = ("config.json", "tokenizer.json", "tokenizer_config.json")


def snapshot_complete(path):
    """True when a Hugging Face snapshot directory holds the config, the tokenizer and every weight file. Snapshot
    entries are symlinks into blobs/, so a missing or dangling one (an interrupted download) counts as absent."""
    def present(name):
        file = os.path.join(path, name)
        return os.path.basename(name) == name and os.path.isfile(file) and os.path.getsize(file) > 0

    if not os.path.isdir(path) or not all(present(name) for name in REQUIRED_FILES):
        return False
    if present("model.safetensors.index.json"):
        try:
            with open(os.path.join(path, "model.safetensors.index.json")) as handle:
                shards = set(json.load(handle)["weight_map"].values())
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            return False
        return bool(shards) and all(isinstance(shard, str) and present(shard) for shard in shards)
    return present("model.safetensors")


def cached_snapshot(model, revision, root=None):
    """The path of a complete snapshot of `model` at `revision` in the read-only cache ($MLAB_HF_RO_CACHE, default
    /cache/hf; empty disables it), laid out as a standard hub cache, or None. The root may be the hub cache itself or
    an HF_HOME that holds one under hub/."""
    root = os.environ.get(RO_CACHE_ENV, RO_CACHE_DEFAULT) if root is None else root
    if not root:
        return None
    folder = "models--" + model.replace("/", "--")
    for hub in (root, os.path.join(root, "hub")):
        snapshot = os.path.join(hub, folder, "snapshots", revision)
        if snapshot_complete(snapshot):
            return snapshot
    return None


def download_weights(model, revision):
    """Download (or revalidate) a snapshot into $HF_HOME, as a single measurement always did."""
    from huggingface_hub import snapshot_download
    return snapshot_download(model, revision=revision)


# --- the server ----------------------------------------------------------------------------------------------------

def runtime_versions():
    """Import the GPU stack (only once every design has been checked) and name its versions."""
    import torch
    import vllm
    return {"vllm": vllm.__version__, "torch": torch.__version__}


class Server:
    """One vLLM OpenAI server for one engine configuration, with a GPU memory sampler around it."""

    def __init__(self, path, engine, env=None, log_path="/tmp/vllm-server.log"):
        self.port, self.log_path = free_port(), log_path
        command = [sys.executable, "-m", "vllm.entrypoints.openai.api_server", "--model", path,
                   "--served-model-name", engine["model"], "--port", str(self.port), "--host", "127.0.0.1",
                   *engine["args"]]
        self.memory = MemorySampler()
        self.memory.start()
        with open(log_path, "w") as log:  # its own session, so a kill also reaches vLLM's engine-core child
            self.process = subprocess.Popen(command, stdout=log, stderr=subprocess.STDOUT, start_new_session=True,
                                            env={**os.environ, **(env or {})})

    def log_text(self):
        with open(self.log_path, errors="replace") as handle:
            return handle.read()

    def stop(self):
        self.memory.stop.set()
        self.process.terminate()
        try:
            self.process.wait(timeout=30)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(self.process.pid, signal.SIGKILL)
            except OSError:
                self.process.kill()
            try:
                self.process.wait(timeout=30)
            except subprocess.TimeoutExpired:
                pass


def reset_prefix_cache(port):
    """Empty a running server's prefix cache between two workloads. vLLM serves this route only in dev mode
    (VLLM_SERVER_DEV_MODE=1); False means the caller must restart the server instead."""
    import urllib.request
    request = urllib.request.Request(f"http://127.0.0.1:{port}/reset_prefix_cache", data=b"", method="POST")
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            return response.status == 200
    except OSError:
        return False


def wait_gpu_released(baseline_mib, timeout_s=60):
    """Wait until the previous server's memory is back (within 512 MiB of what was in use before the first server),
    so the next server's memory utilization is computed on the same free memory."""
    end = time.monotonic() + timeout_s
    while time.monotonic() < end:
        try:
            if gpu_memory_used_mib() <= baseline_mib + 512:
                return True
        except (ValueError, IndexError, OSError, subprocess.SubprocessError):
            return False
        time.sleep(1)
    return False


# --- measuring -----------------------------------------------------------------------------------------------------

class OutOfTime(Exception):
    """The time left in this GPU session cannot fit the next step."""


def trace_rows(trace):
    """The workload rows of a trace given as its exact JSONL text, after checking the text against its sha256: the
    bytes a simulation hashed are the bytes replayed here, or nothing is. Returns (rows, the record's trace fields)."""
    if not isinstance(trace, dict) or not isinstance(trace.get("text"), str) \
            or not SHA256_RE.match(str(trace.get("sha256") or "")):
        raise ValueError("a trace is {\"text\": <the JSONL file text>, \"sha256\": \"sha256:<64 hex>\"}")
    digest = "sha256:" + hashlib.sha256(trace["text"].encode("utf-8")).hexdigest()
    if digest != trace["sha256"]:
        raise ValueError(f"the trace text hashes to {digest}, not the {trace['sha256']} it was sent as")
    try:  # parsed exactly as the simulator backend parses the file
        rows = [json.loads(line) for line in trace["text"].splitlines() if line.strip()]
    except ValueError:
        raise ValueError("the trace text is not JSON lines") from None
    if not rows or not all(isinstance(row, dict) for row in rows):
        raise ValueError("a trace needs at least one request object per line")
    fields = {"trace_sha256": digest}
    resample = trace.get("resample")
    if resample is not None:
        if not (isinstance(resample, dict) and set(resample) == {"seed", "variant"} and type(resample["seed"]) is int
                and resample["seed"] >= 0 and isinstance(resample["variant"], str) and resample["variant"]):
            raise ValueError("a trace's resample is {\"seed\": <int >= 0>, \"variant\": <name>}")
        fields.update(resample_seed=resample["seed"], resample_variant=resample["variant"])
    return rows, fields


def check_batch(designs, requests):
    """Shape errors that make the whole batch unusable (ValueError), raised before anything is imported or started.
    Returns {design id: (rows, trace fields)}: each design's workload, its own trace or rows, else the batch's."""
    if not isinstance(designs, list) or not designs:
        raise ValueError("measure_many needs a nonempty list of designs")
    workloads, resamples = {}, set()
    for design in designs:
        if not isinstance(design, dict) or not isinstance(design.get("id"), str) or not design["id"] \
                or not isinstance(design.get("spec"), dict):
            raise ValueError("each design needs a nonempty string 'id' and a 'spec' object")
        if design["id"] in workloads:
            raise ValueError(f"design id {design['id']!r} appears twice")
        if "trace" in design:
            if "requests" in design:
                raise ValueError(f"design {design['id']!r} names both 'requests' and a 'trace'; send one")
            try:
                rows, fields = trace_rows(design["trace"])
            except ValueError as error:
                raise ValueError(f"design {design['id']!r}: {error}") from None
            if "resample_seed" in fields:
                resamples.add(fields["trace_sha256"])
            workloads[design["id"]] = (rows, fields)
            continue
        if not isinstance(design.get("requests", requests), list):
            raise ValueError(f"design {design['id']!r} has no 'requests' list (its own or the batch's)")
        workloads[design["id"]] = (design.get("requests", requests), {})
    if len(resamples) > MAX_RESAMPLES:
        raise ValueError(f"at most {MAX_RESAMPLES} resampled workloads per GPU session (this batch has {len(resamples)})")
    return workloads


def measure_many(designs, requests=None, *, deadline_s=DEADLINE_S, label=None):
    """Measure a batch of designs in one GPU session.

    designs: [{"id": str, "spec": <RunSpec>, "requests": [...] (optional, else the batch's), "label": str (optional)}]
      or with "trace": {"text", "sha256", "resample"?: {"seed", "variant"}} in place of "requests" (see TRACES)
    Returns {"results": [one per design, in order], "summary": {...}}; each result is one of
      {"id", "status": "measured", "record": <MeasurementRecord>, "shares_replay_with": [ids]}
      {"id", "status": "unsupported", "error": {"code": "E_UNSUPPORTED", "message"}}
      {"id", "status": "failed", "error": {"code": "E_SANDBOX", "message"}}
      {"id", "status": "not_measured", "reason": "out of time in this GPU session"}
    Every design is checked (plan) before torch or vLLM is imported. Designs are grouped by model revision (weights
    fetched once per group), then by engine arguments (one server each, restarted between them), then by workload
    (replayed once; designs identical in all three share that measurement). Each replay has its own VRAM and KV peak
    windows, and a server with prefix caching has its cache emptied (or is restarted) between workloads.
    `deadline_s` (None: no limit) counts from the call; a server is started, and a workload replayed, only if the time
    left fits the longest startup and replay seen so far in this batch (plus a download when one is needed)."""
    started = time.monotonic()
    end = math.inf if deadline_s is None else started + float(deadline_s)
    inputs = check_batch(designs, requests)
    results, planned, energy_source = {}, [], "unavailable"
    for design in designs:  # refuse first: nothing below runs for a design the sandbox cannot reproduce
        try:
            planned.append((design, plan(design["spec"])))
        except Unsupported as error:
            results[design["id"]] = {"id": design["id"], "status": "unsupported",
                                     "error": {"code": "E_UNSUPPORTED", "message": str(error)}}
    # (model, revision) -> engine args -> workload -> [(design, engine, rows)], all in first-seen order
    groups: dict = {}
    for design, engine in planned:
        rows = inputs[design["id"]][0]
        workload = json.dumps(rows, sort_keys=True, default=str)
        by_args = groups.setdefault((engine["model"], engine["revision"]), {})
        by_args.setdefault(tuple(engine["args"]), {}).setdefault(workload, []).append((design, engine, rows))
    seen: dict[str, list[float]] = {"download": [], "startup": [], "replay": []}
    totals = {"download_s": 0.0, "startup_s": 0.0, "replay_s": 0.0}
    counts = {"downloads": 0, "cache_hits": 0, "servers": 0, "replays": 0}
    records: list[dict] = []

    def need(*phases):
        if time.monotonic() + sum(max(seen[phase], default=0.0) for phase in phases) > end:
            raise OutOfTime()

    def fail(entries, error):
        for design, _, _ in entries:
            results[design["id"]] = {"id": design["id"], "status": "failed",
                                     "error": {"code": "E_SANDBOX", "message": str(error)[:400]}}

    if planned:
        versions = runtime_versions()
        gpu = gpu_identity()
        try:
            baseline_mib = gpu_memory_used_mib()
        except (ValueError, IndexError, OSError, subprocess.SubprocessError):
            baseline_mib = 0.0
        meter = EnergyMeter(gpu[1])
        energy_source = meter.source
        meter.start()
        try:
            for (model, revision), by_args in groups.items():
                snapshot = cached_snapshot(model, revision)
                need("startup", "replay", *(() if snapshot else ("download",)))
                clock = time.monotonic()
                if snapshot:
                    path, weights_from, env = snapshot, "cache", dict(OFFLINE_ENV)
                    counts["cache_hits"] += 1
                else:
                    try:
                        path, weights_from, env = download_weights(model, revision), "download", {}
                    except (RuntimeError, OSError, ValueError) as error:
                        fail([entry for workloads in by_args.values() for entries in workloads.values()
                              for entry in entries], f"downloading {model} failed: {error}")
                        continue
                    counts["downloads"] += 1
                download_s = time.monotonic() - clock
                totals["download_s"] += download_s
                if weights_from == "download":
                    seen["download"].append(download_s)
                for workloads in by_args.values():
                    serve(workloads, path, env, weights_from, download_s, need, fail, seen, totals, counts,
                          records, results, versions, gpu, baseline_mib, end, label, meter)
        except OutOfTime:
            pass
        finally:
            meter.stop.set()
    for design in designs:
        results.setdefault(design["id"], {"id": design["id"], "status": "not_measured", "reason": OUT_OF_TIME})
        if results[design["id"]]["status"] == "measured":
            results[design["id"]]["record"].update(inputs[design["id"]][1])  # which trace it replayed
    total_s = round(time.monotonic() - started, 2)
    for record in records:
        record["timings"]["batch_total_s"] = total_s
    statuses = [results[design["id"]]["status"] for design in designs]
    counts["resamples"] = len({fields["trace_sha256"] for _, fields in inputs.values() if "resample_seed" in fields})
    summary = {"total_s": total_s, "deadline_s": deadline_s, **{k: round(v, 2) for k, v in totals.items()}, **counts,
               "energy_source": energy_source if planned else "unavailable",
               **{status: statuses.count(status) for status in ("measured", "not_measured", "unsupported", "failed")}}
    return {"results": [results[design["id"]] for design in designs], "summary": summary}


def serve(workloads, path, env, weights_from, download_s, need, fail, seen, totals, counts, records, results,
          versions, gpu, baseline_mib, end, label, meter=None):
    """One engine configuration: start its server, replay each distinct workload, stop it. Raises OutOfTime.
    With a `meter`, each replay is preceded by an idle baseline and its energy is measured (see ENERGY)."""
    engine = workloads[next(iter(workloads))][0][1]
    prefix_cache = "--enable-prefix-caching" in engine["args"]
    pending = list(workloads.values())
    server = None
    try:
        while pending:
            entries = pending[0]
            if server is not None:
                need("replay")
                if prefix_cache and not reset_prefix_cache(server.port):
                    server.stop()
                    server = None
            if server is None:
                need("startup", "replay")
                if counts["servers"]:
                    wait_gpu_released(baseline_mib)
                counts["servers"] += 1
                index, clock = counts["servers"], time.monotonic()
                # dev mode only for the prefix-cache reset route, and only when the server will need it
                extra = {"VLLM_SERVER_DEV_MODE": "1"} if prefix_cache and len(pending) > 1 else {}
                server = Server(path, engine, env={**env, **extra}, log_path=f"/tmp/vllm-server-{index}.log")
                limit = min(clock + STARTUP_TIMEOUT_S, end)
                try:
                    wait_ready(server.port, server.process, limit)
                except RuntimeError as error:
                    why = log_why(server)  # before stop(): its log is the only account of why it did not start
                    server.stop()
                    server = None
                    if limit == end and time.monotonic() >= end:
                        raise OutOfTime() from None
                    fail([entry for entries in pending for entry in entries], f"{error}: {why}" if why else error)
                    return
                startup_s = time.monotonic() - clock
                seen["startup"].append(startup_s)
                totals["startup_s"] += startup_s
                startup_peak = server.memory.take_peak()
            server.memory.take_peak()  # the idle time since the last window belongs to no workload
            idle_w = meter.idle_w() if meter is not None else None  # loaded, nothing running
            kv = KVSampler(server.port)
            kv.start()
            clock = time.monotonic()
            t0 = clock + 1.0  # arrivals are measured from here
            if meter is not None:
                meter.mark()  # a sample before t0, so the energy window can start exactly there
            cap = min(t0 + RUN_TIMEOUT_S, end)
            rows = entries[0][2]
            try:
                observations = asyncio.run(replay(server.port, engine["model"], rows, t0, cap))
                done = (meter.mark() if meter is not None else None) or time.monotonic()
                log_text = server.log_text()
            except (RuntimeError, OSError, ValueError) as error:
                fail(entries, error)
                pending.pop(0)
                continue
            finally:
                kv.stop.set()
            replay_s = time.monotonic() - clock
            seen["replay"].append(replay_s)
            totals["replay_s"] += replay_s
            counts["replays"] += 1
            if cap == end and time.monotonic() >= end and any(o["status"] == "timed_out" for o in observations):
                raise OutOfTime()  # cut by the session, not by the design: not a measurement of it
            vram_peak = max(startup_peak, server.memory.take_peak())
            # The replay window: from the first release (t0) to the moment the last request finished.
            energy = energy_fields(meter.source if meter is not None else "unavailable",
                                   meter.energy_j(t0, done) if meter is not None else None, done - t0, len(rows), idle_w)
            ids = [design["id"] for design, _, _ in entries]
            for design, _, _ in entries:
                name = design.get("label") or (f"{label}-{design['id']}" if label else design["id"])
                record = build_record(observations=json.loads(json.dumps(observations)), vram_peak_mib=vram_peak,
                                      kv_usage_peak=kv.peak, log_text=log_text, engine=engine,
                                      revision=engine["revision"][:8], gpu=gpu, versions=versions,
                                      ready_s=download_s + startup_s, label=name)
                record["weights_from"] = weights_from
                record.update(energy)
                record["timings"] = {"download_s": round(download_s, 2), "startup_s": round(startup_s, 2),
                                     "replay_s": round(replay_s, 2), "server": index}
                records.append(record)
                results[design["id"]] = {"id": design["id"], "status": "measured", "record": record,
                                         "shares_replay_with": [other for other in ids if other != design["id"]]}
            pending.pop(0)
    finally:
        if server is not None:
            server.stop()


def measure(job):
    """Run one design on this GPU. Returns a MeasurementRecord dict; raises Unsupported or RuntimeError.
    The workload is job["requests"], or job["trace"] (see TRACES)."""
    design = {"id": "run", "spec": job["spec"], "label": job.get("label", "run")}
    if "trace" in job:
        design["trace"] = job["trace"]
    out = measure_many([design], job.get("requests"), deadline_s=None)
    result = out["results"][0]
    if result["status"] == "unsupported":
        raise Unsupported(result["error"]["message"])
    if result["status"] != "measured":
        raise RuntimeError((result.get("error") or {}).get("message") or result.get("reason") or "not measured")
    return result["record"]


def main():
    """`docker run -i --gpus all <sandbox image>`, a job on stdin and the answer on stdout:

      {"spec", "requests" | "trace", "label"}                -> {"ok": true, "record"}       one design
      {"designs": [{"id", "spec", ...}], "requests", "label", "deadline_s"}
                                                             -> {"ok": true, "results", "summary"}   a batch
    Exit 2 with {"ok": false, "error": {...}} when the design cannot be measured (Unsupported) or the run failed; in a
    batch each design carries its own status, so exit 2 only means the batch itself was malformed."""
    try:
        job = json.loads(sys.stdin.read())
        if isinstance(job, dict) and "designs" in job:
            out = measure_many(job["designs"], job.get("requests"), deadline_s=job.get("deadline_s", DEADLINE_S),
                               label=job.get("label"))
            print(json.dumps({"ok": True, **out}))
            return 0
        record = measure(job)
    except Unsupported as error:
        print(json.dumps({"ok": False, "error": {"code": "E_UNSUPPORTED", "message": str(error)}}))
        return 2
    except (RuntimeError, OSError, ValueError) as error:
        print(json.dumps({"ok": False, "error": {"code": "E_SANDBOX", "message": str(error)[:400]}}))
        return 2
    print(json.dumps({"ok": True, "record": record}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
