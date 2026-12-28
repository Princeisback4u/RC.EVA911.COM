import io
from datetime import date
from reportlab.lib.pagesizes import letter, landscape
from reportlab.lib.units import inch

from reportlab.lib import colors
from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
from reportlab.platypus import SimpleDocTemplate, Paragraph, Spacer, Table, TableStyle, Image

BLUE = colors.HexColor("#1d4ed8")
SS = getSampleStyleSheet()
H = ParagraphStyle("h", parent=SS["Heading1"], textColor=BLUE, fontSize=18)
N = ParagraphStyle("n", parent=SS["Normal"], fontSize=9, leading=12)
B = ParagraphStyle("b", parent=N, fontName="Helvetica-Bold")


def _e(v):
    from xml.sax.saxutils import escape
    return escape(str(v)) if v not in (None, "") else ""


def _dt(v):
    return str(v)[:16].replace("T", " ") if v else "Time TBD"


def _money(v):
    return f"${float(v or 0):,.2f}"


def _grid(rows, widths):
    t = Table(rows, colWidths=widths)
    t.setStyle(TableStyle([("GRID", (0, 0), (-1, -1), 0.4, colors.HexColor("#cbd5e1")),
                           ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#eff6ff")),
                           ("FONTSIZE", (0, 0), (-1, -1), 8.5), ("VALIGN", (0, 0), (-1, -1), "TOP")]))
    return t


def _header(company, title, logo_bytes):
    left = []
    if logo_bytes:
        try:
            left.append(Image(io.BytesIO(logo_bytes), width=110, height=45, kind="proportional"))
        except Exception:
            pass
    addr = ", ".join(x for x in [company.get("address"), company.get("city"), company.get("state"), company.get("zip"), company.get("country")] if x)
    info = Paragraph(f"<b>{company.get('legal_name','')}</b><br/>{addr}<br/>{company.get('phone') or ''} {company.get('email') or ''}<br/>MC {company.get('mc') or '-'} | DOT {company.get('dot') or '-'}", N)
    t = Table([[left or "", info, Paragraph(f"<b>{title}</b>", H)]], colWidths=[120, 220, 200])
    t.setStyle(TableStyle([("VALIGN", (0, 0), (-1, -1), "TOP")]))
    return t


def _stop(s):
    s = s or {}
    return Paragraph(f"<b>{s.get('name','')}</b><br/>{s.get('address') or ''}<br/>{s.get('city') or ''}, {s.get('state') or ''} {s.get('zip') or ''} {s.get('country') or ''}<br/>Contact: {s.get('contact') or '-'} {s.get('phone') or ''}", N)


def rc_pdf(load, broker, version, logo_bytes=None, sig=None):
    """Carrier-facing Rate Confirmation. PRIVACY: never prints the customer / bill-to name, customer rate, margin or internal notes."""
    buf = io.BytesIO()
    doc = SimpleDocTemplate(buf, pagesize=letter, leftMargin=0.5 * inch, rightMargin=0.5 * inch, topMargin=0.45 * inch, bottomMargin=0.5 * inch,
                            title=f"Rate Confirmation {load['load_number']}")
    W = 7.5 * inch
    S = {"n": N}
    small = ParagraphStyle("sm", parent=S["n"], fontSize=7.5, leading=9.5)
    lab = ParagraphStyle("lab", parent=S["n"], fontSize=6.8, leading=8, textColor=colors.HexColor("#6b7280"))
    val = ParagraphStyle("val", parent=S["n"], fontSize=9, leading=11, fontName="Helvetica-Bold")
    sec = ParagraphStyle("sec", parent=S["n"], fontSize=8.5, leading=10, fontName="Helvetica-Bold", textColor=colors.white)
    st = []
    logo = None
    if logo_bytes:
        try:
            logo = Image(io.BytesIO(logo_bytes), width=1.6 * inch, height=0.75 * inch, kind="proportional")
        except Exception:
            logo = None
    bl = [Paragraph(f"<b>{_e(broker.get('legal_name'))}</b>", ParagraphStyle("bn", parent=S["n"], fontSize=12, leading=14)),
          Paragraph(_e(", ".join(x for x in [broker.get("address"), broker.get("city"), broker.get("state"), broker.get("zip")] if x)), small),
          Paragraph(_e(" | ".join(x for x in [broker.get("mc") and f"MC {broker['mc']}", broker.get("dot") and f"DOT {broker['dot']}"] if x)), small),
          Paragraph(_e(" | ".join(x for x in [broker.get("phone"), broker.get("email")] if x)), small)]
    if broker.get("after_hours_phone"):
        bl.append(Paragraph(f"After hours: {_e(broker['after_hours_phone'])}", small))
    title = [Paragraph("<b>RATE CONFIRMATION</b>", ParagraphStyle("t", parent=S["n"], fontSize=15, leading=18, alignment=2)),
             Paragraph(f"Load # <b>{_e(load['load_number'])}</b>", ParagraphStyle("t2", parent=S["n"], fontSize=11, leading=14, alignment=2)),
             Paragraph(f"Version {version} &nbsp;|&nbsp; {date.today().isoformat()}", ParagraphStyle("t3", parent=small, alignment=2))]
    hdr = Table([[logo or "", bl, title]], colWidths=[1.7 * inch, 3.3 * inch, 2.5 * inch])
    hdr.setStyle(TableStyle([("VALIGN", (0, 0), (-1, -1), "TOP"), ("LINEBELOW", (0, 0), (-1, 0), 1.5, colors.HexColor("#111827")), ("BOTTOMPADDING", (0, 0), (-1, -1), 8)]))
    st += [hdr, Spacer(1, 8)]

    def section(t):
        tb = Table([[Paragraph(t, sec)]], colWidths=[W])
        tb.setStyle(TableStyle([("BACKGROUND", (0, 0), (-1, -1), colors.HexColor("#111827")), ("TOPPADDING", (0, 0), (-1, -1), 3), ("BOTTOMPADDING", (0, 0), (-1, -1), 3)]))
        return tb

    def grid(cells, cols=4):
        rows, row = [], []
        for k, v in cells:
            row.append([Paragraph(_e(k).upper(), lab), Paragraph(_e(v if v not in (None, "") else "-"), val)])
            if len(row) == cols:
                rows.append(row)
                row = []
        if row:
            rows.append(row + [""] * (cols - len(row)))
        tb = Table(rows, colWidths=[W / cols] * cols)
        tb.setStyle(TableStyle([("BOX", (0, 0), (-1, -1), 0.5, colors.HexColor("#d1d5db")), ("INNERGRID", (0, 0), (-1, -1), 0.5, colors.HexColor("#e5e7eb")), ("VALIGN", (0, 0), (-1, -1), "TOP")]))
        return tb

    st += [section("CARRIER"), grid([("Carrier", load.get("carrier_name")), ("MC #", load.get("carrier_mc")), ("DOT #", load.get("carrier_dot")), ("Dispatch email", load.get("carrier_email")),
                                     ("Driver", load.get("driver_name")), ("Driver phone", load.get("driver_phone")), ("Truck #", load.get("truck")), ("Trailer #", load.get("trailer"))]), Spacer(1, 6)]
    st += [section("SHIPMENT"), grid([("Equipment", load.get("equipment")), ("Commodity", load.get("commodity")), ("Weight (lbs)", load.get("weight")), ("Pieces", load.get("pieces")),
                                      ("Miles", load.get("miles")), ("Temperature", load.get("temperature")), ("Hazmat", "YES" if load.get("hazmat") else "No"), ("Load ref", load.get("reference"))]), Spacer(1, 6)]
    stops = [("PICKUP", load.get("pickup"), load.get("pickup_at"), load.get("pickup_number"))]
    stops += [(s.get("type", "stop").upper(), s, s.get("at"), s.get("reference")) for s in load.get("stops") or []]
    stops.append(("DELIVERY", load.get("delivery"), load.get("delivery_at"), load.get("delivery_number")))
    st.append(section(f"STOPS ({len(stops)})"))
    rows = []
    for i, (kind, f, at, ref) in enumerate(stops, 1):
        f = f or {}
        addr = "<br/>".join(_e(x) for x in [f.get("address"), ", ".join(y for y in [f.get("city"), f.get("state"), f.get("zip")] if y)] if x)
        left = Paragraph(f"<b>{i}. {kind}</b><br/><font size=7.5 color='#6b7280'>{_e(_dt(at))}</font>", small)
        mid = Paragraph(f"<b>{_e(f.get('name') or '-')}</b><br/>{addr}" + (f"<br/>Contact: {_e(f.get('contact'))} {_e(f.get('phone') or '')}" if f.get("contact") or f.get("phone") else ""), small)
        right = Paragraph("<br/>".join(x for x in [ref and f"<b>Ref #:</b> {_e(ref)}", f.get("hours") and f"<b>Hours:</b> {_e(f.get('hours'))}",
                                                   f.get("appointment_info") and f"<b>Appt:</b> {_e(f.get('appointment_info'))}", f.get("instructions") and f"<b>Notes:</b> {_e(f.get('instructions'))}"] if x) or "-", small)
        rows.append([left, mid, right])
    tb = Table(rows, colWidths=[1.35 * inch, 3.0 * inch, 3.15 * inch])
    tb.setStyle(TableStyle([("BOX", (0, 0), (-1, -1), 0.5, colors.HexColor("#d1d5db")), ("INNERGRID", (0, 0), (-1, -1), 0.5, colors.HexColor("#e5e7eb")), ("VALIGN", (0, 0), (-1, -1), "TOP"),
                            ("BACKGROUND", (0, 0), (0, -1), colors.HexColor("#f3f4f6"))]))
    st += [tb, Spacer(1, 6), section("CARRIER PAY (USD)")]
    pay = [["Description", "Amount"], ["Line haul", _money(load.get("carrier_rate"))]]
    for a in load.get("accessorials") or []:
        if float(a.get("carrier_amount") or 0):
            pay.append([a["name"], _money(a.get("carrier_amount"))])
    pay.append(["TOTAL CARRIER PAY", _money(carrier_total(load))])
    tb = Table(pay, colWidths=[5.5 * inch, 2.0 * inch])
    tb.setStyle(TableStyle([("FONTSIZE", (0, 0), (-1, -1), 9), ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"), ("FONTNAME", (0, -1), (-1, -1), "Helvetica-Bold"),
                            ("BACKGROUND", (0, -1), (-1, -1), colors.HexColor("#fef3c7")), ("ALIGN", (1, 0), (1, -1), "RIGHT"),
                            ("LINEBELOW", (0, 0), (-1, 0), 0.5, colors.grey), ("BOX", (0, 0), (-1, -1), 0.5, colors.HexColor("#d1d5db"))]))
    st += [tb, Spacer(1, 6)]
    if load.get("instructions"):
        st += [section("LOAD INSTRUCTIONS"), Spacer(1, 3), Paragraph(_e(load["instructions"]).replace("\n", "<br/>"), small), Spacer(1, 6)]
    if broker.get("rc_instructions"):
        st += [section(f"{_e(broker.get('legal_name') or 'BROKER').upper()} REQUIREMENTS"), Spacer(1, 3), Paragraph(_e(broker["rc_instructions"]).replace("\n", "<br/>"), small), Spacer(1, 6)]
    terms = broker.get("freight_terms") or ("Carrier agrees to transport the shipment described above at the rate shown. Carrier shall not re-broker, co-broker, assign or interline "
                                            "this load; doing so voids payment. Carrier must keep valid authority and insurance. Signed BOL/POD must be submitted for payment.")
    pay_terms = " | ".join(x for x in [broker.get("payment_terms") and f"Payment terms: {broker['payment_terms']}", broker.get("quick_pay_terms") and f"Quick pay: {broker['quick_pay_terms']}",
                                       broker.get("accounting_email") and f"Send invoices + POD to {broker['accounting_email']}", broker.get("accounting_phone") and f"Accounting {broker['accounting_phone']}"] if x)
    st += [section("TERMS & CONDITIONS"), Spacer(1, 3), Paragraph(_e(terms).replace("\n", "<br/>"), small)]
    if pay_terms:
        st += [Spacer(1, 3), Paragraph(f"<b>{_e(pay_terms)}</b>", small)]
    st.append(Spacer(1, 10))
    csig = Paragraph(f"<b>{_e(sig['name'])}</b>, {_e(sig.get('title') or '')}<br/>Signed electronically {_e(sig['at'][:19].replace('T', ' '))} UTC<br/>IP {_e(sig.get('ip') or '')}" if sig else
                     "______________________________<br/>Name / Title<br/><br/>Date: ________________", small)
    bsig = Paragraph(f"<b>{_e(load.get('dispatcher_name') or load.get('assigned_user_name') or broker.get('legal_name'))}</b><br/>{_e(load.get('dispatcher_phone') or broker.get('phone') or '')}<br/>For {_e(broker.get('legal_name'))}", small)
    tb = Table([[Paragraph("<b>CARRIER ACCEPTANCE</b>", small), Paragraph("<b>BROKER</b>", small)], [csig, bsig]], colWidths=[W / 2, W / 2])
    tb.setStyle(TableStyle([("BOX", (0, 0), (-1, -1), 0.5, colors.HexColor("#9ca3af")), ("INNERGRID", (0, 0), (-1, -1), 0.5, colors.HexColor("#e5e7eb")), ("VALIGN", (0, 0), (-1, -1), "TOP")]))
    st.append(tb)
    if broker.get("rc_footer"):
        st += [Spacer(1, 6), Paragraph(_e(broker["rc_footer"]), ParagraphStyle("f", parent=small, alignment=1, textColor=colors.HexColor("#6b7280")))]
    doc.build(st)
    return buf.getvalue()


def carrier_total(load):
    return round(float(load.get("carrier_rate") or 0) + sum(float(a.get("carrier_amount") or 0) for a in load.get("accessorials") or []), 2)


def customer_total(load):
    return round(float(load.get("customer_rate") or 0) + sum(float(a.get("customer_amount") or 0) for a in load.get("accessorials") or []), 2)


def invoice_pdf(inv, company, bill_to, lines, logo_bytes=None, transactions=None):
    buf = io.BytesIO()
    doc = SimpleDocTemplate(buf, pagesize=letter, leftMargin=36, rightMargin=36, topMargin=30, bottomMargin=30)
    el = [_header(company, inv.get("title", "INVOICE"), logo_bytes), Spacer(1, 10),
          Paragraph(f"Invoice #: <b>{inv['number']}</b> &nbsp; Issued: {inv['issued_at'][:10]} &nbsp; Due: {(inv.get('due_date') or '')[:10]} &nbsp; Status: <b>{inv['status'].upper()}</b>", N),
          Spacer(1, 6), Paragraph(f"<b>Bill To:</b> {bill_to}", N), Spacer(1, 10)]
    rows = [["Description", "Amount"]] + [[Paragraph(d, N), _money(a)] for d, a in lines]
    rows.append(["TOTAL", _money(inv["amount"])])
    if transactions:
        for t in transactions:
            rows.append([f"{t['type'].replace('_', ' ').title()} {t.get('date','')[:10]} {t.get('note') or ''}", _money(t["amount"])])
        rows.append(["BALANCE DUE", _money(inv.get("balance", 0))])
    el.append(_grid(rows, [400, 140]))
    if inv.get("note"):
        el += [Spacer(1, 8), Paragraph(inv["note"], N)]
    doc.build(el)
    return buf.getvalue()


def statement_pdf(company, cust, invoices, logo_bytes=None):
    """Customer statement: every open invoice plus an aging summary."""
    from datetime import datetime, timezone
    buf = io.BytesIO()
    doc = SimpleDocTemplate(buf, pagesize=letter, leftMargin=36, rightMargin=36, topMargin=36, bottomMargin=36, title="Customer Statement")
    st = [_header(company, "STATEMENT OF ACCOUNT", logo_bytes), Spacer(1, 10)]
    addr = ", ".join(x for x in [cust.get("address"), cust.get("city"), cust.get("state"), cust.get("zip")] if x)
    st.append(_grid([["Bill to", "Statement date", "Payment terms"], [Paragraph(f"<b>{_e(cust.get('name'))}</b><br/>{_e(addr)}<br/>{_e(cust.get('billing_contact') or '')} {_e(cust.get('email') or '')}", N),
                                                                      date.today().isoformat(), _e(cust.get("payment_terms") or company.get("payment_terms") or "Net 30")]], [270, 130, 140]))
    st.append(Spacer(1, 10))
    today = datetime.now(timezone.utc)
    buckets = {"Not due": 0.0, "1-30": 0.0, "31-60": 0.0, "61-90": 0.0, "90+": 0.0}
    rows = [["Invoice", "Load", "Issued", "Due", "Amount", "Paid", "Balance", "Days late"]]
    for i in invoices:
        due = i.get("due_date") or i.get("issued_at") or ""
        try:
            d = datetime.fromisoformat(due.replace("Z", "+00:00"))
            d = d if d.tzinfo else d.replace(tzinfo=timezone.utc)
            late = (today - d).days
        except ValueError:
            late = 0
        bal = float(i.get("balance") or 0)
        k = "Not due" if late <= 0 else "1-30" if late <= 30 else "31-60" if late <= 60 else "61-90" if late <= 90 else "90+"
        buckets[k] += bal
        rows.append([i.get("number"), i.get("load_number") or "", (i.get("issued_at") or "")[:10], due[:10], _money(i.get("amount")), _money(i.get("paid")), _money(bal), str(max(late, 0))])
    if len(rows) == 1:
        rows.append(["No open invoices", "", "", "", "", "", "", ""])
    rows.append(["", "", "", "", "", "TOTAL DUE", _money(sum(buckets.values())), ""])
    t = _grid(rows, [70, 60, 62, 62, 72, 62, 82, 70])
    t.setStyle(TableStyle([("FONTNAME", (0, -1), (-1, -1), "Helvetica-Bold"), ("BACKGROUND", (0, -1), (-1, -1), colors.HexColor("#fef3c7")), ("ALIGN", (4, 1), (-1, -1), "RIGHT")]))
    st += [t, Spacer(1, 12), Paragraph("<b>Aging summary</b>", N), Spacer(1, 4)]
    st.append(_grid([list(buckets.keys()) + ["Total"], [_money(v) for v in buckets.values()] + [_money(sum(buckets.values()))]], [90] * 6))
    st += [Spacer(1, 14), Paragraph(f"Please remit to <b>{_e(company.get('legal_name'))}</b>{(' - ' + _e(company.get('billing_address'))) if company.get('billing_address') else ''}. "
                                    f"Questions: {_e(company.get('accounting_email') or company.get('billing_email') or company.get('email') or '')} {_e(company.get('accounting_phone') or company.get('phone') or '')}", N)]
    doc.build(st)
    return buf.getvalue()


def credit_report_pdf(company, month, rows, logo_bytes=None):
    """Monthly customer credit report for the company administrator."""
    S = ParagraphStyle("crs", parent=N, fontSize=7.5, leading=9.5)
    buf = io.BytesIO()
    doc = SimpleDocTemplate(buf, pagesize=landscape(letter), leftMargin=30, rightMargin=30, topMargin=30, bottomMargin=30, title=f"Credit Report {month}")
    st = [_header(company, f"CUSTOMER CREDIT REPORT · {month}", logo_bytes), Spacer(1, 8)]
    on = [r for r in rows if r["on_hold"]]
    st.append(Paragraph(f"Customers: <b>{len(rows)}</b> · On credit hold: <b>{len(on)}</b> · Total exposure: <b>{_money(sum(r['exposure'] for r in rows))}</b> · "
                        f"Received this month: <b>{_money(sum(r['received'] for r in rows))}</b> · Generated {date.today().isoformat()}", N))
    st.append(Spacer(1, 8))
    data = [["Customer", "Limit", "Days to pay", "Open invoices", "Not invoiced", "Exposure", "Available", "Late inv.", "Oldest", "Received", "Status"]]
    for r in rows:
        data.append([Paragraph(_e(r["customer_name"]), S), _money(r["credit_limit"]) if r["credit_limit"] else "-", str(r["pay_days"]), _money(r["open_ar"]), _money(r["uninvoiced"]), _money(r["exposure"]),
                     _money(r["available"]) if r["available"] is not None else "-", str(r["late_invoices"]), f"{r['oldest_days']} d", _money(r["received"]), "ON HOLD" if r["on_hold"] else "OK"])
    if len(data) == 1:
        data.append(["No customers with credit activity", "", "", "", "", "", "", "", "", "", ""])
    t = _grid(data, [150, 62, 50, 72, 68, 68, 68, 42, 42, 66, 52])
    sty = [("ALIGN", (1, 1), (-1, -1), "RIGHT")]
    for i, r in enumerate(rows, start=1):
        if r["on_hold"]:
            sty.append(("TEXTCOLOR", (10, i), (10, i), colors.HexColor("#b91c1c")))
            sty.append(("BACKGROUND", (0, i), (-1, i), colors.HexColor("#fef2f2")))
    t.setStyle(TableStyle(sty))
    st += [t, Spacer(1, 12), Paragraph("<b>Hold reasons and overrides this month</b>", N), Spacer(1, 4)]
    det = [r for r in rows if r["reasons"] or r["overrides"]]
    for r in det:
        st.append(Paragraph(f"<b>{_e(r['customer_name'])}</b>: {_e('; '.join(r['reasons']) or 'not on hold')}", S))
        for o in r["overrides"]:
            st.append(Paragraph(f"&nbsp;&nbsp;• Override: {_e(o)}", S))
    if not det:
        st.append(Paragraph("No holds or overrides.", S))
    doc.build(st)
    return buf.getvalue()
