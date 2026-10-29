from airship_dashboard.config import Settings
from airship_dashboard.session import DashboardSession


def test_demo_session_loads():
    settings = Settings(source="demo", sample_hz=4.0)
    session = DashboardSession.load(settings)
    assert len(session.frames) > 100
    assert session.summary.source == "demo"
    assert session.summary.duration_s > 100
    assert session.summary.incident_counts["warning"] + session.summary.incident_counts["critical"] > 0


def test_demo_yaw_is_enu_and_heading_remains_a_compass_bearing():
    from airship_dashboard.demo_data import generate_demo_frames

    for frame in generate_demo_frames(duration_s=5):
        assert frame.attitude.yaw_deg == (90 - frame.navigation.heading_deg) % 360
        assert 0 <= frame.attitude.yaw_deg < 360
