"""Generate sample_bad_students.xlsx for demoing Excel validation & rejection preview."""

from pathlib import Path
from openpyxl import Workbook

OUT_PATH = Path(__file__).resolve().parent.parent / "sample_bad_students.xlsx"


def main():
    wb = Workbook()
    ws = wb.active
    ws.title = "Students"
    ws.append(["Student ID", "Roll No.", "Name", "Branch", "Year", "Section", "Phone", "College Email"])

    rows = [
        # Valid new rows
        ["SZ0501", "25EJCCS501", "Vivaan Malhotra", "CSE", 1, "C", "9876543210", "vivaan.sz0501@jecrc.ac.in"],
        ["SZ0502", "25EJCCS502", "Saanvi Bansal", "ECE", 1, "C", "9876543211", "saanvi.sz0502@jecrc.ac.in"],
        # Bad: gmail typo
        ["SZ0503", "25EJCCS503", "Reyansh Kapoor", "IT", 1, "A", "9876543212", "reyansh@gamil.com"],
        # Bad: wrong college domain
        ["SZ0504", "25EJCCS504", "Aadhya Nair", "CSE", 2, "B", "9876543213", "aadhya@jecrc.ac.in.evil.com"],
        # Bad: duplicate Student ID in file
        ["SZ0501", "25EJCCS505", "Duplicate Kid", "ME", 1, "C", "9876543214", "dup@jecrc.ac.in"],
        # Bad: missing phone
        ["SZ0506", "25EJCCS506", "No Phone Student", "IT", 2, "A", "", "nophone@jecrc.ac.in"],
        # Bad: duplicate Roll No. already in DB (SZ0181 uses 24EJCCS001)
        ["SZ0507", "24EJCCS001", "Roll Conflict", "CSE", 1, "C", "9876543216", "conflict@jecrc.ac.in"],
    ]
    for r in rows:
        ws.append(r)

    wb.save(OUT_PATH)
    print(f"Created {OUT_PATH} ({len(rows)} rows: 2 valid, 5 invalid)")


if __name__ == "__main__":
    main()
