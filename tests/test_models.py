from withings_garmin_sync.models import parse_group

from .conftest import group


def test_parse_group_maps_all_fields():
    w = parse_group(group(1, 1_750_000_000), "Europe/Berlin", 1.80)
    assert w.weight_kg == 80.5
    assert w.fat_percent == 20.5
    assert w.muscle_mass_kg == 61.0
    assert w.bone_mass_kg == 3.2
    assert w.hydration_percent == 55.9  # 45 kg of 80.5 kg
    assert w.bmi == 24.8
    assert w.when.utcoffset() is not None and w.when.timestamp() == 1_750_000_000
    assert w.when.tzinfo.key == "Europe/Berlin"


def test_parse_group_without_height_or_composition():
    grp = {"grpid": 2, "attrib": 0, "date": 1_750_000_000, "category": 1,
           "measures": [{"value": 7234, "type": 1, "unit": -2}]}
    w = parse_group(grp, None, None)
    assert w.weight_kg == 72.34 and w.bmi is None and w.fat_percent is None


def test_parse_group_rejects_ambiguous_objective_and_weightless():
    assert parse_group(group(3, 1, attrib=1), None, None) is None
    assert parse_group(group(4, 1, category=2), None, None) is None
    assert parse_group({"grpid": 5, "date": 1, "measures": [{"value": 60, "type": 11, "unit": 0}]}, None, None) is None


def test_parse_group_drops_implausible_values():
    grp = group(6, 1_750_000_000)
    grp["measures"].append({"value": 99999, "type": 226, "unit": 0})
    assert parse_group(grp, None, None).basal_met_kcal is None
