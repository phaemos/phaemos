import json

import pytest

from phaemos_client.nodes import FAULTS, HEALTHY, NODES
from phaemos_client.simulator import main, readings


def test_every_node_field_has_a_healthy_range():
    for node in NODES.values():
        assert set(node.fields) <= set(HEALTHY)


def test_every_fault_targets_known_fields():
    for effects in FAULTS.values():
        assert set(effects) <= set(HEALTHY)


def test_healthy_readings_carry_only_the_nodes_fields():
    reading = next(readings("nano", "n1", 1, seed=1))
    assert set(reading) == {"device_id", "node_type", *NODES["nano"].fields, "water_detected"}


def test_bearing_fault_ramps_vibration_up():
    run = list(readings("esp32", "e1", 20, fault="bearing", seed=2))
    assert run[-1]["vib_magnitude"] > 5 * run[0]["vib_magnitude"]
    assert run[-1]["fft_peak_hz"] > 2 * run[0]["fft_peak_hz"]


def test_leak_sets_water_detected_by_the_end():
    run = list(readings("nano", "n1", 30, fault="leak", seed=3))
    assert run[0]["water_detected"] is False
    assert run[-1]["water_detected"] is True


def test_same_seed_same_stream():
    assert list(readings("pico_w", "p", 5, seed=9)) == list(readings("pico_w", "p", 5, seed=9))


def test_unknown_node_is_rejected():
    with pytest.raises(ValueError):
        next(readings("uno", "x", 1))


def test_dry_run_prints_json_lines(capsys):
    main(["--node", "stm32", "--count", "3", "--dry-run", "--seed", "4"])
    lines = capsys.readouterr().out.strip().splitlines()
    assert len(lines) == 3
    assert json.loads(lines[0])["node_type"] == "stm32"


def test_plain_http_to_a_remote_host_is_refused(capsys):
    with pytest.raises(SystemExit):
        main(["--api-url", "http://192.168.1.50:8000", "--api-key", "k", "--count", "1"])
    assert "unencrypted" in capsys.readouterr().err


def test_a_key_is_needed_unless_dry_run(monkeypatch, capsys):
    monkeypatch.delenv("PHAEMOS_API_KEY", raising=False)
    with pytest.raises(SystemExit):
        main(["--count", "1"])
    assert "PHAEMOS_DEVICE_KEY" in capsys.readouterr().err


def test_key_can_come_from_the_environment_and_plain_http_can_be_allowed(monkeypatch, capsys):
    sent = []

    class FakeClient:
        counter = None

        def __init__(self, url, api_key=None, allow_insecure_http=False):
            sent.append((url, api_key, allow_insecure_http))

        def __enter__(self):
            return self

        def __exit__(self, *_):
            pass

        def send_reading(self, reading):
            return {"anomaly_score": 0.1, "is_anomaly": False}

    monkeypatch.setattr("phaemos_client.simulator.PhaemosClient", FakeClient)
    monkeypatch.setenv("PHAEMOS_API_KEY", "from-env")
    main(["--api-url", "http://192.168.1.50:8000", "--allow-insecure-http", "--count", "1"])
    assert sent == [("http://192.168.1.50:8000", "from-env", True)]
    captured = capsys.readouterr()
    assert "WARNING: plain HTTP" in captured.err
    assert "from-env" not in captured.out + captured.err


def test_a_mistyped_key_option_does_not_echo_the_key(capsys):
    for argv in (
        ["--api-ky", "SECRETKEY123"],
        ["--api-keyy=SECRETKEY123"],
        ["--api-key", "SECRETKEY123", "--bogus"],
    ):
        with pytest.raises(SystemExit):
            main(argv + ["--dry-run"])
        err = capsys.readouterr().err
        assert "SECRETKEY123" not in err
        assert "unrecognised option" in err


def test_terminal_escape_codes_from_a_server_are_not_printed(monkeypatch, capsys):
    class Client:
        counter = None

        def __init__(self, *a, **k):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *_):
            pass

        def send_reading(self, reading):
            return {"anomaly_score": "\x1b[31mRED\x1b]0;owned\x07", "is_anomaly": False}

    monkeypatch.setattr("phaemos_client.simulator.PhaemosClient", Client)
    main(["--api-url", "https://x.example", "--api-key", "k", "--count", "1"])
    out = capsys.readouterr().out
    assert "\x1b" not in out and "\x07" not in out
    assert "RED" in out


def test_a_refused_counter_says_so_and_exits_without_server_text(monkeypatch, capsys):
    import httpx

    from phaemos_client.api import ReplayRefused

    class Client:
        counter = None

        def __init__(self, *a, **k):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *_):
            pass

        def send_reading(self, reading):
            request = httpx.Request("POST", "https://x.example/api/v1/telemetry")
            raise ReplayRefused(
                "the API refused this post (409)",
                request=request,
                response=httpx.Response(409, request=request),
            )

    monkeypatch.setattr("phaemos_client.simulator.PhaemosClient", Client)
    with pytest.raises(SystemExit) as caught:
        main(["--api-url", "https://x.example", "--api-key", "k", "--count", "2"])
    assert caught.value.code == 6
    assert "409" in capsys.readouterr().err


def test_simulated_posts_are_stamped_through_the_real_client(monkeypatch, capsys):
    import httpx

    seen = []

    def handler(request):
        seen.append(json.loads(request.content))
        return httpx.Response(201, json={"anomaly_score": 0.1, "is_anomaly": False})

    from phaemos_client import api

    real = api.PhaemosClient.__init__

    def init(self, *a, **k):
        real(self, *a, **k)
        self._http = httpx.Client(
            base_url="https://x.example", transport=httpx.MockTransport(handler), headers={"X-API-Key": "k"}
        )

    monkeypatch.setattr(api.PhaemosClient, "__init__", init)
    main(["--api-url", "https://x.example", "--api-key", "k", "--count", "3", "--interval", "0"])
    assert [b["seq"] for b in seen] == [0, 1, 2]
    assert all("boot" in b and "up" in b for b in seen)


def test_overheat_moves_each_of_its_fields_by_its_own_factor():
    run = list(readings("esp32", "e1", 20, fault="overheat", seed=5))
    healthy = list(readings("esp32", "e1", 20, seed=5))
    # the ramp starts at nothing, so the first reading is exactly a healthy one
    assert run[0] == healthy[0]
    # at full severity a field reads its factor times its healthy mean. The same seed gives the same noise, so
    # faulty minus healthy is exactly the mean times (factor minus 1). Both numbers are written out here, so a
    # change to either fails until this test is changed on purpose
    for field, factor, mean in (
        ("temperature", 1.6, 24.0),
        ("ir_temperature", 2.2, 31.0),
        ("contact_temp", 2.4, 29.0),
        ("current_ma", 1.5, 420.0),
        ("power_mw", 1.5, 2100.0),
    ):
        assert run[-1][field] - healthy[-1][field] == pytest.approx((factor - 1) * mean, abs=0.01), field


def test_bearing_moves_each_of_its_fields_by_its_own_factor():
    # backend/app/services/model_evaluation.py keeps a copy of these factors (BEARING), so a change here fails
    # until this test is changed on purpose, which is the moment to change that copy too
    run = list(readings("esp32", "e1", 20, fault="bearing", seed=5))
    healthy = list(readings("esp32", "e1", 20, seed=5))
    assert run[0] == healthy[0]
    # every reading is rounded to 3 places, so the shift is exact to 0.001. Vibration's healthy mean is
    # small (0.05), so a looser margin would let a factor drift unseen
    for field, factor, mean in (
        ("vibration_x", 12.0, 0.05),
        ("vibration_y", 12.0, 0.05),
        ("vib_magnitude", 10.0, 0.08),
        ("fft_peak_hz", 3.5, 24.2),
        ("sound_level", 1.4, 52.0),
        ("contact_temp", 1.3, 29.0),
    ):
        assert run[-1][field] - healthy[-1][field] == pytest.approx((factor - 1) * mean, abs=0.0015), field


def test_gas_fault_sets_the_gas_alert_by_the_end():
    run = list(readings("esp32", "e1", 20, fault="gas", seed=6))
    healthy = list(readings("esp32", "e1", 20, seed=6))
    assert run[0]["gas_alert"] is False
    assert run[-1]["gas_alert"] is True
    # at full severity the gas level reads five times its healthy mean of 180. The same seed gives the same
    # noise, so the difference from a healthy run is exactly the fault's own shift: 4 x 180
    assert run[-1]["gas_level"] - healthy[-1]["gas_level"] == pytest.approx(4 * 180.0, abs=0.01)
    assert abs(run[-1]["vib_magnitude"] - 0.08) < 0.1


# the fields each fault is meant to move, written out here rather than read from FAULTS, so a fault that
# starts moving another field (or stops moving one) fails until this list is changed on purpose
FAULT_FIELDS = {
    "bearing": {"vibration_x", "vibration_y", "vib_magnitude", "fft_peak_hz", "sound_level", "contact_temp"},
    "overheat": {"temperature", "ir_temperature", "contact_temp", "current_ma", "power_mw"},
    "leak": {"moisture_level", "humidity"},
    "gas": {"gas_level"},
}


def test_each_fault_moves_only_its_own_fields():
    assert set(FAULTS) == set(FAULT_FIELDS)
    # the noise comes from one seeded stream drawn in the same order whatever the fault, so a field the
    # fault does not name must read exactly what a healthy run reads
    for fault, fields in FAULT_FIELDS.items():
        for node_type, node in NODES.items():
            faulty = list(readings(node_type, "n", 10, fault=fault, seed=11))
            healthy = list(readings(node_type, "n", 10, seed=11))
            for field in node.fields:
                if field in fields:
                    assert faulty[-1][field] > healthy[-1][field], (fault, node_type, field)
                else:
                    assert [r[field] for r in faulty] == [r[field] for r in healthy], (
                        fault,
                        node_type,
                        field,
                    )


@pytest.mark.parametrize(
    ("node", "fault", "field", "flag", "threshold", "seed"),
    [
        # this run holds a reading of exactly 600.0, so a flag set at 600 or more fails
        ("esp32", "gas", "gas_level", "gas_alert", 600, 2009),
        # this run holds one at 600.003, so a threshold anywhere from there up fails (600.5 among them)
        ("esp32", "gas", "gas_level", "gas_alert", 600, 11),
        # this run holds 85.0 and 85.056, so a flag set at 85 or more fails and so does a threshold of 85.056
        # or more
        ("nano", "leak", "moisture_level", "water_detected", 85, 8),
    ],
)
def test_each_alarm_flag_is_set_exactly_above_its_threshold(node, fault, field, flag, threshold, seed):
    # a long run sweeps the field through its threshold in small steps (readings land within about one unit
    # either side), so a flag set from any other whole-number threshold disagrees with this one on some
    # reading. The readings at and just above each threshold (see the cases) pin the strict comparison
    run = list(readings(node, "n", 400, fault=fault, seed=seed))
    assert {reading[flag] for reading in run} == {False, True}
    for reading in run:
        assert reading[flag] is (reading[field] > threshold), reading


def test_a_fault_on_a_node_without_its_fields_leaves_it_healthy():
    # the pico_w has no gas sensor, so a gas fault changes nothing it reports
    assert list(readings("pico_w", "p", 5, fault="gas", seed=7)) == list(readings("pico_w", "p", 5, seed=7))


def test_unknown_fault_is_rejected():
    with pytest.raises(ValueError, match="unknown fault"):
        next(readings("esp32", "x", 1, fault="melt"))


@pytest.mark.parametrize("value", ["-1", "-0.5", "nan", "inf", "soon"])
def test_a_bad_interval_is_refused_before_anything_is_sent(value, monkeypatch, capsys):
    def no_client(*a, **k):
        raise AssertionError("no client is made for a bad interval")

    monkeypatch.setattr("phaemos_client.simulator.PhaemosClient", no_client)
    with pytest.raises(SystemExit) as caught:
        main(["--api-url", "https://x.example", "--api-key", "k", "--count", "2", f"--interval={value}"])
    assert caught.value.code == 2
    assert "--interval" in capsys.readouterr().err


def test_a_zero_interval_is_allowed(capsys):
    main(["--count", "1", "--interval", "0", "--dry-run"])
    assert capsys.readouterr().out.count("\n") == 1


def test_a_reply_that_is_not_json_ends_with_one_line_and_exit_1_like_phaemosctl(monkeypatch, capsys):
    import httpx

    from phaemos_client import api

    def handler(request):
        return httpx.Response(200, text="<html>captive portal</html>")

    real = api.PhaemosClient.__init__

    def init(self, *a, **k):
        real(self, *a, **k)
        self._http = httpx.Client(base_url="https://x.example", transport=httpx.MockTransport(handler))

    monkeypatch.setattr(api.PhaemosClient, "__init__", init)
    with pytest.raises(SystemExit) as caught:
        main(["--api-url", "https://x.example", "--api-key", "k", "--count", "1"])
    # phaemosctl exits 1 for the same failure (an answer nobody expected, see the exit code table)
    assert caught.value.code == 1
    err = capsys.readouterr().err
    assert "not the JSON" in err
    assert "Traceback" not in err


# phaemosctl reads an over-long 2xx reply as an answer nobody expected (1) and cuts an over-long error reply,
# keeping its status's own code
@pytest.mark.parametrize(("status", "code"), [(200, 1), (201, 1), (401, 3), (404, 5), (503, 8)])
def test_an_over_long_reply_ends_with_the_exit_code_phaemosctl_gives(status, code, monkeypatch, capsys):
    import httpx

    from phaemos_client import api

    body = b"x" * (api.MAX_REPLY_BYTES + 10)

    def handler(request):
        return httpx.Response(status, content=body)

    real = api.PhaemosClient.__init__

    def init(self, *a, **k):
        real(self, *a, **k)
        self._http = httpx.Client(base_url="https://x.example", transport=httpx.MockTransport(handler))

    monkeypatch.setattr(api.PhaemosClient, "__init__", init)
    with pytest.raises(SystemExit) as caught:
        main(["--api-url", "https://x.example", "--api-key", "k", "--count", "1"])
    assert caught.value.code == code
    err = capsys.readouterr().err
    assert str(status) in err and "longer than" in err
    # phaemosctl says "unexpected answer" for exit code 1 alone and names any other status
    assert ("unexpected answer" in err) is (code == 1), err
    assert "Traceback" not in err
