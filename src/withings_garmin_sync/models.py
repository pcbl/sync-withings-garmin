"""Weigh-in model and the Withings -> Garmin field mapping."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from . import withings as w

# Withings "attrib" values we refuse: 1 = the scale could not tell which user
# stepped on it, 4 = value typed in while creating the account.
_REJECTED_ATTRIBS = {1, 4}


@dataclass(frozen=True)
class WeighIn:
    grpid: int
    when: datetime  # timezone-aware, in the user's Withings timezone
    weight_kg: float
    fat_percent: float | None = None
    hydration_percent: float | None = None
    bone_mass_kg: float | None = None
    muscle_mass_kg: float | None = None
    visceral_fat_rating: float | None = None
    basal_met_kcal: float | None = None
    metabolic_age: float | None = None
    bmi: float | None = None

    def summary(self) -> str:
        parts = [f"{self.weight_kg:.2f} kg"]
        if self.fat_percent is not None:
            parts.append(f"fat {self.fat_percent:.1f}%")
        if self.muscle_mass_kg is not None:
            parts.append(f"muscle {self.muscle_mass_kg:.1f} kg")
        if self.bmi is not None:
            parts.append(f"BMI {self.bmi:.1f}")
        return f"{self.when:%Y-%m-%d %H:%M %Z}: " + ", ".join(parts)


def _tz(name: str | None):
    if name:
        try:
            return ZoneInfo(name)
        except (ZoneInfoNotFoundError, ValueError):
            pass
    return timezone.utc


def _within(value: float | None, low: float, high: float) -> float | None:
    """Drop implausible values rather than send nonsense to Garmin."""
    return value if value is not None and low <= value <= high else None


def parse_group(grp: dict[str, Any], tz_name: str | None, height_m: float | None) -> WeighIn | None:
    """Convert one Withings measure group into a WeighIn, or None if not usable."""
    if grp.get("category", 1) != 1 or grp.get("attrib") in _REJECTED_ATTRIBS:
        return None
    values: dict[int, float] = {}
    for m in grp.get("measures") or []:
        try:
            values[int(m["type"])] = float(m["value"]) * 10 ** int(m["unit"])
        except (KeyError, TypeError, ValueError):
            continue

    weight = _within(values.get(w.MEAS_WEIGHT), 20, 400)
    if weight is None:
        return None

    hydration_kg = values.get(w.MEAS_HYDRATION)
    hydration_pct = hydration_kg / weight * 100 if hydration_kg is not None else None
    bmi = weight / height_m**2 if height_m else None

    def r(value: float | None, digits: int) -> float | None:
        return round(value, digits) if value is not None else None

    return WeighIn(
        grpid=int(grp["grpid"]),
        when=datetime.fromtimestamp(int(grp["date"]), tz=_tz(tz_name)),
        weight_kg=round(weight, 2),
        fat_percent=r(_within(values.get(w.MEAS_FAT_RATIO), 1, 80), 1),
        hydration_percent=r(_within(hydration_pct, 10, 90), 1),
        bone_mass_kg=r(_within(values.get(w.MEAS_BONE_MASS), 0.3, 15), 2),
        muscle_mass_kg=r(_within(values.get(w.MEAS_MUSCLE_MASS), 5, 200), 2),
        visceral_fat_rating=r(_within(values.get(w.MEAS_VISCERAL_FAT), 0, 60), 1),
        basal_met_kcal=r(_within(values.get(w.MEAS_BMR), 500, 6000), 0),
        metabolic_age=r(_within(values.get(w.MEAS_METABOLIC_AGE), 5, 120), 0),
        bmi=r(_within(bmi, 8, 90), 1),
    )
