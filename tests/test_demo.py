from airship_dashboard.config import Settings
from airship_dashboard.session import DashboardSession


def test_demo_session_loads():
    settings = Settings(source="demo", sample_hz=4.0)
    session = DashboardSession.load(settings)
    assert len(session.frames) > 100
    assert session.summary.source == "demo"
    assert session.summary.duration_s > 100
    assert session.summary.incident_counts["warning"] + session.summary.incident_counts["critical"] > 0
