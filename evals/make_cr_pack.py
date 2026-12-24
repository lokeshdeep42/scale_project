"""Synthetic claims for the Starr 2027 change request (day-care claims, non-network co-pay).

Writes evals/cr_pack/claims/<ID>/{bill,discharge}.pdf, evals/cr_pack/claims_index.json and
evals/gold/gold_cr.json.  Layout copies the real claims pack (image-only "scanned" PDFs).
All hospitals are fictional.  Deterministic: re-running rewrites the same bytes.
Expected values are written by hand from the policy wordings, not computed by the rules engine.

Run:  python evals/make_cr_pack.py
"""
from __future__ import annotations

import json
from pathlib import Path

import pymupdf

HERE = Path(__file__).resolve().parent
PACK = HERE / "cr_pack"
GOLD = HERE / "gold" / "gold_cr.json"
W, H, DPI, X, VX, RIGHT = 595, 842, 150, 43, 158, 558

# (admission type, procedure, diagnosis, ICD, history, course)
CATARACT = ("Cataract", "H25.9", "Gradual blurring of vision over several months.")
PNEUMONIA = ("Pneumonia", "J18.9", "Fever and productive cough for five days.")
TYPHOID = ("Typhoid fever", "A01.0", "Continuous fever and weakness for one week.")
CKD = ("Chronic kidney disease", "N18.9", "Known kidney patient on maintenance dialysis.")

# id, policy, patient, age, sex, network, admit, discharge, day-care marker, (diagnosis), procedure,
# room rate, days, lines, hospital, city, bill no, IP no, doctor,
# decision, payable, claim_type, clauses, reason
CASES = [
    ("CR001", "STH2401147", "Dinesh Naidu", 41, "M", True, "2027-01-12", "2027-01-12", True, CATARACT,
     "Phacoemulsification with IOL, right eye", 6000, 1,
     [("Room rent", 6000), ("Surgeon fees", 18000), ("OT charges", 8000), ("Pharmacy", 4000), ("Consumables", 2000),
      ("Admission kit", 500)],
     "Lotus Meadow Eye Hospital", "Chennai", "LMH/2027/40112", "IP710412", "Dr. K. Raman",
     "approve", 38000, "daycare", ["4.3", "5.1", "CR27.1"], "Day-care: room-rent limit not applied; non-payables removed (5.1)"),
    ("CR002", "STH2400777", "Anita Menon", 37, "F", False, "2027-01-05", "2027-01-08", False, PNEUMONIA,
     "Medical management", 5000, 3,
     [("Room rent", 15000), ("Nursing charges", 3000), ("Doctor visit charges", 4500), ("Pharmacy", 8000),
      ("Diagnostics", 3500), ("Toiletries", 300)],
     "Greenfield Harbor Hospital", "Kochi", "GHH/2027/11805", "IP482617", "Dr. P. Sinha",
     "partial", 28900, "inpatient", ["5.1", "CR27.2"], "Non-payables removed (5.1); non-network co-pay 15%"),
    ("CR003", "STH2403219", "Venkat Iyer", 70, "M", False, "2027-01-10", "2027-01-14", False, PNEUMONIA,
     "Medical management", 5000, 4,
     [("Room rent", 20000), ("Nursing charges", 4000), ("Doctor visit charges", 6000), ("Pharmacy", 12000),
      ("Diagnostics", 6000), ("Attendant charges", 800)],
     "Silverbrook Care Hospital", "Pune", "SBC/2027/22931", "IP593184", "Dr. S. Mehta",
     "partial", 33600, "inpatient", ["5.1", "6.1", "CR27.2"],
     "Non-payables removed (5.1); co-pay 20% + non-network 15% capped at 30%"),
    ("CR004", "STH2400407", "Sunita Pillai", 66, "F", False, "2027-01-20", "2027-01-20", True, CKD,
     "Haemodialysis", 4500, 1,
     [("Room rent", 4500), ("Doctor visit charges", 3000), ("Nursing charges", 1500), ("Pharmacy", 6000),
      ("Consumables", 2000), ("Diagnostics", 3000)],
     "Amberleaf Kidney Hospital", "Coimbatore", "AKH/2027/30457", "IP664920", "Dr. A. Thomas",
     "partial", 15000, "daycare", ["6.1", "CR27.1", "CR27.2"],
     "Day-care: room-rent limit not applied; co-pay 10% + non-network 15%"),
    ("CR005", "STH2402664", "Arvind Kulkarni", 71, "M", False, "2027-01-18", "2027-01-18", True, CATARACT,
     "Phacoemulsification with IOL, left eye", 5000, 1,
     [("Room rent", 5000), ("Surgeon fees", 20000), ("OT charges", 8000), ("Implants", 12000), ("Pharmacy", 3000),
      ("Consumables", 2000)],
     "Coral Ridge Vision Hospital", "Nagpur", "CRV/2027/51766", "IP728305", "Dr. N. Desai",
     "partial", 21000, "daycare", ["4.3", "6.1", "CR27.1", "CR27.2"],
     "Day-care: cataract sub-limit INR 30,000 (4.3); co-pay 20% + non-network 15% capped at 30%"),
    ("CR006", "STH2402479", "Mohan Joshi", 36, "M", False, "2026-12-15", "2026-12-15", True, CATARACT,
     "Phacoemulsification with IOL, right eye", 9000, 1,
     [("Room rent", 9000), ("Surgeon fees", 12000), ("OT charges", 6000), ("Pharmacy", 3000), ("Consumables", 1000)],
     "Maplestone Eye Institute", "Indore", "MEI/2026/63209", "IP351876", "Dr. R. Iyengar",
     "partial", 22000, "inpatient", ["4.1", "4.2", "4.3"],
     "Admitted before 1 Jan 2027: room-rent limit and proportionate deduction apply (4.1, 4.2); no network co-pay"),
    ("CR007", "STH2401147", "Dinesh Naidu", 41, "M", False, "2027-01-01", "2027-01-03", False, TYPHOID,
     "Medical management", 3000, 2,
     [("Room rent", 6000), ("Nursing charges", 2000), ("Doctor visit charges", 3000), ("Pharmacy", 5000),
      ("Diagnostics", 4000)],
     "Riverstone General Hospital", "Mysuru", "RGH/2027/70018", "IP805263", "Dr. V. Nair",
     "partial", 17000, "inpatient", ["CR27.2"], "Non-network co-pay 15%"),
    ("CR008", "STH2401147", "Dinesh Naidu", 41, "M", False, "2026-12-20", "2026-12-22", False, TYPHOID,
     "Medical management", 3000, 2,
     [("Room rent", 6000), ("Nursing charges", 2000), ("Doctor visit charges", 3000), ("Pharmacy", 4000),
      ("Diagnostics", 3000)],
     "Cedar Hollow Hospital", "Salem", "CHH/2026/80944", "IP917540", "Dr. M. Joseph",
     "approve", 18000, "inpatient", [], "Admitted before 1 Jan 2027: payable as per policy; no network co-pay"),
]
KEYS = ("id", "policy", "name", "age", "sex", "network", "admit", "discharge", "daycare", "dx", "procedure", "rate",
        "days", "lines", "hospital", "city", "bill_no", "ip_no", "doctor", "decision", "payable", "claim_type",
        "clauses", "reason")


def text(page, x, y, s, size=11.5, font="helv"):
    page.insert_text((x, y), s, fontsize=size, fontname=font)


def right(page, y, s, size=11.5, font="cour"):
    text(page, RIGHT - 30 - pymupdf.get_text_length(s, font, size), y, s, size, font)


def labelled(page, y, rows):
    for label, value in rows:
        text(page, X, y, f"{label}:", font="hebo")
        text(page, VX, y, str(value))
        y += 19
    return y


def bill(page, c):
    text(page, X, 50, c["hospital"], 20, "hebo")
    text(page, X, 68, f"{c['city']}  |  GSTIN 29AAACX{c['id'][2:]}4Q1Z5", 10)
    text(page, X, 99, "FINAL BILL / INVOICE", 15, "hebo")
    y = labelled(page, 122, [
        ("Bill No", c["bill_no"]), ("Bill Date", c["discharge"]), ("Patient", c["name"]),
        ("Age / Sex", f"{c['age']} / {c['sex']}"), ("Policy No", c["policy"]), ("Admitted", c["admit"]),
        ("Discharged", c["discharge"]), ("Room", f"Single room @ Rs {c['rate']:,}/day x {c['days']}")])
    page.draw_line((X - 3, y), (RIGHT, y))
    y += 17
    text(page, X, y, "Particulars", font="hebo")
    right(page, y, "Amount (Rs)", font="hebo")
    for desc, amount in c["lines"]:
        y += 19
        text(page, X, y, desc)
        right(page, y, f"{amount:,.2f}")
    y += 10
    page.draw_line((X - 3, y), (RIGHT, y))
    y += 19
    text(page, X, y, "TOTAL", 13, "hebo")
    right(page, y, f"{sum(a for _, a in c['lines']):,.2f}", 12.5)
    text(page, X, y + 36, "Authorised signatory", 10.5)
    text(page, X + 10, y + 58, "S. Patil", 14, "heit")


def discharge(page, c):
    dx, icd, history = c["dx"]
    text(page, X, 50, c["hospital"], 18, "hebo")
    text(page, X, 82, "DISCHARGE SUMMARY", 14, "hebo")
    rows = [("Name", c["name"]), ("Age", f"{c['age']} years"), ("Sex", c["sex"]), ("IP No", c["ip_no"])]
    if c["daycare"]:
        rows.append(("Admission type", "Day care procedure"))
    rows += [("Date of admission", c["admit"]), ("Date of discharge", c["discharge"]),
             ("Diagnosis", f"{dx} ({icd})"), ("Procedure", c["procedure"]), ("Treating doctor", c["doctor"])]
    y = labelled(page, 111, rows) + 14
    text(page, X, y, f"History: {history}")
    y += 30
    text(page, X, y, "Course in hospital:", font="hebo")
    done = "Procedure done" if c["procedure"] != "Medical management" else "Medical management done"
    for line in (f"Patient presented for treatment of {dx.lower()}.", f"{done}. Recovery uneventful.",
                 "Discharged in stable condition. Review after 7 days."):
        y += 18
        text(page, X, y, line)


def save_scan(draw, case, path: Path):
    """Draw as vector, then store as an image-only page like the scanned claims pack."""
    with pymupdf.open() as src, pymupdf.open() as out:
        page = src.new_page(width=W, height=H)
        draw(page, case)
        pix = page.get_pixmap(dpi=DPI, colorspace=pymupdf.csGRAY)
        scan = out.new_page(width=W, height=H)
        scan.insert_image(scan.rect, pixmap=pix)
        # MuPDF gives the image a random resource name; rename it so re-runs produce identical bytes
        xref, name, content = scan.get_images()[0][0], scan.get_images()[0][7], scan.get_contents()[0]
        out.update_stream(content, out.xref_stream(content).replace(name.encode(), b"Im0"))
        out.xref_set_key(scan.xref, "Resources", f"<</XObject<</Im0 {xref} 0 R>>>>")
        out.set_metadata({})
        out.save(path, deflate=True, garbage=3, no_new_id=True)


def main():
    index, gold = [], []
    for row in CASES:
        c = dict(zip(KEYS, row, strict=True))
        folder = PACK / "claims" / c["id"]
        folder.mkdir(parents=True, exist_ok=True)
        save_scan(bill, c, folder / "bill.pdf")
        save_scan(discharge, c, folder / "discharge.pdf")
        index.append({"claim_id": c["id"], "policy_number": c["policy"], "files": ["bill.pdf", "discharge.pdf"],
                      "network": c["network"]})
        gold.append({"claim_id": c["id"], "decision": c["decision"], "payable_amount": c["payable"],
                     "reason": c["reason"], "policy_clauses": c["clauses"], "patient_name": c["name"],
                     "admission_date": c["admit"], "discharge_date": c["discharge"], "diagnosis": c["dx"][0],
                     "total_billed": sum(a for _, a in c["lines"]), "claim_type": c["claim_type"],
                     "network": c["network"]})
    GOLD.parent.mkdir(parents=True, exist_ok=True)
    for path, data in ((PACK / "claims_index.json", index), (GOLD, gold)):
        path.write_text(json.dumps(data, indent=1) + "\n", encoding="utf-8", newline="\n")
    print(f"wrote {len(index)} claims to {PACK} and {GOLD}")


if __name__ == "__main__":
    main()
