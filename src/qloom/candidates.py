"""One acceptance boundary for generated and recovered compiler candidates."""

import math

from .circuits import export_qasm, load_qasm, operations, split_circuit
from .cost import metrics
from .routing import ops_circuit
from .verify import verify, verify_measurement_export


def _verify_operator(reference, physical, initial, final, seed, tolerance):
    result = verify(reference, physical, initial, final, seed, tolerance)
    if not result["passed"]:
        raise ValueError(f"Operator failed independent equivalence: {result['max_error']:.3g}")
    return result


def _verify_outputs(reference, exported, initial, final, measurements, actual, seed):
    if actual != [[final[q], c] for q, c in measurements]:
        raise ValueError("Export changed classical measurement destinations.")
    if not measurements:
        return {}
    check = verify_measurement_export(reference, exported, initial, measurements, seed)
    if not check["measurement_passed"]:
        raise ValueError("Export failed independent measured-output simulation.")
    return check


def candidate_record(
    reference,
    physical,
    initial,
    final,
    device,
    measurements,
    n_clbits,
    identifier,
    config,
    elapsed,
    history=None,
    seed=0,
    tolerance=1e-8,
):
    verification = _verify_operator(reference, physical, initial, final, seed, tolerance)
    qasm = export_qasm(physical, measurements, final, n_clbits)
    if measurements:
        exported = load_qasm(qasm, max_operations=None)
        _, actual = split_circuit(exported, max_operations=None)
        verification.update(_verify_outputs(reference, exported, initial, final, measurements, actual, seed))
    m = metrics(physical, device, elapsed)
    return {
        "id": identifier,
        "config": config,
        "metrics": m,
        "verification": verification,
        "initial_mapping": list(initial),
        "final_mapping": list(final),
        "operations": operations(physical),
        "history": history or [],
        "qasm": qasm,
        "global_phase": float(physical.global_phase),
        "model_prediction": None,
        "elapsed_s": elapsed,
    }


def _same_gates(physical, recorded):
    actual = operations(physical)
    if not isinstance(recorded, list) or len(recorded) != len(actual):
        return False
    for gate, row in zip(actual, recorded):
        if not isinstance(row, dict) or row.keys() != gate.keys():
            return False
        if gate["gate"] != row["gate"] or gate["qubits"] != row["qubits"]:
            return False
        if any(type(q) is not int for q in row["qubits"]):
            return False
        params = row["params"]
        if not isinstance(params, list) or len(params) != len(gate["params"]):
            return False
        if any(type(p) not in (int, float) or not math.isfinite(p) for p in params):
            return False
    if actual == recorded:
        return True
    # Qiskit may emit e.g. pi/3 for a nearby decimal. Replay its serialization
    # rule on the recorded gates instead of granting an arbitrary angle budget.
    original = ops_circuit(recorded, physical.num_qubits)
    encoded = export_qasm(original, (), (), 0)
    return operations(load_qasm(encoded, max_operations=None)) == actual


def verify_export(record, reference, device, measurements, n_clbits, seed, tolerance=1e-8):
    """Compute fresh numerical evidence from serialized gates, phase and placements."""
    phase = record["global_phase"]
    if not isinstance(record["qasm"], str) or type(phase) not in (int, float) or not math.isfinite(phase):
        raise ValueError("Exported QASM or global phase is invalid.")
    exported = load_qasm(record["qasm"], max_operations=None)
    physical, actual = split_circuit(exported, max_operations=None)
    if physical.num_qubits != reference.num_qubits or exported.num_clbits != n_clbits:
        raise ValueError("Exported register widths differ from the source.")
    if not _same_gates(physical, record["operations"]):
        raise ValueError("Exported gates disagree with recorded operations.")
    initial, final = record["initial_mapping"], record["final_mapping"]
    for mapping in (initial, final):
        if (
            not isinstance(mapping, list)
            or any(type(q) is not int for q in mapping)
            or sorted(mapping) != list(range(reference.num_qubits))
        ):
            raise ValueError("Exported mappings must be qubit bijections.")
    physical.global_phase = phase
    # Recomputing metrics also enforces U/CX basis and processor connectivity.
    cost = metrics(physical, device)
    result = _verify_operator(reference, physical, initial, final, seed, tolerance)
    result.update(_verify_outputs(reference, exported, initial, final, measurements, actual, seed))
    return result, cost


def revalidate_candidate(record, reference, device, measurements, n_clbits, seed, tolerance=1e-8):
    """Cache acceptance also requires the original generation checks to have passed."""
    if record["verification"]["passed"] is not True:
        raise ValueError("Cached candidate was not verified.")
    if measurements and record["verification"].get("measurement_passed") is not True:
        raise ValueError("Cached measurement verification is missing or failed.")
    result, cost = verify_export(record, reference, device, measurements, n_clbits, seed, tolerance)
    cost["compile_time_s"] = record["metrics"]["compile_time_s"]
    if record["metrics"] != cost:
        raise ValueError("Cached metrics disagree with the recovered circuit.")
    record["verification"] = result
