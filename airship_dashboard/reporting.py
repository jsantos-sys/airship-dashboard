"""PDF engineering report generation using the open-source ReportLab toolkit."""

from __future__ import annotations

from pathlib import Path
from typing import Iterable

from reportlab.lib import colors
from reportlab.lib.enums import TA_LEFT
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
from reportlab.lib.units import mm
from reportlab.platypus import Image, KeepTogether, Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

from .models import Incident, SessionSummary, TelemetryFrame


NAVY = colors.HexColor("#07509B")
SKY = colors.HexColor("#43A9E0")
INK = colors.HexColor("#17364F")
MUTED = colors.HexColor("#5C7284")
LINE = colors.HexColor("#D9E5EC")
AMBER = colors.HexColor("#C57C00")
RED = colors.HexColor("#B42318")


def _fmt(value, digits: int = 2, suffix: str = "") -> str:
    if value is None:
        return "N/A"
    if isinstance(value, (int, float)):
        return f"{value:.{digits}f}{suffix}"
    return str(value)


def _metric_row(label: str, stats: dict | None, unit: str) -> list[str]:
    stats = stats or {}
    return [label, _fmt(stats.get("min"), 2, unit), _fmt(stats.get("mean"), 2, unit), _fmt(stats.get("max"), 2, unit)]


def build_pdf_report(frames: list[TelemetryFrame], incidents: list[Incident], summary: SessionSummary, output_path: Path, logo_path: Path | None = None) -> Path:
    """Generate a concise post-test report suitable for engineering review."""

    output_path.parent.mkdir(parents=True, exist_ok=True)
    doc = SimpleDocTemplate(
        str(output_path),
        pagesize=A4,
        rightMargin=17 * mm,
        leftMargin=17 * mm,
        topMargin=16 * mm,
        bottomMargin=16 * mm,
        title=f"AIRSHIP Flight-Test Report - {summary.session_id}",
        author="Trisolaris Advanced Technologies, Lda.",
    )
    styles = getSampleStyleSheet()
    title_style = ParagraphStyle("TitleAIRSHIP", parent=styles["Title"], fontName="Helvetica-Bold", fontSize=20, leading=24, textColor=NAVY, alignment=TA_LEFT, spaceAfter=4 * mm)
    h1 = ParagraphStyle("H1AIRSHIP", parent=styles["Heading2"], fontName="Helvetica-Bold", fontSize=12, leading=15, textColor=NAVY, spaceBefore=4 * mm, spaceAfter=2 * mm)
    body = ParagraphStyle("BodyAIRSHIP", parent=styles["BodyText"], fontName="Helvetica", fontSize=8.7, leading=12, textColor=INK)
    small = ParagraphStyle("SmallAIRSHIP", parent=body, fontSize=7.5, leading=10, textColor=MUTED)
    warning = ParagraphStyle("WarningAIRSHIP", parent=body, backColor=colors.HexColor("#FFF4E5"), borderColor=colors.HexColor("#F5C06A"), borderWidth=0.6, borderPadding=7, textColor=INK)

    story = []
    if logo_path and logo_path.exists():
        story.append(Image(str(logo_path), width=72 * mm, height=36 * mm, kind="proportional"))
        story.append(Spacer(1, 2 * mm))
    story.append(Paragraph("AIRSHIP Engineering Flight-Test Report", title_style))
    story.append(Paragraph(f"Session <b>{summary.session_id}</b> | Source: {summary.source.upper()} | Duration: {_fmt(summary.duration_s, 1, ' s')} | Samples: {summary.sample_count}", body))
    story.append(Spacer(1, 3 * mm))
    story.append(Paragraph(summary.disclaimer or "Engineering telemetry report.", warning))

    story.append(Paragraph("Session overview", h1))
    overview = [
        ["Started (UTC)", summary.started_utc],
        ["Ended (UTC)", summary.ended_utc],
        ["Nominal sample rate", _fmt(summary.nominal_rate_hz, 2, " Hz")],
        ["Critical incidents", str(summary.incident_counts.get("critical", 0))],
        ["Warning incidents", str(summary.incident_counts.get("warning", 0))],
        ["RosBag messages", str(summary.metadata.message_count or "N/A")],
        ["Active topics", str(summary.metadata.active_topic_count)],
    ]
    table = Table(overview, colWidths=[52 * mm, 118 * mm], hAlign="LEFT")
    table.setStyle(TableStyle([
        ("FONT", (0, 0), (-1, -1), "Helvetica", 8),
        ("TEXTCOLOR", (0, 0), (0, -1), MUTED),
        ("TEXTCOLOR", (1, 0), (1, -1), INK),
        ("BACKGROUND", (0, 0), (-1, -1), colors.HexColor("#F8FBFD")),
        ("GRID", (0, 0), (-1, -1), 0.35, LINE),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("TOPPADDING", (0, 0), (-1, -1), 6),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 6),
        ("LEFTPADDING", (0, 0), (-1, -1), 7),
    ]))
    story.append(table)

    story.append(Paragraph("General flight results", h1))
    metrics = summary.metrics
    results = [["Parameter", "Minimum", "Mean", "Maximum"]]
    results += [
        _metric_row("MSL altitude", metrics.get("altitude_msl_m"), " m"),
        _metric_row("Groundspeed", metrics.get("groundspeed_mps"), " m/s"),
        _metric_row("Airspeed", metrics.get("airspeed_mps"), " m/s"),
        _metric_row("Battery voltage", metrics.get("battery_voltage_v"), " V"),
        _metric_row("Battery current", metrics.get("battery_current_a"), " A"),
        _metric_row("Battery remaining", metrics.get("battery_remaining_pct"), " %"),
        _metric_row("ESC temperature", metrics.get("esc_temperature_c"), " C"),
        _metric_row("Maximum vibration", metrics.get("max_vibration_mps2"), " m/s2"),
        _metric_row("Cross-track error", metrics.get("cross_track_error_m"), " m"),
        _metric_row("Communication drop", metrics.get("communication_drop_pct"), " %"),
    ]
    results_table = Table(results, colWidths=[55 * mm, 36 * mm, 36 * mm, 36 * mm], repeatRows=1)
    results_table.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, 0), NAVY),
        ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
        ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
        ("FONTNAME", (0, 1), (-1, -1), "Helvetica"),
        ("FONTSIZE", (0, 0), (-1, -1), 7.5),
        ("GRID", (0, 0), (-1, -1), 0.35, LINE),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("ALIGN", (1, 1), (-1, -1), "CENTER"),
        ("TOPPADDING", (0, 0), (-1, -1), 5),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 5),
        ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, colors.HexColor("#F8FBFD")]),
    ]))
    story.append(results_table)

    story.append(Paragraph("Incidents requiring review", h1))
    incident_rows = [["Time", "Severity", "Subsystem", "Incident", "Peak / state"]]
    for incident in incidents[:24]:
        incident_rows.append([
            _fmt(incident.started_s, 1, " s"),
            incident.severity.upper(),
            incident.subsystem,
            incident.title,
            _fmt(incident.peak_value, 2, f" {incident.unit}" if incident.unit else ""),
        ])
    if len(incident_rows) == 1:
        incident_rows.append(["-", "-", "-", "No threshold incidents detected", "-"])
    incident_table = Table(incident_rows, colWidths=[20 * mm, 23 * mm, 30 * mm, 70 * mm, 27 * mm], repeatRows=1)
    incident_table.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, 0), SKY),
        ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
        ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
        ("FONTSIZE", (0, 0), (-1, -1), 6.8),
        ("GRID", (0, 0), (-1, -1), 0.3, LINE),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("TOPPADDING", (0, 0), (-1, -1), 4),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
    ]))
    story.append(incident_table)

    story.append(Paragraph("Analysis notes and equations", h1))
    story.append(Paragraph(
        "Electrical power: <b>P = V x I</b>. Consumed energy is integrated over time: <b>E = integral(P dt)</b>. "
        "Horizontal speed is <b>sqrt(Vx^2 + Vy^2)</b>. RPM spread is <b>(RPMmax - RPMmin) / RPMmean x 100</b>. "
        "Estimated endurance and range are engineering estimates and must not replace approved ArduPilot failsafes, "
        "Mission Planner indications or the flight-test risk assessment.",
        body,
    ))
    story.append(Spacer(1, 3 * mm))
    story.append(Paragraph("Trisolaris Advanced Technologies, Lda. - AIRSHIP engineering telemetry workspace", small))

    doc.build(story)
    return output_path
