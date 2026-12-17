"""Generate valid, pypdf-readable sample PDF invoices with zero external dependencies."""

from pathlib import Path


def _escape_pdf_text(line: str) -> str:
    return line.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")


def write_simple_pdf(output_path: Path, lines: list[str]) -> None:
    """Write a standards-compliant single-page PDF 1.4 document with Helvetica text lines."""
    stream_cmds = ["BT", "/F1 11 Tf", "50 760 Td", "16 TL"]
    for idx, line in enumerate(lines):
        escaped = _escape_pdf_text(line)
        if idx == 0:
            stream_cmds.append(f"({escaped}) Tj")
        else:
            stream_cmds.append(f"T* ({escaped}) Tj")
    stream_cmds.append("ET")
    stream_bytes = ("\n".join(stream_cmds) + "\n").encode("latin-1")

    objects: list[bytes] = [
        b"1 0 obj\n<< /Type /Catalog /Pages 2 0 R >>\nendobj\n",
        b"2 0 obj\n<< /Type /Pages /Kids [3 0 R] /Count 1 >>\nendobj\n",
        (
            b"3 0 obj\n"
            b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
            b"/Resources << /Font << /F1 4 0 R >> >> /Contents 5 0 R >>\n"
            b"endobj\n"
        ),
        b"4 0 obj\n<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>\nendobj\n",
        (
            f"5 0 obj\n<< /Length {len(stream_bytes)} >>\nstream\n".encode("latin-1")
            + stream_bytes
            + b"endstream\nendobj\n"
        ),
    ]

    output = bytearray(b"%PDF-1.4\n")
    offsets: list[int] = [0]
    for obj in objects:
        offsets.append(len(output))
        output.extend(obj)

    xref_pos = len(output)
    output.extend(f"xref\n0 {len(offsets)}\n".encode("latin-1"))
    output.extend(b"0000000000 65535 f \n")
    for offset in offsets[1:]:
        output.extend(f"{offset:010d} 00000 n \n".encode("latin-1"))

    output.extend(
        (
            f"trailer\n<< /Size {len(offsets)} /Root 1 0 R >>\n"
            f"startxref\n{xref_pos}\n%%EOF\n"
        ).encode("latin-1")
    )

    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_bytes(bytes(output))


def main() -> None:
    sample_dir = Path(__file__).resolve().parent.parent / "sample_data"

    write_simple_pdf(
        sample_dir / "invoice_cloud_infrastructure.pdf",
        [
            "STRATOS CLOUD SYSTEMS INC.",
            "742 Evergreen Tech Park, Austin, TX 78701",
            "Contact Name: Hannah Brooks",
            "Email: hannah.brooks@stratoscloud.io",
            "",
            "INVOICE STATEMENT",
            "Invoice Number: INV-2026-5504",
            "Invoice Date: 2026-12-14",
            "Due Date: 2026-12-22",
            "Payment Terms: Net 7",
            "Company: Stratos Cloud Systems Inc.",
            "",
            "Line Items:",
            "1. Dedicated GPU Inference Cluster (December 2026) - $8,400.00",
            "2. Managed PostgreSQL Multi-AZ Replication - $3,250.00",
            "3. Enterprise 24/7 SLA Support Retainer - $2,800.00",
            "",
            "Subtotal: $14,450.00",
            "Tax: $0.00",
            "Total Due: $14,450.00",
            "",
            "Please remit payment via ACH or Wire referencing INV-2026-5504.",
        ],
    )

    write_simple_pdf(
        sample_dir / "invoice_overdue_legal.pdf",
        [
            "HARBORVIEW LEGAL PARTNERS LLP",
            "1200 Avenue of the Americas, New York, NY 10036",
            "Contact Name: Arthur Pendelton",
            "Email: a.pendelton@harborviewlegal.com",
            "Company: Harborview Legal Partners LLP",
            "",
            "FINAL NOTICE - OVERDUE INVOICE",
            "Invoice Number: INV-2026-3109",
            "Original Invoice Date: 2026-10-15",
            "Due Date: 2026-11-15",
            "Status: PAST DUE - IMMEDIATE PAYMENT REQUIRED",
            "",
            "Services Rendered:",
            "- SaaS Master Services Agreement & DPA Review: $4,200.00",
            "- SOC2 Vendor Contract Compliance Audit: $2,650.00",
            "",
            "Amount Due: $6,850.00",
            "",
            "Urgent: Please process remittance immediately to avoid account hold.",
        ],
    )
    print(f"Generated sample PDF invoices in {sample_dir}")


if __name__ == "__main__":
    main()
