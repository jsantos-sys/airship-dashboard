"""Configuration-only MAVLink tests: no network, receiver or optional imports."""

import math
import os
from pathlib import Path
import subprocess
import sys
import textwrap
import tomllib

import pytest

from airship_dashboard.config import Settings


ROOT = Path(__file__).resolve().parents[1]
TIMEOUT_FIELDS = (
    "mavlink_heartbeat_timeout_s", "mavlink_attitude_timeout_s",
    "mavlink_position_timeout_s", "mavlink_gps_timeout_s",
    "mavlink_battery_timeout_s", "mavlink_system_timeout_s", "mavlink_hud_timeout_s",
)
CAPACITIES = {
    "mavlink_history_limit": 10000, "mavlink_route_limit": 10000,
    "mavlink_incident_limit": 10000, "mavlink_receive_queue_limit": 4096,
}


@pytest.fixture(autouse=True)
def clean_airship_environment(monkeypatch):
    for name in tuple(os.environ):
        if name.startswith("AIRSHIP_"):
            monkeypatch.delenv(name)


def test_default_settings_preserve_playback_and_define_separate_udp_configuration():
    settings = Settings()
    assert Settings.from_env() == settings
    assert settings.source == "demo"
    assert (settings.host, settings.port, settings.sample_hz) == ("127.0.0.1", 8000, 4)
    assert settings.playback_speed == 1
    assert settings.battery_capacity_wh == 480
    assert settings.ros_store == "latest"
    assert (settings.mavlink_udp_address, settings.mavlink_udp_port) == ("127.0.0.1", 14550)
    assert (settings.mavlink_system_id, settings.mavlink_component_id, settings.mavlink_battery_id) == (1, 1, 0)
    assert settings.mavlink_publish_hz == 4
    assert settings.mavlink_heartbeat_timeout_s == 5
    assert settings.mavlink_attitude_timeout_s == settings.mavlink_position_timeout_s == settings.mavlink_hud_timeout_s == 2
    assert settings.mavlink_gps_timeout_s == settings.mavlink_battery_timeout_s == settings.mavlink_system_timeout_s == 5
    assert (settings.mavlink_history_limit, settings.mavlink_route_limit,
            settings.mavlink_incident_limit, settings.mavlink_receive_queue_limit) == (2400, 2000, 1000, 256)


@pytest.mark.parametrize("source", ["demo", "rosbag", "mavlink"])
def test_supported_sources_are_configuration_values(source, monkeypatch):
    assert Settings(source=source).source == source
    monkeypatch.setenv("AIRSHIP_SOURCE", f"  {source.upper()}  ")
    assert Settings.from_env().source == source


@pytest.mark.parametrize("source", ["", "unknown", "DEMO", None, 1])
def test_unknown_or_mistyped_direct_sources_are_rejected(source):
    with pytest.raises(ValueError, match="source"):
        Settings(source=source)


def test_all_mavlink_environment_overrides_are_read(monkeypatch):
    values = {
        "mavlink_udp_address": "192.0.2.10", "mavlink_udp_port": 15050,
        "mavlink_system_id": 42, "mavlink_component_id": 191, "mavlink_battery_id": 2,
        "mavlink_heartbeat_timeout_s": 8.5, "mavlink_attitude_timeout_s": 1.5,
        "mavlink_position_timeout_s": 3.5, "mavlink_gps_timeout_s": 6.5,
        "mavlink_battery_timeout_s": 7.5, "mavlink_system_timeout_s": 9.5,
        "mavlink_hud_timeout_s": 2.5, "mavlink_publish_hz": 10.0,
        "mavlink_history_limit": 100, "mavlink_route_limit": 90,
        "mavlink_incident_limit": 80, "mavlink_receive_queue_limit": 70,
    }
    for field, value in values.items():
        monkeypatch.setenv(f"AIRSHIP_{field.upper()}", str(value))
    monkeypatch.setenv("AIRSHIP_SOURCE", "mavlink")
    settings = Settings.from_env()
    assert settings.source == "mavlink"
    for field, value in values.items():
        assert getattr(settings, field) == value
    assert (settings.port, settings.sample_hz) == (8000, 4)


def test_http_udp_and_publication_settings_are_independent(monkeypatch):
    monkeypatch.setenv("AIRSHIP_HOST", "localhost")
    monkeypatch.setenv("AIRSHIP_PORT", "8088")
    monkeypatch.setenv("AIRSHIP_SAMPLE_HZ", "7")
    settings = Settings.from_env()
    assert (settings.host, settings.port, settings.sample_hz) == ("localhost", 8088, 7)
    assert (settings.mavlink_udp_address, settings.mavlink_udp_port,
            settings.mavlink_publish_hz) == ("127.0.0.1", 14550, 4)
    # UDP and HTTP may use the same numeric port: they are different protocols.
    assert Settings(port=14550, mavlink_udp_port=14550).port == 14550


@pytest.mark.parametrize("address", ["127.0.0.1", "0.0.0.0", "192.0.2.10", "::1"])
def test_numeric_udp_addresses_do_not_need_dns(address):
    assert Settings(mavlink_udp_address=address).mavlink_udp_address == address


@pytest.mark.parametrize("address", ["", "localhost", "127.0.0.999", "127.0.0.1:14550", None, 1])
def test_invalid_udp_addresses_are_rejected(address):
    with pytest.raises(ValueError, match="mavlink_udp_address"):
        Settings(mavlink_udp_address=address)


@pytest.mark.parametrize("field", ["port", "mavlink_udp_port"])
@pytest.mark.parametrize("value", [0, -1, 65536, True, 1.5, "14550", None])
def test_ports_require_nonzero_unsigned_16_bit_integers(field, value):
    with pytest.raises(ValueError, match=field):
        Settings(**{field: value})


@pytest.mark.parametrize("port", [1, 65535])
def test_port_boundaries_are_valid(port):
    assert Settings(port=port, mavlink_udp_port=port).mavlink_udp_port == port


@pytest.mark.parametrize("field,minimum", [("mavlink_system_id", 1), ("mavlink_component_id", 1),
                                         ("mavlink_battery_id", 0)])
def test_id_boundaries_are_valid(field, minimum):
    for value in (minimum, 255):
        assert getattr(Settings(**{field: value}), field) == value


@pytest.mark.parametrize("field", ["mavlink_system_id", "mavlink_component_id", "mavlink_battery_id"])
@pytest.mark.parametrize("value", [-1, 256, True, 1.5, "1", None])
def test_invalid_ids_are_rejected(field, value):
    with pytest.raises(ValueError, match=field):
        Settings(**{field: value})


@pytest.mark.parametrize("field", ["mavlink_system_id", "mavlink_component_id"])
def test_vehicle_selection_does_not_use_broadcast_ids(field):
    with pytest.raises(ValueError, match=field):
        Settings(**{field: 0})


@pytest.mark.parametrize("field", TIMEOUT_FIELDS)
@pytest.mark.parametrize("value", [0, -1, math.nan, math.inf, -math.inf, True, "2", None, 10**400])
def test_timeouts_require_finite_positive_numbers(field, value):
    with pytest.raises(ValueError, match=field):
        Settings(**{field: value})


@pytest.mark.parametrize("field", TIMEOUT_FIELDS)
def test_timeouts_accept_positive_fractional_seconds(field):
    assert getattr(Settings(**{field: 0.25}), field) == 0.25


@pytest.mark.parametrize("value", [0, -1, 100.1, math.nan, math.inf, True, "4", None])
def test_publication_frequency_is_finite_positive_and_capped(value):
    with pytest.raises(ValueError, match="mavlink_publish_hz"):
        Settings(mavlink_publish_hz=value)


@pytest.mark.parametrize("value", [0.25, 4, 100])
def test_valid_publication_frequencies(value):
    assert Settings(mavlink_publish_hz=value).mavlink_publish_hz == value


@pytest.mark.parametrize("field,maximum", CAPACITIES.items())
def test_retention_limits_have_nonzero_bounded_capacity(field, maximum):
    for value in (1, maximum):
        assert getattr(Settings(**{field: value}), field) == value
    for value in (0, -1, maximum + 1, 1.5, True, None):
        with pytest.raises(ValueError, match=field):
            Settings(**{field: value})


@pytest.mark.parametrize("name,value,match", [
    ("AIRSHIP_PORT", "abc", "AIRSHIP_PORT"),
    ("AIRSHIP_MAVLINK_UDP_PORT", "1.5", "AIRSHIP_MAVLINK_UDP_PORT"),
    ("AIRSHIP_MAVLINK_SYSTEM_ID", "", "AIRSHIP_MAVLINK_SYSTEM_ID"),
    ("AIRSHIP_MAVLINK_BATTERY_ID", "256", "mavlink_battery_id"),
    ("AIRSHIP_MAVLINK_HEARTBEAT_TIMEOUT_S", "nan", "mavlink_heartbeat_timeout_s"),
    ("AIRSHIP_MAVLINK_POSITION_TIMEOUT_S", "0", "mavlink_position_timeout_s"),
    ("AIRSHIP_MAVLINK_PUBLISH_HZ", "inf", "mavlink_publish_hz"),
    ("AIRSHIP_MAVLINK_HISTORY_LIMIT", "10001", "mavlink_history_limit"),
    ("AIRSHIP_MAVLINK_RECEIVE_QUEUE_LIMIT", "false", "AIRSHIP_MAVLINK_RECEIVE_QUEUE_LIMIT"),
    ("AIRSHIP_SOURCE", "invalid", "source"),
])
def test_invalid_environment_values_have_actionable_errors(monkeypatch, name, value, match):
    monkeypatch.setenv(name, value)
    with pytest.raises(ValueError, match=match):
        Settings.from_env()


def test_explicit_validation_after_legacy_mutable_overrides():
    settings = Settings()
    settings.mavlink_udp_port = 0
    with pytest.raises(ValueError, match="mavlink_udp_port"):
        settings.validate()


def test_example_environment_is_complete_and_parses_without_dotenv(monkeypatch):
    names = set()
    for line in (ROOT / ".env.example").read_text().splitlines():
        if line.startswith("AIRSHIP_"):
            name, value = line.split("=", 1)
            names.add(name)
            monkeypatch.setenv(name, value)
    settings = Settings.from_env()
    for name in Settings.__dataclass_fields__:
        if name.startswith("mavlink_"):
            assert f"AIRSHIP_{name.upper()}" in names
    assert settings == Settings()


def test_pymavlink_is_declared_only_in_optional_extra():
    project = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]
    assert any(value.startswith("pymavlink") for value in project["optional-dependencies"]["mavlink"])
    assert not any(value.startswith("pymavlink") for value in project["dependencies"])
    assert "pymavlink" not in (ROOT / "requirements.txt").read_text()


@pytest.mark.parametrize("source", ["demo", "rosbag", "mavlink"])
def test_configuration_does_not_import_optional_library_or_open_sockets(source):
    code = textwrap.dedent("""
        import builtins
        import socket
        import sys
        original_import = builtins.__import__
        def guarded_import(name, *args, **kwargs):
            if name == 'pymavlink' or name.startswith('pymavlink.'):
                raise AssertionError('Configuration must not import pymavlink')
            return original_import(name, *args, **kwargs)
        def forbidden_socket(*args, **kwargs):
            raise AssertionError('Configuration must not open sockets')
        builtins.__import__ = guarded_import
        socket.socket = forbidden_socket
        from airship_dashboard.config import Settings
        assert Settings(source=sys.argv[1]).source == sys.argv[1]
    """)
    result = subprocess.run([sys.executable, "-c", code, source], cwd=ROOT,
                            capture_output=True, text=True, timeout=10)
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.parametrize("source", ["demo", "rosbag"])
def test_playback_modes_load_without_optional_mavlink_dependency(source):
    code = textwrap.dedent("""
        import builtins
        import sys
        original_import = builtins.__import__
        def guarded_import(name, *args, **kwargs):
            if name == 'pymavlink' or name.startswith('pymavlink.'):
                raise AssertionError('Playback must not import pymavlink')
            return original_import(name, *args, **kwargs)
        builtins.__import__ = guarded_import
        from pathlib import Path
        from types import SimpleNamespace
        from unittest.mock import patch
        from airship_dashboard.config import Settings
        from airship_dashboard.models import MetadataSummary, TelemetryFrame
        from airship_dashboard.mavlink_receiver import MavlinkUdpReceiver
        from airship_dashboard.session import DashboardSession
        source = sys.argv[1]
        if source == 'demo':
            session = DashboardSession.load(Settings(source=source))
        else:
            frame = TelemetryFrame(timestamp_utc='2026-10-29T12:00:00+00:00',
                elapsed_s=0, source='rosbag', session_id='ROS-TEST', sequence=0)
            result = SimpleNamespace(frames=[frame], warnings=[])
            with patch('airship_dashboard.session.load_rosbag_frames', return_value=result), \
                 patch('airship_dashboard.session.parse_metadata', return_value=MetadataSummary()):
                session = DashboardSession.load(Settings(source=source, bag_dir=Path('simulated-bag')))
        assert session.summary.source == source
        assert session.frames
    """)
    result = subprocess.run([sys.executable, "-c", code, source], cwd=ROOT,
                            capture_output=True, text=True, timeout=10)
    assert result.returncode == 0, result.stdout + result.stderr


def test_playback_loader_rejects_mavlink_before_loading_any_data(monkeypatch):
    from airship_dashboard import session

    def unexpected_load(*args, **kwargs):
        raise AssertionError("Configuration-only MAVLink must not load playback data")

    for name in ("load_rules", "generate_demo_frames", "load_rosbag_frames"):
        monkeypatch.setattr(session, name, unexpected_load)
    with pytest.raises(ValueError, match="live acquisition is not implemented"):
        session.DashboardSession.load(Settings(source="mavlink"))
