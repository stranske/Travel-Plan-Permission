"""Export utilities for accounting integrations."""

from __future__ import annotations

import csv
import io
from collections.abc import Iterable, Iterator
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from urllib.parse import urlsplit
from zipfile import ZipFile

from .csv_export import csv_literal_text
from .models import ExpenseReport
from .receipt_delivery import ReceiptDelivery

ExportRow = dict[str, str]


def _preserve_xlsx_carriage_returns(content: bytes) -> bytes:
    """Escape raw CRs that the optional non-lxml writer leaves in worksheet XML.

    XML parsers normalize literal CR/CRLF to LF. Character references preserve
    the original text on reload, just as openpyxl's lxml backend already does.
    """
    output = io.BytesIO()
    with ZipFile(io.BytesIO(content)) as source:
        replacements = {}
        for name in source.namelist():
            if name.startswith("xl/worksheets/") and name.endswith(".xml"):
                data = source.read(name)
                if b"\r" in data:
                    replacements[name] = data.replace(b"\r", b"&#13;")
        if not replacements:
            return content
        with ZipFile(output, "w") as target:
            for entry in source.infolist():
                replacement = replacements.get(entry.filename)
                target.writestr(
                    entry,
                    replacement if replacement is not None else source.read(entry),
                )
    return output.getvalue()


def _excel_amount_number_format(currency: str) -> str:
    """Return an Excel number format matching the expense ISO currency code."""

    code = currency.strip().upper()
    if code == "USD":
        return "$#,##0.00"
    return f"[${code} ]#,##0.00"


def _is_receipt_hyperlink(value: str) -> bool:
    """Keep malformed or non-web receipt text visible without a clickable target."""
    try:
        target = urlsplit(value)
    except ValueError:
        return False
    return target.scheme in {"http", "https"} and bool(target.hostname)


class ExportService:
    """Generate CSV and Excel exports for expense reports."""

    schema = ["date", "vendor", "amount", "category", "cost_center", "receipt_link"]

    def __init__(self, *, receipt_delivery: ReceiptDelivery | None = None) -> None:
        self.receipt_delivery = receipt_delivery

    def _validate_batch(self, reports: Iterable[ExpenseReport]) -> list[ExpenseReport]:
        materialized = list(reports)
        if len(materialized) > 100:
            raise ValueError("Batch export supports up to 100 expense reports")
        return materialized

    def _build_filename(self, ext: str, batch_id: str, now: datetime) -> str:
        return f"expense_export_{now.date().isoformat()}_{batch_id}.{ext}"

    def _receipt_reference(self, reference: str, now: datetime) -> str:
        if self.receipt_delivery is None:
            raise ValueError(
                "Receipt delivery is not configured; select local-reference with "
                "TPP_RECEIPT_ROOT or configure a hosted signer and verifier."
            )
        return self.receipt_delivery.resolve(reference, now)

    def _iter_rows(
        self, reports: list[ExpenseReport], now: datetime
    ) -> Iterator[tuple[ExportRow, str]]:
        for report in reports:
            for expense in report.expenses:
                reimbursable_amount = expense.reimbursable_amount()
                try:
                    amount = reimbursable_amount.quantize(Decimal("0.01"))
                except InvalidOperation as exc:
                    raise ValueError(
                        f"Expense report {report.report_id} cannot export "
                        f"{expense.category.value} amount {reimbursable_amount}: "
                        "the amount exceeds the supported two-decimal representation"
                    ) from exc
                receipt_link = (
                    self._receipt_reference(expense.receipt_url, now) if expense.receipt_url else ""
                )
                yield (
                    {
                        "date": expense.expense_date.isoformat(),
                        "vendor": expense.vendor or "",
                        "amount": f"{amount:.2f}",
                        "category": expense.category.value,
                        "cost_center": report.cost_center or "",
                        "receipt_link": receipt_link,
                    },
                    expense.currency,
                )

    def to_csv(
        self,
        reports: Iterable[ExpenseReport],
        *,
        batch_id: str,
        now: datetime | None = None,
    ) -> tuple[str, str]:
        """Return filename and UTF-8 CSV content."""

        current_time = now or datetime.now(UTC)
        materialized = self._validate_batch(reports)
        rows = self._iter_rows(materialized, current_time)

        output = io.StringIO(newline="")
        writer = csv.DictWriter(output, fieldnames=self.schema)
        writer.writeheader()
        for row, _currency in rows:
            for field in ("vendor", "cost_center", "receipt_link"):
                row[field] = csv_literal_text(row[field])
            writer.writerow(row)

        filename = self._build_filename("csv", batch_id, current_time)
        return filename, output.getvalue()

    def to_excel(
        self,
        reports: Iterable[ExpenseReport],
        *,
        batch_id: str,
        now: datetime | None = None,
    ) -> tuple[str, bytes]:
        """Return filename and Excel binary content."""

        from openpyxl import Workbook

        current_time = now or datetime.now(UTC)
        materialized = self._validate_batch(reports)
        rows = self._iter_rows(materialized, current_time)

        wb = Workbook()
        ws = wb.active
        ws.title = "Expenses"
        ws.append(self.schema)
        amount_column = self.schema.index("amount") + 1
        for row, currency in rows:
            ws.append(
                [
                    row["date"],
                    row["vendor"],
                    float(row["amount"]),
                    row["category"],
                    row["cost_center"],
                    row["receipt_link"],
                ]
            )
            appended_row = ws.max_row
            ws.cell(row=appended_row, column=amount_column).number_format = (
                _excel_amount_number_format(currency)
            )
            # Override openpyxl's formula/error inference for untrusted text.
            for field in ("vendor", "cost_center", "receipt_link"):
                ws.cell(row=appended_row, column=self.schema.index(field) + 1).data_type = "s"
            receipt_cell = ws.cell(row=appended_row, column=self.schema.index("receipt_link") + 1)
            if _is_receipt_hyperlink(row["receipt_link"]):
                receipt_cell.hyperlink = row["receipt_link"]
                receipt_cell.style = "Hyperlink"
        ws.column_dimensions["A"].width = 12
        ws.column_dimensions["B"].width = 20
        ws.column_dimensions["C"].width = 14
        ws.column_dimensions["D"].width = 18
        ws.column_dimensions["E"].width = 16
        ws.column_dimensions["F"].width = 32

        buffer = io.BytesIO()
        wb.save(buffer)

        filename = self._build_filename("xlsx", batch_id, current_time)
        return filename, _preserve_xlsx_carriage_returns(buffer.getvalue())
