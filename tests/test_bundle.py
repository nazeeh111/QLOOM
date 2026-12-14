"""An independent source should tell a receiver what survived export."""

import json
import os
from math import pi
from pathlib import Path
from shutil import copytree

import numpy as np
import pytest
from qiskit import QuantumCircuit
from qiskit.quantum_info import Operator

from qloom import compile_circuit, make_device, verify_bundle
from qloom.circuits import load_qasm, split_circuit
from qloom.cli import main, save_bundle

EXAMPLES = Path(__file__).resolve().parents[1] / "examples"


def replay(source, directory, device="line-5"):
    main(["verify", str(source), str(directory), "--device", device])


def test_historical_program_has_phase_and_reruns_measurements(capsys):
    replay(EXAMPLES / "qaoa.qasm", EXAMPLES / "flagship")
    checked = json.loads(capsys.readouterr().out)
    assert checked["id"] == "qloom-16"
    assert checked["verification"]["measurement_passed"]
    assert checked["verification"]["max_error"] < 1e-8
    assert checked["verification"]["trials"] == 8


@pytest.mark.parametrize(
    "edit",
    [
        "source",
        "device",
        "bad-graph-width",
        "phase",
        "mapping",
        "program",
        "measurement",
        "forged-pass",
        "missing",
        "type",
        "oversize",
        "candidate",
        "duplicate",
        "bad-gate",
        "off-graph",
        "boolean-bit",
        "nonfinite",
        "id",
        "metadata-only",
    ],
)
def test_real_program_changes_rejected(tmp_path, capsys, edit):
    source = EXAMPLES / "qaoa.qasm"
    bundle = copytree(EXAMPLES / "flagship", tmp_path / "export")
    program = bundle / "optimized.qasm"
    report = json.loads((bundle / "report.json").read_text())
    meta = json.loads((bundle / "metadata.json").read_text())
    selected = next(c for c in report["candidates"] if c["id"] == report["best_id"])
    device = "line-5"
    if edit == "source":
        source = EXAMPLES / "ghz.qasm"
    elif edit == "device":
        device = "ring-5"
    elif edit == "bad-graph-width":
        device = "grid-999"
    elif edit == "phase":
        selected["global_phase"] = meta["global_phase"] = 0
    elif edit == "mapping":
        selected["initial_mapping"][0] = meta["initial_mapping"][0] = True
    elif edit == "program":
        program.write_text("invalid input")
    elif edit == "measurement":
        # Change both program copies so a comparison between files alone would pass.
        changed = (
            selected["qasm"]
            .replace(" -> c[4]", " -> c[T]")
            .replace(" -> c[0]", " -> c[4]")
            .replace(" -> c[T]", " -> c[0]")
        )
        assert changed != selected["qasm"]
        selected["qasm"] = changed
        program.write_text(changed)
    elif edit in {"bad-gate", "off-graph"}:
        # All three files agree, all recorded checks still say pass.
        qubits = [0, 4] if edit == "off-graph" else [0, 1]
        selected["operations"].insert(0, {"gate": "cx", "qubits": qubits, "params": []})
        selected["qasm"] = selected["qasm"].replace("creg c[5];", f"creg c[5];\ncx q[0],q[{qubits[1]}];")
        program.write_text(selected["qasm"])
    elif edit == "boolean-bit":
        meta["measurements"][0][0] = report["input"]["measurements"][0][0] = False
    elif edit == "id":
        report["best_id"] = selected["id"] = meta["id"] = "qloom-99"
    elif edit == "metadata-only":
        meta["final_mapping"] = meta["initial_mapping"]
    elif edit == "forged-pass":
        for record in [meta, selected]:
            record["verification"].update(tolerance=100, passed=True)
            record["global_phase"] += 1
    elif edit == "missing":
        program.unlink()
    elif edit == "type":
        report["candidates"] = [None]
    elif edit == "oversize":
        program.write_text(" " * 1_000_001)
    elif edit == "candidate":
        report["candidates"].append(selected)
    (bundle / "report.json").write_text(json.dumps(report))
    text = json.dumps(meta)
    if edit == "nonfinite":
        text = '{"extra":1e999,' + text[1:]
    if edit == "duplicate":
        text = '{"id":"unexpected",' + text[1:]
    (bundle / "metadata.json").write_text(text)
    before = {p.name: p.read_bytes() for p in bundle.iterdir()}
    with pytest.raises(SystemExit) as error:
        replay(source, bundle, device)
    assert before == {p.name: p.read_bytes() for p in bundle.iterdir()}
    output = capsys.readouterr()
    assert error.value.code == 2
    assert "qloom:" in output.err and "Traceback" not in output.err
    assert "invalid choice" not in output.err
    if edit in ("bad-gate", "phase", "forged-pass"):
        assert "independent equivalence" in output.err
    if edit == "off-graph":
        assert "connectivity" in output.err
    if edit == "measurement":
        assert "measurement destinations" in output.err
    assert not output.out


def test_export_collision_preserves_all_original_files(tmp_path):
    report = json.loads((EXAMPLES / "flagship/report.json").read_text())
    (tmp_path / "optimized.qasm").write_text("previous program")
    with pytest.raises(FileExistsError):
        save_bundle(report, tmp_path)
    assert {p.name: p.read_text() for p in tmp_path.iterdir()} == {"optimized.qasm": "previous program"}


def test_failure_during_publication_leaves_path_reusable(tmp_path, monkeypatch):
    report = json.loads((EXAMPLES / "flagship/report.json").read_text())
    original = os.link

    def fail_on_metadata(source, target):
        if Path(target).name == "metadata.json":
            raise OSError("injected")
        return original(source, target)

    with monkeypatch.context() as patch:
        patch.setattr(os, "link", fail_on_metadata)
        with pytest.raises(OSError, match="injected"):
            save_bundle(report, tmp_path)
    assert not list(tmp_path.iterdir())
    save_bundle(report, tmp_path)
    assert len(list(tmp_path.iterdir())) == 3


def test_phase_bearing_native_input_and_sparse_bit_order(tmp_path):
    source = QuantumCircuit(4, 9)
    source.ry(0.4, 2)
    source.cx(2, 0)
    source.u(0.2, 0.1, 0.5, 1)
    source.measure([0, 3], [7, 1])
    source.global_phase = 0.72
    device = make_device("grid", 4)
    result = compile_circuit(source, device, budget=2, baselines=False, noisy=False)
    save_bundle(result, tmp_path)
    checked = verify_bundle(source, tmp_path, device)
    assert checked["basis_states"] == 16
    assert checked["verification"]["measurement_passed"]
    exported = load_qasm((tmp_path / "optimized.qasm").read_text())
    physical, destinations = split_circuit(exported)
    initial, final = checked["initial_mapping"], checked["final_mapping"]
    assert destinations == [[final[0], 7], [final[3], 1]]
    physical.global_phase = checked["global_phase"]

    # Independently decode the physical operator using bit strings in Qiskit order.
    def indices(layout):
        return [
            int("".join(bits[3 - layout.index(p)] for p in reversed(range(4))), 2)
            for bits in (f"{value:04b}" for value in range(16))
        ]

    operator = Operator(physical).data[np.ix_(indices(final), indices(initial))]
    np.testing.assert_allclose(operator, Operator(split_circuit(source)[0]).data, atol=1e-8, rtol=0)
    # The source QASM serialization loses its nonzero input phase.
    with pytest.raises(ValueError, match="Source circuit"):
        verify_bundle(result["input"]["qasm"], tmp_path, device)


@pytest.mark.parametrize(
    "theta",
    [
        pi / 3 + 1e-14,
        pi / 3 + 1.5e-12,
        pi + 1.5e-12,
        6 * pi + 2e-12,
        99 * pi + 3e-12,
        pi / 2 + 1.5e-12,
        4.5e-12,
    ],
)
def test_qasm_angle_rounding_preserves_strict_operator_check(tmp_path, theta):
    source = QuantumCircuit(2)
    source.u(theta, 0.1, 0.2, 0)
    source.cx(0, 1)
    device = make_device("line", 2)
    options = dict(budget=1, baselines=False, noisy=False, cache_dir=tmp_path / "cache")
    result = compile_circuit(source, device, **options)
    save_bundle(result, tmp_path)
    checked = verify_bundle(source, tmp_path, device)
    assert checked["terminal_measurements"] == 0
    assert checked["verification"]["max_error"] < 1e-8
    assert checked["verification"]["tolerance"] == 1e-8
    assert compile_circuit(source, device, **options)["cache_hit"]


def test_gate_record_cannot_replace_a_precise_decimal_with_a_different_one(tmp_path):
    source = QuantumCircuit(2)
    source.u(0.1, 0.2, 0.3, 0)
    source.cx(0, 1)
    device = make_device("line", 2)
    result = compile_circuit(source, device, budget=1, baselines=False, noisy=False)
    save_bundle(result, tmp_path)
    report = tmp_path / "report.json"
    selected = result["candidates"][0]
    # Smaller than 1e-12 but serialized as distinct decimal digits by Qiskit.
    selected["operations"][0]["params"][0] += 5e-13
    report.write_text(json.dumps(result))
    with pytest.raises(ValueError, match="recorded operations"):
        verify_bundle(source, tmp_path, device)


def test_failure_rollback_leaves_an_outside_replacement_intact(tmp_path, monkeypatch):
    report = json.loads((EXAMPLES / "flagship/report.json").read_text())
    link = os.link

    def replace_then_fail(source, target):
        if target.name == "metadata.json":
            outside = tmp_path / "external"
            outside.write_text("later result")
            outside.replace(tmp_path / "optimized.qasm")
            raise OSError("publication stopped")
        link(source, target)

    monkeypatch.setattr(os, "link", replace_then_fail)
    with pytest.raises(OSError, match="publication stopped"):
        save_bundle(report, tmp_path)
    assert {p.name: p.read_text() for p in tmp_path.iterdir()} == {"optimized.qasm": "later result"}


def test_cli_refuses_existing_outputs_before_compilation(tmp_path, capsys, monkeypatch):
    protected = tmp_path / "metadata.json"
    protected.write_text("yesterday")
    monkeypatch.setattr("qloom.cli.compile_circuit", lambda *args: pytest.fail("unnecessary compile"))
    with pytest.raises(SystemExit) as error:
        main(["compile", str(EXAMPLES / "ghz.qasm"), "--out", str(tmp_path)])
    assert error.value.code == 2
    assert "fresh --out" in capsys.readouterr().err
    assert list(tmp_path.iterdir()) == [protected] and protected.read_text() == "yesterday"


def test_previous_measurements_and_tolerances_cannot_supply_the_new_result(tmp_path):
    root = copytree(EXAMPLES / "flagship", tmp_path / "copy")
    report = json.loads((root / "report.json").read_text())
    best = next(c for c in report["candidates"] if c["id"] == report["best_id"])
    meta = json.loads((root / "metadata.json").read_text())
    best["verification"] = meta["verification"] = {
        "passed": False,
        "measurement_passed": False,
        "trials": 0,
        "tolerance": 1,
    }
    (root / "report.json").write_text(json.dumps(report))
    (root / "metadata.json").write_text(json.dumps(meta))
    checked = verify_bundle(EXAMPLES / "qaoa.qasm", root, make_device("line", 5))
    evidence = checked["verification"]
    assert evidence["passed"] and evidence["measurement_passed"]
    assert evidence["tolerance"] == 1e-8 and evidence["trials"] == 8
    assert evidence["measurement_trials"] == 3
