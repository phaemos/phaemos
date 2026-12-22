import math

import pytest

from phaemos_client.nodes import FAULTS, HEALTHY, NODES


def test_the_four_node_types_are_named_after_their_keys():
    assert sorted(NODES) == ["esp32", "nano", "pico_w", "stm32"]
    for key, node in NODES.items():
        assert node.node_type == key


def test_no_node_lists_a_field_twice():
    for node in NODES.values():
        assert len(node.fields) == len(set(node.fields))


def test_the_esp32_carries_every_field_and_forwards_the_stm32_results():
    assert set(NODES["esp32"].fields) == set(HEALTHY)
    assert set(NODES["stm32"].fields) <= set(NODES["esp32"].fields)


def test_every_healthy_range_has_a_positive_spread():
    for field, (mean, sd) in HEALTHY.items():
        assert math.isfinite(mean), field
        assert sd > 0, field


def test_the_faults_are_the_four_the_simulator_offers():
    assert sorted(FAULTS) == ["bearing", "gas", "leak", "overheat"]


def test_every_fault_moves_its_fields_away_from_healthy():
    for name, effects in FAULTS.items():
        assert effects, name
        for field, factor in effects.items():
            assert factor > 1.0, (name, field)


def test_each_fault_shows_on_at_least_one_node():
    for name, effects in FAULTS.items():
        assert any(set(effects) & set(node.fields) for node in NODES.values()), name


def test_nodes_cannot_be_changed_by_accident():
    with pytest.raises(AttributeError):
        NODES["nano"].fields = ()  # type: ignore[misc]
