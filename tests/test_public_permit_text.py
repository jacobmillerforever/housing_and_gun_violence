import gzip
import json
import struct
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "sites/chicago-land"))
import build_city_evidence as city
from permit_text import public_permit_description


@pytest.mark.parametrize("number", [
    "(312) 555-0101", "312555-0101", "+1-312-555-0101 ext. 12",
    "1 (312) 555.0101", "312 555 0101", "312\u2011555\u20110101", "3125550101", "555-0101",
])
def test_contact_redaction(number):
    description = f"Call {number} for inspection. Keep permit 100123456."
    expected = "Call [phone redacted] for inspection. Keep permit 100123456."
    assert public_permit_description(description) == expected
    assert public_permit_description(expected) == expected


def test_construction_references():
    for description in (
        "Case 17AB1234567 2019-02. Fee paid.",
        "Under BACP #18885550101, land trust 8005550102, for permit 3125550103.",
        "Parcel 12-34-567-890-1234. Replace 3 fixtures.",
        "Work only 4035550101 job 123456789.", None, "",
    ):
        assert public_permit_description(description) == description


@pytest.mark.parametrize("facet", ["permits", "map-permits"])
def test_released_permit_pack(monkeypatch, tmp_path, facet):
    plot = "plot_" + "a" * 20
    row = ["2020-02-10", "3125550111", "New construction",
           "Replace windows. Contact (312)555-0101 for inspection.", "city", "member parcel number"]
    monkeypatch.setattr(city, "OUTPUT", tmp_path)
    monkeypatch.setattr(city, "geographic_permits" if facet == "map-permits" else "permits",
                        lambda *_: [(plot, [row])])
    city.public_facet(None, facet, "a", False, None)
    packed = (tmp_path / "citywide/evidence" / facet / "a.pack").read_bytes()
    offsets = struct.unpack("<257I", packed[:1028])
    index = int("aa", 16)
    records = json.loads(gzip.decompress(packed[offsets[index]:offsets[index + 1]]))
    assert records[plot] == [[*row[:3], "Replace windows. Contact [phone redacted] for inspection.", *row[4:]]]
