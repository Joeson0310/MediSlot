"""PDF generation (ReportLab) for patient consultation records and
clinician session reports. Everything is rendered from the short-lived
database rows; PDFs are never stored on disk by the platform.
"""
import io
from xml.sax.saxutils import escape

from django.conf import settings
from django.utils import timezone
from reportlab.lib import colors
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle
from reportlab.lib.units import mm
from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

PAGE_WIDTH, PAGE_HEIGHT = A4
MARGIN = 18 * mm
CONTENT_WIDTH = PAGE_WIDTH - 2 * MARGIN

TEAL = colors.HexColor("#0F766E")
TEAL_DARK = colors.HexColor("#115E59")
INK = colors.HexColor("#0F172A")
MUTED = colors.HexColor("#64748B")
LINE = colors.HexColor("#CBD5E1")
SOFT = colors.HexColor("#F1F5F9")
WHITE = colors.white


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
def _clean(text):
    text = "" if text is None else str(text)
    text = text.replace("\r\n", "\n").replace("\r", "\n").replace("\t", "    ")
    return "".join(ch for ch in text if ch == "\n" or ord(ch) >= 32)


def _esc(text):
    return escape(_clean(text))


def _para_text(text):
    return _esc(text).replace("\n", "<br/>")


def _fmt_dt(dt):
    if not dt:
        return "—"
    return timezone.localtime(dt).strftime("%d %b %Y, %I:%M %p").replace(" 0", " ")


def _fmt_time(dt):
    if not dt:
        return "—"
    return timezone.localtime(dt).strftime("%I:%M %p").lstrip("0")


def _duration(delta):
    total = int(max(0, delta.total_seconds()) // 60)
    hours, minutes = divmod(total, 60)
    if hours:
        return f"{hours}h {minutes}m"
    return f"{minutes}m"


def _person_line(appt):
    bits = []
    if appt.age is not None:
        bits.append(f"{appt.age} yrs")
    if appt.gender:
        bits.append(appt.get_gender_display())
    return ", ".join(bits)


def _styles():
    return {
        "clinic": ParagraphStyle("clinic", fontName="Helvetica-Bold", fontSize=16, leading=19, textColor=TEAL_DARK),
        "clinic_meta": ParagraphStyle("clinic_meta", fontName="Helvetica", fontSize=8, leading=11, textColor=MUTED),
        "doc_title": ParagraphStyle("doc_title", fontName="Helvetica-Bold", fontSize=13, leading=16, textColor=INK, alignment=2),
        "doc_sub": ParagraphStyle("doc_sub", fontName="Helvetica", fontSize=8.5, leading=11.5, textColor=MUTED, alignment=2),
        "h2": ParagraphStyle("h2", fontName="Helvetica-Bold", fontSize=11, leading=14, textColor=TEAL_DARK, spaceBefore=13, spaceAfter=5),
        "body": ParagraphStyle("body", fontName="Helvetica", fontSize=10, leading=14.5, textColor=INK),
        "body_muted": ParagraphStyle("body_muted", fontName="Helvetica-Oblique", fontSize=9.5, leading=13.5, textColor=MUTED),
        "label": ParagraphStyle("label", fontName="Helvetica-Bold", fontSize=7, leading=9.3, textColor=MUTED),
        "cell": ParagraphStyle("cell", fontName="Helvetica", fontSize=8.8, leading=12, textColor=INK),
        "cell_bold": ParagraphStyle("cell_bold", fontName="Helvetica-Bold", fontSize=8.8, leading=12, textColor=INK),
        "cell_small": ParagraphStyle("cell_small", fontName="Helvetica", fontSize=8.2, leading=11.2, textColor=INK),
        "cell_head": ParagraphStyle("cell_head", fontName="Helvetica-Bold", fontSize=7.8, leading=10.5, textColor=WHITE),
        "notice": ParagraphStyle("notice", fontName="Helvetica", fontSize=7.8, leading=11.5, textColor=MUTED, spaceBefore=8),
    }


def _letterhead(clinic, doc_title, subtitle, s):
    left = [Paragraph(_esc(clinic.name), s["clinic"])]
    meta = [part for part in (clinic.address, clinic.phone, clinic.email) if part]
    if meta:
        left.append(Paragraph(_para_text(" · ".join(meta)), s["clinic_meta"]))
    right = [Paragraph(_esc(doc_title), s["doc_title"]), Paragraph(_esc(subtitle), s["doc_sub"])]
    table = Table([[left, right]], colWidths=[CONTENT_WIDTH * 0.56, CONTENT_WIDTH * 0.44])
    table.setStyle(
        TableStyle(
            [
                ("VALIGN", (0, 0), (-1, -1), "TOP"),
                ("LEFTPADDING", (0, 0), (-1, -1), 0),
                ("RIGHTPADDING", (0, 0), (-1, -1), 0),
                ("TOPPADDING", (0, 0), (-1, -1), 0),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 9),
                ("LINEBELOW", (0, 0), (-1, -1), 1.4, TEAL),
            ]
        )
    )
    return [table]


def _detail_table(rows, s):
    data = []
    for label_a, value_a, label_b, value_b in rows:
        data.append(
            [
                Paragraph(_esc(label_a), s["label"]),
                Paragraph(_para_text(value_a) if value_a else "—", s["cell"]),
                Paragraph(_esc(label_b), s["label"]),
                Paragraph(_para_text(value_b) if value_b else "—", s["cell"]),
            ]
        )
    widths = [CONTENT_WIDTH * 0.17, CONTENT_WIDTH * 0.33, CONTENT_WIDTH * 0.17, CONTENT_WIDTH * 0.33]
    table = Table(data, colWidths=widths, repeatRows=0)
    style = [
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("BACKGROUND", (0, 0), (0, -1), SOFT),
        ("BACKGROUND", (2, 0), (2, -1), SOFT),
        ("BOX", (0, 0), (-1, -1), 0.6, LINE),
        ("INNERGRID", (0, 0), (-1, -1), 0.4, LINE),
        ("LEFTPADDING", (0, 0), (-1, -1), 6),
        ("RIGHTPADDING", (0, 0), (-1, -1), 6),
        ("TOPPADDING", (0, 0), (-1, -1), 5),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 6),
    ]
    table.setStyle(TableStyle(style))
    return table


def _data_table(header, rows, widths, s):
    data = [[Paragraph(_esc(cell), s["cell_head"]) for cell in header]]
    data.extend(rows)
    table = Table(data, colWidths=widths, repeatRows=1)
    table.setStyle(
        TableStyle(
            [
                ("VALIGN", (0, 0), (-1, -1), "TOP"),
                ("BACKGROUND", (0, 0), (-1, 0), TEAL),
                ("BOX", (0, 0), (-1, -1), 0.6, LINE),
                ("INNERGRID", (0, 0), (-1, -1), 0.4, LINE),
                ("LEFTPADDING", (0, 0), (-1, -1), 6),
                ("RIGHTPADDING", (0, 0), (-1, -1), 6),
                ("TOPPADDING", (0, 0), (-1, -1), 5),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 6),
                ("ROWBACKGROUNDS", (0, 1), (-1, -1), [WHITE, colors.HexColor("#F8FAFC")]),
            ]
        )
    )
    return table


def _make_footer(clinic_name, doc_label, generated):
    left_text = f"{clinic_name} · {doc_label} · Generated {generated}"

    def draw(canvas, doc):
        canvas.saveState()
        canvas.setStrokeColor(LINE)
        canvas.setLineWidth(0.5)
        canvas.line(MARGIN, 13 * mm, PAGE_WIDTH - MARGIN, 13 * mm)
        canvas.setFont("Helvetica", 7.2)
        canvas.setFillColor(MUTED)
        canvas.drawString(MARGIN, 9.4 * mm, left_text[:125])
        canvas.drawRightString(PAGE_WIDTH - MARGIN, 9.4 * mm, f"Page {doc.page}")
        canvas.restoreState()

    return draw


def _doc(buf, title, author):
    return SimpleDocTemplate(
        buf,
        pagesize=A4,
        leftMargin=MARGIN,
        rightMargin=MARGIN,
        topMargin=16 * mm,
        bottomMargin=22 * mm,
        title=title,
        author=author,
        subject=title,
        creator=settings.PLATFORM_NAME,
    )


# ---------------------------------------------------------------------------
# Patient consultation record
# ---------------------------------------------------------------------------
def build_consultation_pdf(consultation):
    """Return the patient-facing consultation PDF as bytes."""
    appointment = consultation.appointment
    clinic = appointment.clinic
    profile = consultation.clinician.clinician_profile
    s = _styles()
    now = timezone.now()

    buf = io.BytesIO()
    doc = _doc(buf, f"Consultation record {appointment.reference}", clinic.name)
    story = []
    story += _letterhead(clinic, "Consultation Record", f"Booking ref {appointment.reference}", s)
    story.append(Spacer(1, 12))

    story.append(
        _detail_table(
            [
                ("Patient", appointment.patient_name, "Booking ref", appointment.reference),
                ("Age / Gender", _person_line(appointment), "Consulted on", _fmt_dt(consultation.created_at)),
                ("Mobile", appointment.mobile, "Email", appointment.email),
                (
                    "Clinician",
                    f"{profile.full_name}" + (f" ({profile.specialization})" if profile.specialization else ""),
                    "Clinic",
                    clinic.name,
                ),
            ],
            s,
        )
    )

    for title, value in (
        ("Prescription", consultation.prescription),
        ("Advice", consultation.advice),
        ("Other notes", consultation.notes),
    ):
        story.append(Paragraph(title, s["h2"]))
        text = (value or "").strip()
        if text:
            story.append(Paragraph(_para_text(text), s["body"]))
        else:
            story.append(Paragraph("Not recorded.", s["body_muted"]))

    story.append(Spacer(1, 20))
    story.append(
        Paragraph(
            f"<b>{_esc(profile.full_name)}</b><br/>{_esc(profile.specialization or 'Clinician')} · {_esc(clinic.name)}",
            s["body"],
        )
    )
    story.append(Paragraph(f"Consultation recorded on {_fmt_dt(consultation.created_at)}.", s["notice"]))
    story.append(
        Paragraph(
            f"This is a computer-generated consultation record and a copy was emailed to {_esc(appointment.email)}. "
            f"Please follow the prescription and advice exactly as directed by your clinician. The web copy of this "
            f"record is kept for {settings.DATA_RETENTION_HOURS} hours; keep this PDF for your own records. "
            f"Generated with {_esc(settings.PLATFORM_NAME)}.",
            s["notice"],
        )
    )

    footer = _make_footer(clinic.name, "Consultation record", _fmt_dt(now))
    doc.build(story, onFirstPage=footer, onLaterPages=footer)
    return buf.getvalue()


# ---------------------------------------------------------------------------
# Clinician session report
# ---------------------------------------------------------------------------
def _consultation_cell(consultation, s):
    parts = []
    for label, value in (
        ("Prescription", consultation.prescription),
        ("Advice", consultation.advice),
        ("Notes", consultation.notes),
    ):
        text = (value or "").strip()
        if text:
            parts.append(f"<b>{label}:</b> {_para_text(text)}")
    if not parts:
        return Paragraph("—", s["cell_small"])
    return Paragraph("<br/>".join(parts), s["cell_small"])


def build_session_pdf(session):
    """Return the clinician's session report PDF (all consultations and
    actions recorded during the logged-in session) as bytes."""
    profile = session.clinician.clinician_profile
    clinic = session.clinic
    s = _styles()
    now = timezone.now()
    ended = session.ended_at or now
    consultations = list(session.consultations.select_related("appointment").order_by("created_at", "id"))
    actions = list(session.actions.all().order_by("created_at", "id"))

    buf = io.BytesIO()
    doc = _doc(buf, f"Session report {session.clinician.username} {_fmt_dt(session.login_at)}", clinic.name)
    story = []
    story += _letterhead(clinic, "Clinician Session Report", f"Session #{session.pk} · {_fmt_dt(session.login_at)}", s)
    story.append(Spacer(1, 12))

    story.append(
        _detail_table(
            [
                ("Clinician", profile.full_name, "Login ID", session.clinician.username),
                ("Specialization", profile.specialization or "—", "Clinic", clinic.name),
                ("Session start", _fmt_dt(session.login_at), "Session end", _fmt_dt(ended)),
                ("Duration", _duration(ended - session.login_at), "Ended by", session.get_end_reason_display()),
            ],
            s,
        )
    )

    story.append(Paragraph("Summary", s["h2"]))
    summary = (
        f"{len(consultations)} consultation{'s' if len(consultations) != 1 else ''} recorded · "
        f"{len(actions)} activity event{'s' if len(actions) != 1 else ''} logged during this session."
    )
    story.append(Paragraph(_esc(summary), s["body"]))

    story.append(Paragraph("Consultations during this session", s["h2"]))
    if consultations:
        rows = []
        for consultation in consultations:
            appt = consultation.appointment
            person = _esc(appt.patient_name)
            extras = _person_line(appt)
            if extras:
                person += f"<br/><font size=7 color='#64748B'>{_esc(extras)}</font>"
            rows.append(
                [
                    Paragraph(_fmt_time(consultation.created_at), s["cell_small"]),
                    Paragraph(f"<b>{_esc(appt.reference)}</b><br/>{person}", s["cell_small"]),
                    _consultation_cell(consultation, s),
                ]
            )
        widths = [CONTENT_WIDTH * 0.13, CONTENT_WIDTH * 0.25, CONTENT_WIDTH * 0.62]
        story.append(_data_table(["Time", "Patient / Ref", "Prescription, advice & notes"], rows, widths, s))
    else:
        story.append(Paragraph("No consultations were recorded during this session.", s["body_muted"]))

    story.append(Paragraph("Activity log", s["h2"]))
    if actions:
        rows = []
        for action in actions:
            rows.append(
                [
                    Paragraph(_fmt_time(action.created_at), s["cell_small"]),
                    Paragraph(f"<b>{_esc(action.get_action_display())}</b>", s["cell_small"]),
                    Paragraph(_para_text(action.description), s["cell_small"]),
                ]
            )
        widths = [CONTENT_WIDTH * 0.13, CONTENT_WIDTH * 0.25, CONTENT_WIDTH * 0.62]
        story.append(_data_table(["Time", "Action", "Details"], rows, widths, s))
    else:
        story.append(Paragraph("No activity was recorded during this session.", s["body_muted"]))

    story.append(
        Paragraph(
            f"This report covers everything recorded between sign-in and sign-out/shift close (session #{session.pk}). "
            f"Working data from this session is purged from the web {settings.DATA_RETENTION_HOURS} hours after the "
            f"session ends; this PDF is the durable record. Generated {_fmt_dt(now)} with {_esc(settings.PLATFORM_NAME)}.",
            s["notice"],
        )
    )

    footer = _make_footer(clinic.name, "Clinician session report", _fmt_dt(now))
    doc.build(story, onFirstPage=footer, onLaterPages=footer)
    return buf.getvalue()
