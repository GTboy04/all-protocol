from benchmarks.server import Records


def test_raw_stream_bounds_memory_and_reports_every_overwrite():
    records = Records(2)
    for number in range(5):
        records.add({"number": number})
    assert records.export() == {"recorded": 5, "overwritten": 3,
                                "records": [{"number": 3}, {"number": 4}]}
    exported = records.export()
    records.add({"number": 5})
    assert exported["records"] == [{"number": 3}, {"number": 4}]
