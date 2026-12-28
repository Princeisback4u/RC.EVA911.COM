"""RC.EVA911 user guide PDF: who can do what, every module, and how to use each option."""
import io
from datetime import date
from reportlab.lib import colors
from reportlab.lib.pagesizes import letter
from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
from reportlab.lib.units import inch
from reportlab.platypus import SimpleDocTemplate, Paragraph, Spacer, Table, TableStyle, PageBreak, ListFlowable, ListItem

SS = getSampleStyleSheet()
T = ParagraphStyle("t", parent=SS["Title"], fontSize=24, leading=28, textColor=colors.HexColor("#0f172a"))
H1 = ParagraphStyle("h1", parent=SS["Heading1"], fontSize=15, leading=19, textColor=colors.HexColor("#1d4ed8"), spaceBefore=10, spaceAfter=6)
H2 = ParagraphStyle("h2", parent=SS["Heading2"], fontSize=11.5, leading=14, textColor=colors.HexColor("#0f172a"), spaceBefore=8, spaceAfter=3)
N = ParagraphStyle("n", parent=SS["Normal"], fontSize=9, leading=12.5)
S = ParagraphStyle("s", parent=N, fontSize=8, leading=10)
HS = ParagraphStyle("hs", parent=S, textColor=colors.white)

ROLES = ["Super Admin", "Company Admin", "Dispatch", "Sales", "Accounting", "Tracking", "Carrier", "Shipper"]
Y, NO, P = "Yes", "-", "Own"
MATRIX = [
    ("Approve / reject / block companies", [Y, NO, NO, NO, NO, NO, NO, NO]),
    ("Create a company on someone's behalf", [Y, NO, NO, NO, NO, NO, NO, NO]),
    ("Enter any company silently (support session)", [Y, NO, NO, NO, NO, NO, NO, NO]),
    ("Identity matches (same email/phone/MC across companies)", [Y, NO, NO, NO, NO, NO, NO, NO]),
    ("Record subscription payments, edit payment instructions", [Y, NO, NO, NO, NO, NO, NO, NO]),
    ("Download source code / data backup / guide", [Y, "Guide", NO, NO, NO, NO, NO, NO]),
    ("Add / remove users, set passwords, permissions", [Y, Y, NO, NO, NO, NO, "Admin", "Admin"]),
    ("Company profile, logo, RC instructions, setup contract", [NO, Y, NO, NO, NO, NO, "Admin", "Admin"]),
    ("Create / edit loads, extra stops, send RC", [NO, Y, Y, Y, NO, NO, NO, NO]),
    ("Log check calls", [NO, Y, Y, NO, NO, Y, NO, NO]),
    ("CRM: customers, carriers, facilities, drivers", [NO, Y, Y, Y, NO, NO, NO, NO]),
    ("Customer Check (who in my company works with a customer)", [NO, Y, Y, Y, Y, Y, NO, NO]),
    ("Customer Assignment (reassign / unassigned / idle)", [NO, Y, NO, NO, NO, NO, NO, NO]),
    ("Carrier setup links, review, block carriers", [NO, Y, Y, NO, NO, NO, NO, NO]),
    ("Unblock a carrier", [NO, Y, "Request", "Request", NO, NO, NO, NO]),
    ("Assign a HIGH fraud-risk carrier", [NO, Y, NO, NO, NO, NO, NO, NO]),
    ("Accounting: invoices, bills, payments, aging, statements", [NO, Y, NO, NO, Y, NO, NO, NO]),
    ("Reports", [NO, Y, NO, NO, Y, NO, NO, NO]),
    ("Set customer credit limit and days to pay", [NO, Y, Y, Y, Y, NO, NO, NO]),
    ("Book a load for a customer on credit hold", [NO, Y, "Request", "Request", NO, NO, NO, NO]),
    ("All customers & facilities of every company (+ CSV)", [Y, NO, NO, NO, NO, NO, NO, NO]),
    ("Edit any company's customer / facility (with history)", [Y, NO, NO, NO, NO, NO, NO, NO]),
    ("Shared customer insights across brokerages", [Y, NO, NO, NO, NO, NO, NO, NO]),
    ("Mark customer payment received on loads", [NO, Y, NO, NO, Y, NO, NO, NO]),
    ("User margin, commission and payouts", [NO, Y, P, P, P, P, NO, NO]),
    ("Monthly customer credit report PDF", [NO, Y, NO, NO, NO, NO, NO, NO]),
    ("See Rate Confirmations, sign, download", [NO, Y, Y, NO, NO, NO, Y, NO]),
    ("Carrier payments (paid / pending / expected date)", [NO, NO, NO, NO, NO, NO, Y, NO]),
    ("See customer name or customer rate", [Y, Y, Y, Y, Y, Y, "Never", P]),
]

SECTIONS = [
    ("1. Sign-in, registration and passwords (no email needed)", [
        ("Register a company", "Open the site, choose Brokerage / Carrier / Shipper, then Register. Fill in the company details and the administrator's name, login email, password and security question. The request goes to Super Admin. Until it is approved, sign-in shows 'waiting for approval'."),
        ("After approval", "Sign in with the same email and password you registered with. Brokerages get a 1-month free trial. Carriers and shippers never pay."),
        ("Forgot password", "Click Forgot password, enter your email and answer your security question, then set a new password. After 5 wrong answers the account locks; your company admin or Super Admin can unlock it."),
        ("Admin sets a password", "Company Admin: Company > Users > Set password. Super Admin: Companies > open company > Users > Set password. Share the new password with the user yourself."),
        ("Security question", "Company > Security & Data > Security question. Set or change it at any time (current password required)."),
    ]),
    ("2. Super Admin", [
        ("Approvals", "Companies > filter Pending > open company > approve / reject / request info. Approved users can sign in at once."),
        ("Create a company for someone", "Companies > Create company. Fill in the details and a login, and tick 'Approve immediately'. Give them the email and password."),
        ("Users and cost", "The Companies list shows active users, removed users, monthly cost and identity-match flags. Open a company to see cost per user, amount paid to date, each user's open loads and the open loads of removed users."),
        ("Enter any company", "Open company > Enter (choose a user). The company is not notified and its audit log shows only the user's name. Enable Edit Mode inside to change data, then Exit Company."),
        ("Identity Matches", "Lists the same email, phone, MC, DOT or Tax ID used by more than one company (for example, a carrier that also runs a brokerage), plus matches inside other companies' CRM and setup packets. While you are inside a company, CRM carrier/customer details show a red Super Admin note. Only you see this."),
        ("Billing", "Write payment instructions (bank / Zelle / check). Brokerages pay you directly; click Record payment with the method and reference. Invoices are generated automatically; unpaid companies get a 15-day grace period, then suspension."),
        ("Edit customers and facilities", "All Customers > click a row to edit any field, including the credit limit, with a reason. The history shows who changed what and when, and the company admin is notified."),
        ("Shared Customers (Insights)", "Customers found at 2+ brokerages (same name, email or phone), with combined loads, billed, open and late payments per brokerage."),
        ("All Customers", "All Customers lists every customer and pickup/delivery facility of every company, with company name, contact, email, phone, address, total loads and last load. Filter by company, search, and Download list (CSV)."),
        ("Downloads", "Dashboard: Download source code (ZIP, ready for GitHub), Data backup, Free hosting package and this User guide."),
    ]),
    ("3. Brokerage: users", [
        ("Add a user", "Company > Users (or Users in the menu) > Add User. Enter email, name and password, pick a designation (Dispatch, Sales, Accounting, Operations, Management, Tracking) or tick permissions."),
        ("Remove a user", "Deactivate or Delete. Their loads, invoices and history are kept. You can move their open loads to another user in the same step. Otherwise the loads show 'User removed' in Open Loads and are listed under Deleted / Inactive User Work and for Super Admin."),
        ("Customers of removed users", "CRM > Customer Assignment > Unassigned shows them; choose a new user from the Assign to list."),
    ]),
    ("3b. Brokerage: user earnings and payouts", [
        ("Margin per user", "Users > Earnings & Payouts shows every user's delivered loads, revenue, margin and margin %, and lets you set each user's commission % (blank = company default)."),
        ("Three buckets", "1. Pending from customer: the customer has not paid yet (with the commission waiting). 2. Received from customer: the customer has paid, and the commission is now due to the user. 3. Total paid to user."),
        ("Paying a user", "Click a user, filter 'Ready to pay user', tick the loads and click 'Mark paid to user' with a reference. Loads whose customer has not paid are refused. Undo is available, and every action is audited. Users see their own earnings."),
    ]),
    ("4. Brokerage: loads and Rate Confirmation", [
        ("New load", "Loads > New Load. Pick the customer (bill-to), carrier, driver, pickup and delivery facilities (add missing ones without leaving the page), extra stops, pickup/delivery numbers, rates, accessorials, temperature, hazmat, dispatcher name/phone, carrier instructions and private internal notes."),
        ("Blocked carrier", "If the carrier is in your blocked list, the system stops you: 'This carrier is in your blocked list, please unblock to assign'. An admin can unblock right there; other users send an unblock request to the admin, or Cancel."),
        ("Fraud score", "Every carrier gets a 0-100 risk score built from verified reports, blocks and non-approvals by other brokerages, the same email/phone as a brokerage (possible double broker), expired insurance or authority, account age and registration status. HIGH (60+) blocks assignment for everyone except the company admin, who must confirm."),
        ("Send RC", "Load > Rate Confirmation > Send RC to Carrier. The RC appears in the carrier's portal (same MC) to sign and download. You can also copy the signing link or download the PDF and email it yourself. The RC prints your logo, all stops, carrier pay, load instructions and your RC requirements from Company Profile. It never shows the customer name, customer rate, margin or internal notes."),
        ("Check calls", "Set the interval in Company Profile (default every 4 hours). Loads in transit without a driver update in that time appear on the Dashboard under 'Check calls due', and the assigned user gets a reminder in the bell. Load > Check Calls > log location, ETA, who you spoke with and a note."),
    ]),
    ("5. Brokerage: CRM", [
        ("Customers, carriers, facilities, drivers", "CRM Directory. Every user sees the company's customers and pickup/delivery facilities and can add notes when creating a customer. Admins and users can edit; when a user edits, the company admin is notified with what changed and the record shows its change history."),
        ("Customer Check", "CRM > Customer Check. Type a name, address, phone or email to see whether someone in your company already works with that customer: name, address, last load date and the user's first letter only (e.g. R*****), plus earlier users if the customer was reassigned."),
        ("Customer Assignment (admin)", "CRM > Customer Assignment. Filter unassigned customers (removed users) or customers with no load in 7 / 15 days or 1 / 2 / 3 months. Reassign or unassign any customer."),
    ]),
    ("6. Brokerage: carrier setup and blocking", [
        ("Setup link", "Carrier Setup > Send Carrier Setup Link > copy the link and send it yourself (WhatsApp, your own email). The carrier fills in details, uploads documents (W-9, COI, authority...), reads and accepts your setup contract with their name, and submits. The link also offers a free carrier account."),
        ("Setup contract", "Company Profile > Carrier setup contract: write the agreement and/or upload a PDF. It is shown neatly on every setup link and acceptance is saved."),
        ("All setup carriers / Blocked", "Carrier Setup > All setup carriers lists every carrier you sent setup to, with fraud score and a Block button (reason required). Blocked carriers can be searched. Unblock requests are approved or rejected by the admin."),
        ("Find Carrier", "Search by name, MC or DOT. The profile shows the score, reviews, fraud panel and which brokerages blocked the carrier, why, and when it was blocked or unblocked."),
        ("Free document reader", "COI and W-9 PDFs are read automatically by a free built-in reader (MC, DOT, policy, expiry). Scanned photos go to manual review."),
    ]),
    ("7. Brokerage: accounting", [
        ("Ready to Invoice", "Accounting > Ready to Invoice lists delivered loads without a customer invoice or carrier bill. Select them and click Invoice customers or Create carrier bills."),
        ("Receive payment / Pay carrier", "AR or AP list > Receive payment / Pay carrier > enter the amount (or 'Use full balance') and the reference. Refunds, credits, write-offs and adjustments are also supported, all audited."),
        ("Aging", "Overview & Aging shows what customers owe you and what you owe carriers in Not due / 1-30 / 31-60 / 61-90 / 90+ day buckets, per party."),
        ("Customer statement", "Aging (AR) row or CRM customer > Statement PDF: every open invoice plus an aging summary and remit-to details."),
        ("Invoice PDF", "Open any invoice > PDF. Download and send it yourself."),
        ("Credit hold", "When adding or editing a customer, enter a Credit limit ($) and Days to pay. Exposure means open invoice balances plus booked loads not yet invoiced. A customer goes on hold when exposure plus the new load is over the limit, or when any invoice stays unpaid longer than the days to pay (default 60). Company admins get a notification every day the customer is on hold."),
        ("Payment received frees credit", "Load > Customer payment received, or Users > Earnings & Payouts > select loads > Customer payment received. The invoice is created if missing and the payment is recorded. Example: limit 10,000 fully used, 2,000 received -> 2,000 available again."),
        ("Monthly credit report", "Accounting > Credit > Monthly credit report: pick a month and download a PDF with each customer's limit, exposure, available credit, late invoices, payments received and override history. Admins are reminded on the 1st of each month."),
        ("Booking for a customer on hold", "A user sees the hold reasons and can send an override request with a note. The load is saved ON HOLD (no dispatch, no RC) until the admin approves it under Accounting > Credit. Rejecting cancels the load. An admin can override directly; the override is recorded on the load and in the audit log."),
    ]),
    ("8. Carrier portal (free)", [
        ("My Loads", "Loads assigned to your MC by any brokerage. Open a load to see the RC, sign it, download the PDF, and post status updates with location."),
        ("Payments", "Shows each load as paid, pending, overdue or delivered-not-billed, with the amount, the expected payment date (the brokerage's due date), the paid date and reference, and the brokerage's accounting contact."),
        ("Brokerages & Setup", "Setup requests sent to you by brokerages and their status, plus compliance documents and reviews."),
    ]),
    ("9. Privacy rules built in", [
        ("Carriers never see", "Customer name, bill-to, customer rate, margin, internal notes or other carriers' data."),
        ("Companies never see", "Other companies' CRM, loads or users; Super Admin support sessions; identity-match results."),
        ("Customer Check", "Shows only the name, address, last load date and the masked user initial."),
    ]),
]


def guide_pdf():
    buf = io.BytesIO()
    doc = SimpleDocTemplate(buf, pagesize=letter, leftMargin=0.6 * inch, rightMargin=0.6 * inch, topMargin=0.6 * inch, bottomMargin=0.6 * inch, title="RC.EVA911 User Guide")
    st = [Paragraph("RC.EVA911 TMS", T), Paragraph("User guide: roles, access and how to use every option", H2), Paragraph(f"Version {date.today().isoformat()}", S), Spacer(1, 10),
          Paragraph("This guide covers the Super Admin console, the brokerage TMS (loads, RC, CRM, carrier setup, accounting), the carrier portal and the shipper portal. Nothing in the system needs paid email, SMS, payment-gateway or AI services.", N),
          Spacer(1, 10), Paragraph("Who can do what", H1)]
    hdr = [Paragraph("<b>Action</b>", HS)] + [Paragraph(f"<b>{r}</b>", HS) for r in ROLES]
    rows = [hdr] + [[Paragraph(a, S)] + [Paragraph(v, S) for v in vals] for a, vals in MATRIX]
    t = Table(rows, colWidths=[2.3 * inch] + [0.62 * inch] * len(ROLES), repeatRows=1)
    style = [("GRID", (0, 0), (-1, -1), 0.4, colors.HexColor("#cbd5e1")), ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#0f172a")), ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
             ("VALIGN", (0, 0), (-1, -1), "MIDDLE"), ("ALIGN", (1, 1), (-1, -1), "CENTER")]
    for i in range(1, len(rows)):
        if i % 2 == 0:
            style.append(("BACKGROUND", (0, i), (-1, i), colors.HexColor("#f8fafc")))
    t.setStyle(TableStyle(style))
    st += [t, Spacer(1, 6), Paragraph("Dispatch / Sales / Accounting / Tracking are designations with preset permissions. The company admin can tick any permission per user. 'Request' means the user asks the admin, who approves.", S), PageBreak()]
    for title, items in SECTIONS:
        st.append(Paragraph(title, H1))
        st.append(ListFlowable([ListItem(Paragraph(f"<b>{k}.</b> {v}", N), leftIndent=10) for k, v in items], bulletType="bullet", start="•", leftIndent=12))
    st += [Spacer(1, 12), Paragraph("Support: rceva911@gmail.com", S)]
    doc.build(st)
    return buf.getvalue()
