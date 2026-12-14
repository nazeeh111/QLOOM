"""Export and independently recheck the selected native QLOOM program."""

import json
import math
import os
from contextlib import ExitStack, suppress
from hashlib import sha256
from pathlib import Path
from tempfile import NamedTemporaryFile

from qiskit import QuantumCircuit

from .cache import MAX_CACHE_BYTES, digest
from .candidates import verify_export
from .circuits import circuit_identity, load_qasm, split_circuit
from .devices import Device
from .report_policy import EXPORT_NOTE
from .routing import CONFIGS

LIMITS = {"optimized.qasm": 1_000_000, "metadata.json": 1_000_000, "report.json": MAX_CACHE_BYTES}


def _selected(report):
    if report["schema_version"] != "1.0" or report["export_note"] != EXPORT_NOTE:
        raise ValueError("Unknown report schema or export contract.")
    rows = report["candidates"]
    if not isinstance(rows, list) or not 1 <= len(rows) <= len(CONFIGS):
        raise ValueError("Invalid number of candidates.")
    ids = [row["id"] for row in rows]
    if (
        any(not isinstance(key, str) for key in ids)
        or len(set(ids)) != len(ids)
        or report["best_id"] not in ids
    ):
        raise ValueError("Missing or duplicate candidate ID.")
    best = rows[ids.index(report["best_id"])]
    configs = {f"qloom-{i:02d}": config.to_dict() for i, config in enumerate(CONFIGS)}
    if best["id"] not in configs or digest(best["config"]) != digest(configs[best["id"]]):
        raise ValueError("Selected candidate ID and configuration disagree.")
    return best


def _metadata(report, best):
    return {
        **{
            k: best[k]
            for k in ("id", "initial_mapping", "final_mapping", "global_phase", "verification", "config")
        },
        **{k: report["input"][k] for k in ("n_qubits", "n_clbits", "measurements")},
        "export_note": report["export_note"],
    }


def check_destination(directory):
    """Catch a previous export before starting a new compilation."""
    for name in LIMITS:
        if os.path.lexists(Path(directory) / name):
            raise FileExistsError(f"{name} already exists. Choose a fresh --out directory.")


def save_bundle(report, destination):
    """Publish only complete files and never overwrite an earlier export."""
    directory = Path(destination)
    best = _selected(report)
    files = {
        "optimized.qasm": best["qasm"] + "\n",
        "metadata.json": json.dumps(_metadata(report, best), indent=2, allow_nan=False) + "\n",
        "report.json": json.dumps(report, indent=2, allow_nan=False) + "\n",
    }
    directory.mkdir(parents=True, exist_ok=True)
    with ExitStack() as cleanup:
        staged, published = {}, []
        for name, text in files.items():
            with NamedTemporaryFile(dir=directory, prefix=".qloom-", delete=False) as stream:
                temp = Path(stream.name)
                cleanup.callback(temp.unlink, missing_ok=True)
                raw = text.encode("utf-8")
                if len(raw) > LIMITS[name]:
                    raise ValueError(f"{name} exceeds {LIMITS[name]} bytes.")
                stream.write(raw)
                staged[directory / name] = temp
        try:
            # Hard links refuse existing names, including concurrent writers.
            # Publish the report last. The directory is not a single transaction.
            for target, temp in staged.items():
                os.link(temp, target)
                published.append(target)
        except BaseException:
            for target in reversed(published):
                with suppress(FileNotFoundError):
                    if os.path.samestat(target.lstat(), staged[target].stat()):
                        target.unlink()
            raise
    return directory


def _read(path, limit):
    if not path.is_file():
        raise ValueError(f"Expected a regular file for {path.name}.")
    with path.open("rb") as stream:
        raw = stream.read(limit + 1)
    if len(raw) > limit:
        raise ValueError(f"{path.name} exceeds {limit} bytes.")
    return raw.decode("utf-8")


def read_source(path):
    return _read(path, 100_000)


def _object(pairs):
    value = dict(pairs)
    if len(value) != len(pairs):
        raise ValueError("Duplicate field in bundle JSON.")
    return value


def _number(token):
    value = float(token)
    if not math.isfinite(value):
        raise ValueError("Non-finite number in bundle JSON.")
    return value


def _json(path):
    return json.loads(
        _read(path, LIMITS[path.name]), object_pairs_hook=_object, parse_float=_number, parse_constant=_number
    )


def verify_bundle(circuit: QuantumCircuit | str | Path, directory: str | Path, device: Device) -> dict:
    """Recheck a selected export against a source Path, QASM string or original circuit.

    Returned checks are computed now. Training, search, timings, alternative
    candidates and noise predictions are outside this comparison.
    """
    if isinstance(circuit, Path):
        circuit = read_source(circuit)
    qc = load_qasm(circuit) if isinstance(circuit, str) else circuit
    if not isinstance(qc, QuantumCircuit) or not isinstance(device, Device):
        raise ValueError("Supply a source Path, QASM string or QuantumCircuit, and a Device.")
    reference, measurements = split_circuit(qc)
    if reference.num_qubits != device.n_qubits:
        raise ValueError("Source and device widths differ.")
    root = Path(directory)
    program = _read(root / "optimized.qasm", LIMITS["optimized.qasm"])
    try:
        report = _json(root / "report.json")
        metadata = _json(root / "metadata.json")
        best = _selected(report)
        # Compare typed JSON so True cannot masquerade as the integer 1.
        identity = circuit_identity(qc)
        if digest({k: report["input"][k] for k in identity}) != digest(identity):
            raise ValueError("Source circuit does not match the reported input.")
        if digest(report["device"]) != digest(device.to_dict()):
            raise ValueError("Expected device differs from the reported device.")
        if digest(metadata) != digest(_metadata(report, best)):
            raise ValueError("Metadata disagrees with the selected candidate.")
        if not isinstance(best["qasm"], str) or best["qasm"].strip() != program.strip():
            raise ValueError("Optimized QASM differs from the selected candidate.")
        # Even if the files agree, recompute semantics against the independent
        # source. Never import the reported pass flag, tolerance or sample seed.
        checks, cost = verify_export(
            {**best, "qasm": program}, reference, device, measurements, qc.num_clbits, seed=0
        )
    except (KeyError, IndexError, TypeError, OverflowError, RecursionError) as exc:
        raise ValueError("Invalid or incomplete bundle data.") from exc
    return {
        "id": best["id"],
        "device": device.name,
        "initial_mapping": best["initial_mapping"],
        "final_mapping": best["final_mapping"],
        "global_phase": best["global_phase"],
        "two_qubit_gates": cost["two_qubit_gates"],
        "input_identity_sha256": digest(identity),
        "program_sha256": sha256(program.encode()).hexdigest(),
        "basis_states": 1 << qc.num_qubits,
        "terminal_measurements": len(measurements),
        "seed": 0,
        "verification": checks,
    }
