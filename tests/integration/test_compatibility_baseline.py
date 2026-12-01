"""Check current codecs against fixed configuration files from the S0 baseline."""

from dataclasses import replace
import json
from pathlib import Path

import pytest

from all_protocol.application.scenario_model import PointRef, extension_digest
from all_protocol.database import SQLITE_HEADER, decode_project_database
from all_protocol.point_tables import export_points_csv, export_table_json, import_points_csv, import_table_json
from all_protocol.project import ProjectFile, SERVER_CODECS, project_record, project_simulators
from all_protocol.storage import RtuServerStorage, S7ServerStorage, ServerStorage, UaServerStorage


FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "compatibility"
STORAGE = {"modbus-tcp": ServerStorage, "s7": S7ServerStorage, "modbus-rtu": RtuServerStorage, "opcua": UaServerStorage}


@pytest.mark.parametrize("version", (9, 10))
@pytest.mark.parametrize("extension", ("json", "allprotocol"))
def test_project_preserves_configuration_on_sqlite_save_as(tmp_path, version, extension):
    original = FIXTURES / f"project-v{version}.{extension}"
    baseline = original.read_bytes()
    golden = json.loads((FIXTURES / f"project-v{version}.json").read_bytes())
    file = ProjectFile()
    project = file.open(original)

    assert [device.profile.protocol for device in project.devices] == list(STORAGE)
    assert [table.device_id for table in project.point_tables] == [device.id for device in project.devices]
    assert project.layout.selection == ("table", "table-opcua")
    assert project.ua.points[0].initial == 18446744073709551615
    assert project.point_tables[-1].points[0].engineering_text(18446744073709551615) == "18446744073709551615"
    tcp = project_simulators(project)[0].plan
    scene, = tcp.stations[0].extensions
    rule, = scene.rules
    assert scene.checked_digest == extension_digest(scene)
    if version == 9:
        assert project.simulators is None
        assert rule.op == "eq" and rule.source == PointRef("HR", 0)
        assert rule.steps[0].values[0].value == 12
    else:
        assert [item.id for item in project.simulators] == [f"sim-{protocol}" for protocol in STORAGE]
        assert rule.op == "always" and rule.source is None
        assert rule.steps[0].values[0].value_source == PointRef("HR", 0)
    assert json.loads(json.dumps(project_record(project))) == golden

    destination = tmp_path / "saved.allprotocol"
    file.save(project, destination)
    output = destination.read_bytes()
    assert output.startswith(SQLITE_HEADER)
    assert decode_project_database(output) == golden
    assert ProjectFile().open(destination) == project
    assert original.read_bytes() == baseline


@pytest.mark.parametrize("protocol", STORAGE)
def test_standalone_plan_roundtrip_through_local_sqlite(tmp_path, protocol):
    original = json.loads((FIXTURES / f"{protocol}-plan.json").read_bytes())
    encode, decode = SERVER_CODECS[protocol]
    plan = decode(original)
    storage = STORAGE[protocol](tmp_path)
    storage.save_plan(plan)
    loaded = STORAGE[protocol](tmp_path).load_plan()
    assert loaded == plan
    assert json.loads(json.dumps(encode(loaded))) == original


@pytest.mark.parametrize("protocol", STORAGE)
def test_point_exchange_preserves_values_and_assigns_ids_per_import(protocol):
    json_contents = (FIXTURES / f"{protocol}-table.json").read_text(encoding="utf-8")
    raw_table = json.loads(json_contents)["table"]
    csv_contents = (FIXTURES / f"{protocol}-points.csv").read_bytes().decode("utf-8")
    baseline, = import_points_csv(csv_contents, protocol)
    assert baseline.id == f"point-{protocol}"
    assert baseline.description == '说明含逗号,引号"及\n换行'
    assert import_points_csv(export_points_csv((baseline,)), protocol) == (baseline,)

    csv_copy, = import_points_csv(csv_contents, protocol, fresh_ids=True)
    assert csv_copy.id != baseline.id and replace(csv_copy, id=baseline.id) == baseline

    imported = import_table_json(json_contents, protocol, "new-device")
    assert imported.device_id == "new-device"
    assert imported.id != raw_table["id"]
    point, = imported.points
    assert point.id != baseline.id and replace(point, id=baseline.id) == baseline
    assert imported.interval_ms == 750 and imported.stale_after_ms == 4500
    reimported = import_table_json(export_table_json(imported, protocol), protocol, "second-device")
    assert reimported.device_id == "second-device" and reimported.id != imported.id
    assert replace(reimported, id=imported.id, device_id=imported.device_id,
                   points=(replace(reimported.points[0], id=point.id),)) == imported
