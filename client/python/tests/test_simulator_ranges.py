"""Every value the simulator generates stays inside the range the API accepts for its field.

The API drops a value outside its range (stored as null and named in quality.dropped_values), so a
simulated reading that leaves it would test something other than what was meant. Simulated readings
only: nothing here comes from a real machine.
"""

import math

import pytest

from phaemos_client.nodes import CIRCULAR, FAULTS, HEALTHY, NODES, NON_NEGATIVE, bounded
from phaemos_client.simulator import readings

# a copy of the ranges the API accepts, from _VALUE_RANGES in backend/app/schemas/telemetry.py. The
# client package cannot import the backend, so a change there has to be made here as well
ACCEPTED: dict[str, tuple[float, float]] = {
    "temperature": (-90.0, 250.0),
    "humidity": (0.0, 100.0),
    "pressure": (300.0, 1100.0),
    "vibration_x": (-160.0, 160.0),
    "vibration_y": (-160.0, 160.0),
    "vibration_z": (-160.0, 160.0),
    "gyro_x": (-2100.0, 2100.0),
    "gyro_y": (-2100.0, 2100.0),
    "gyro_z": (-2100.0, 2100.0),
    "bus_voltage": (0.0, 32.0),
    "current_ma": (-10_000.0, 10_000.0),
    "power_mw": (-100_000.0, 100_000.0),
    "ir_temperature": (-70.0, 380.0),
    "distance_mm": (0.0, 9000.0),
    "gas_level": (0.0, 65_535.0),
    "shaft_angle": (0.0, 360.0),
    "shaft_rpm": (-30_000.0, 30_000.0),
    "sound_level": (0.0, 65_535.0),
    "light_level": (0.0, 65_535.0),
    "contact_temp": (-55.0, 125.0),
    "moisture_level": (0.0, 65_535.0),
    "fft_peak_hz": (0.0, 50_000.0),
    "vib_magnitude": (0.0, 160.0),
}

SEEDS = (1, 2, 3, 5, 8)
COUNT = 1000


def test_every_simulated_field_has_an_accepted_range():
    assert set(HEALTHY) <= set(ACCEPTED)


def test_every_field_that_cannot_be_negative_is_floored():
    # a field whose accepted range starts at zero must be floored or wrapped, however far its mean
    # sits from zero today: a later change to the mean or the spread would otherwise leak through
    starts_at_zero = {field for field in HEALTHY if ACCEPTED[field][0] == 0.0}
    assert starts_at_zero == NON_NEGATIVE | set(CIRCULAR)


@pytest.mark.parametrize("fault", [None, *sorted(FAULTS)])
@pytest.mark.parametrize("node_type", sorted(NODES))
def test_no_reading_leaves_the_accepted_range(node_type, fault):
    if fault and not set(FAULTS[fault]) & set(NODES[node_type].fields):
        pytest.skip(f"the {fault} fault moves no field the {node_type} node carries")
    for seed in SEEDS:
        # a fault ramps to full severity over the run, so every severity from none to full is drawn
        for reading in readings(node_type, "sim-node", COUNT, fault, seed):
            for field in NODES[node_type].fields:
                low, high = ACCEPTED[field]
                assert low <= reading[field] <= high, (node_type, fault, seed, field, reading[field])


def test_the_healthy_shaft_angle_covers_the_whole_turn_and_wraps_without_piling_up():
    angles = [r["shaft_angle"] for r in readings("esp32", "sim-node", 4000, seed=5)]
    assert all(0.0 <= a < 360.0 for a in angles)
    # about 7 in 100 draws fall past an end and wrap round: clamping them would leave a pile at the end
    assert sum(1 for a in angles if a < 10.0) > 20
    assert sum(1 for a in angles if a > 350.0) > 20
    assert angles.count(0.0) + angles.count(360.0) < 5


@pytest.mark.parametrize(
    ("field", "drawn", "kept"),
    [
        ("shaft_angle", -10.0, 350.0),
        ("shaft_angle", 370.5, 10.5),
        ("shaft_angle", 720.0, 0.0),
        ("shaft_angle", 359.9996, 0.0),
        ("shaft_angle", 359.9994, 359.999),
        ("shaft_angle", 45.0, 45.0),
        ("moisture_level", -3.2, 0.0),
        ("moisture_level", -0.5, 0.0),
        ("bus_voltage", -0.001, 0.0),
        ("vib_magnitude", -0.0001, 0.0),
        ("vib_magnitude", -0.0004, 0.0),
        ("vib_magnitude", 0.0812345, 0.081),
        ("gyro_x", -1.25, -1.25),
        ("temperature", -4.0, -4.0),
    ],
)
def test_bounded_wraps_angles_floors_quantities_and_leaves_signed_values(field, drawn, kept):
    got = bounded(field, drawn)
    assert got == pytest.approx(kept, abs=1e-9)
    if kept == 0.0:
        # == and approx treat -0.0 as 0.0, so the sign is checked on its own: a floored value prints as 0.0
        assert math.copysign(1.0, got) == 1.0, got
