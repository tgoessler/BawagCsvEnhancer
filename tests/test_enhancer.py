import csv
import io
import re
import runpy
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime
from pathlib import Path
from typing import BinaryIO
from unittest.mock import patch

import enhancer


VALID_IBAN = "AT611904300234573201"
VALID_BIC = "BKAUATWW"
ACCOUNT = "AT123456789012345678"
EXPECTED_OUTPUT_COLUMNS = [
    "account",
    "description",
    "transaction_type",
    "reference",
    "booking_date",
    "value_date",
    "amount",
    "currency",
    "counterparty",
    "counterparty_iban",
    "counterparty_bic",
]


def transaction_line(
    description: str = "Payment",
    transaction_type: str = "ZA",
    reference: str = "123456789",
    extra: str = "",
    booking_date: str = "01.01.2025",
    value_date: str = "02.01.2025",
    amount: str = "+1,00",
    currency: str = "EUR",
    account: str = ACCOUNT,
) -> str:
    suffix = f"|{extra}" if extra else ""
    return (
        f"{account};{description} {transaction_type}/{reference}{suffix};"
        f"{booking_date};{value_date};{amount};{currency}"
    )


def counterparty_row(
    description: str,
    transaction_type: str,
    extra: str,
) -> dict[str, str]:
    return {
        "description": description,
        "transaction_type": transaction_type,
        "extra": extra,
    }


def output_row(**overrides: str) -> dict[str, str]:
    row = {column: "" for column in enhancer.OUTPUT_COLUMNS}
    row.update(overrides)
    return row


class TextAndAccountTests(unittest.TestCase):
    def test_is_valid_iban_accepts_valid_and_rejects_invalid_values(self) -> None:
        self.assertTrue(enhancer.is_valid_iban(VALID_IBAN))
        self.assertFalse(enhancer.is_valid_iban("AT12"))
        self.assertFalse(enhancer.is_valid_iban("AT611904300234573202"))

    def test_find_account_skips_invalid_iban_and_returns_valid_iban_with_bic(self) -> None:
        value = (
            "AT611904300234573202 invalid | "
            f"{VALID_BIC} {VALID_IBAN}|Alice Example"
        )

        match = enhancer.find_account(value)

        self.assertIsNotNone(match)
        assert match is not None
        self.assertEqual(match.group("iban"), VALID_IBAN)
        self.assertEqual(match.group("bic"), VALID_BIC)

    def test_find_account_returns_none_without_valid_iban(self) -> None:
        self.assertIsNone(enhancer.find_account("No account data"))

    def test_clean_text_normalizes_backslashes_and_whitespace(self) -> None:
        self.assertEqual(
            enhancer.clean_text("  Alice\\\\Example\t GmbH  "),
            "Alice Example GmbH",
        )

    def test_clean_extra_removes_valid_account_but_preserves_invalid_account(self) -> None:
        self.assertEqual(
            enhancer.clean_extra(f"{VALID_BIC} {VALID_IBAN}|Alice Example"),
            "Alice Example",
        )
        invalid = "AT611904300234573202"
        self.assertEqual(enhancer.clean_extra(f"{invalid}|Reference"), f"{invalid} Reference")

    def test_clean_merchant_removes_marker_and_location(self) -> None:
        self.assertEqual(
            enhancer.clean_merchant("00STO Example Shop\\\\Vienna"),
            "Example Shop",
        )


class CounterpartyExtractionTests(unittest.TestCase):
    def test_extracts_counterparty_from_iban_and_bic(self) -> None:
        result = enhancer.extract_counterparty(
            counterparty_row(
                "Transfer",
                "ZA",
                f"{VALID_BIC} {VALID_IBAN}|Alice Example|Reference",
            )
        )

        self.assertEqual(
            result,
            {
                "counterparty": "Alice Example",
                "counterparty_iban": VALID_IBAN,
                "counterparty_bic": VALID_BIC,
            },
        )

    def test_keeps_account_data_when_counterparty_name_is_missing(self) -> None:
        result = enhancer.extract_counterparty(
            counterparty_row("Transfer", "ZA", f"{VALID_BIC} {VALID_IBAN}")
        )

        self.assertEqual(result["counterparty"], "")
        self.assertEqual(result["counterparty_iban"], VALID_IBAN)
        self.assertEqual(result["counterparty_bic"], VALID_BIC)

    def test_extracts_name_after_iban_without_bic_or_pipe_separator(self) -> None:
        result = enhancer.extract_counterparty(
            counterparty_row("Transfer", "FE", f"{VALID_IBAN} Synthetic Person")
        )

        self.assertEqual(result["counterparty"], "Synthetic Person")
        self.assertEqual(result["counterparty_iban"], VALID_IBAN)
        self.assertEqual(result["counterparty_bic"], "")

    def test_extracts_eleven_character_bic(self) -> None:
        result = enhancer.extract_counterparty(
            counterparty_row(
                "Transfer",
                "OG",
                f"{VALID_BIC}XXX {VALID_IBAN}|Synthetic Company",
            )
        )

        self.assertEqual(result["counterparty"], "Synthetic Company")
        self.assertEqual(result["counterparty_bic"], f"{VALID_BIC}XXX")

    def test_iban_rule_has_precedence_over_card_rule(self) -> None:
        result = enhancer.extract_counterparty(
            counterparty_row(
                "Bezahlung Karte",
                "MC",
                f"Terminal|Card Merchant|{VALID_BIC} {VALID_IBAN}|Bank Party",
            )
        )

        self.assertEqual(result["counterparty"], "Bank Party")
        self.assertEqual(result["counterparty_iban"], VALID_IBAN)

    def test_extracts_new_card_payment_and_credit_merchants(self) -> None:
        for description in ("Bezahlung Karte", "Gutschrift Karte"):
            with self.subTest(description=description):
                result = enhancer.extract_counterparty(
                    counterparty_row(
                        description,
                        "MC",
                        "Terminal|00STO Card Shop\\\\Vienna",
                    )
                )
                self.assertEqual(result["counterparty"], "Card Shop")

    def test_extracts_old_pos_credit_merchant(self) -> None:
        result = enhancer.extract_counterparty(
            counterparty_row(
                "Gutschrift POS Terminal",
                "VD",
                "Terminal|POS Credit Shop\\\\Graz",
            )
        )

        self.assertEqual(result["counterparty"], "POS Credit Shop")

    def test_extracts_pos_merchant_from_first_extra_segment(self) -> None:
        result = enhancer.extract_counterparty(
            counterparty_row("POS Einkauf", "VD", "POS Shop\\\\Linz|Reference")
        )

        self.assertEqual(result["counterparty"], "POS Shop")

    def test_extracts_old_card_merchant_from_description(self) -> None:
        result = enhancer.extract_counterparty(
            counterparty_row(
                "Synthetic Card Shop 0027N K4   29.11. 13:12|",
                "MC",
                "",
            )
        )

        self.assertEqual(result["counterparty"], "Synthetic Card Shop")
        self.assertEqual(result["counterparty_iban"], "")
        self.assertEqual(result["counterparty_bic"], "")

    def test_extracts_legacy_counterparty(self) -> None:
        result = enhancer.extract_counterparty(
            counterparty_row(
                "Legacy transfer",
                "ZA",
                "Synthetic Person 60000 00516172428",
            )
        )

        self.assertEqual(result["counterparty"], "Synthetic Person")

    def test_ignores_cash_withdrawals_and_card_statements(self) -> None:
        cases = (
            ("Auszahlung Karte", "AUTOMAT   00001234 K010 01.01. 12:00"),
            ("Mastercard GOLD 202601", "Mastercard GOLD 202601|1"),
        )
        for description, extra in cases:
            with self.subTest(description=description):
                result = enhancer.extract_counterparty(
                    counterparty_row(description, "MC", extra)
                )
                self.assertEqual(result["counterparty"], "")

    def test_incomplete_special_formats_do_not_create_counterparty(self) -> None:
        cases = (
            counterparty_row("Bezahlung Karte", "MC", "Terminal"),
            counterparty_row("Bezahlung Karte", "MC", r"Terminal|\\Location"),
            counterparty_row("Gutschrift POS", "VD", "Terminal"),
            counterparty_row("Gutschrift POS", "VD", r"Terminal|\\Location"),
            counterparty_row("POS transaction", "VD", r"\\Location"),
            counterparty_row(r"\\Location 0027N K4", "MC", ""),
            counterparty_row("Legacy transfer", "ZA", r"\\ 60000 00516172428"),
        )
        for row in cases:
            with self.subTest(row=row):
                result = enhancer.extract_counterparty(row)
                self.assertEqual(result["counterparty"], "")

    def test_returns_empty_counterparty_when_no_rule_matches(self) -> None:
        result = enhancer.extract_counterparty(
            counterparty_row("Service fee", "SG", "Unrecognized data")
        )

        self.assertEqual(
            result,
            {
                "counterparty": "",
                "counterparty_iban": "",
                "counterparty_bic": "",
            },
        )


class FileProcessingTests(unittest.TestCase):
    def write_input(self, path: Path, lines: list[str]) -> None:
        path.write_text("\n".join(lines) + "\n", encoding="cp1252")

    def test_deduplicate_rows_keeps_bank_and_card_identifiers_separate(self) -> None:
        bank = output_row(
            account=ACCOUNT, transaction_type="ZA", reference="123456789", amount="-1,00"
        )
        card = output_row(
            account=ACCOUNT, counterparty_iban="123456789", amount="-2,00"
        )
        unidentified = output_row(account=ACCOUNT, description="Unidentified payment")

        rows = list(enhancer.deduplicate_rows([
            bank, card, {**bank, "amount": "-9,00"}, {**card, "amount": "-8,00"},
            unidentified, unidentified,
        ]))

        self.assertEqual(rows, [bank, card, unidentified, unidentified])

    def test_deduplicate_card_settlements_requires_all_details_to_match(self) -> None:
        settlement = output_row(
            account=ACCOUNT, description="EINZUGSBETRAG", booking_date="02.01.2025",
            value_date="01.01.2025", amount="+12,34", currency="EUR",
        )
        distinct = [
            {**settlement, "account": "AT987654321098765432"},
            {**settlement, "booking_date": "03.01.2025"},
            {**settlement, "value_date": "02.01.2025"},
            {**settlement, "amount": "+12,35"},
            {**settlement, "currency": "USD"},
        ]

        rows = list(enhancer.deduplicate_rows([settlement, *distinct, settlement, *distinct]))

        self.assertEqual(rows, [settlement, *distinct])

    def test_parse_credit_card_rows_preserves_identifier_and_empty_fields(self) -> None:
        reference = "01234567890123456789012"
        with tempfile.TemporaryDirectory() as directory:
            input_path = Path(directory) / "card.csv"
            self.write_input(
                input_path,
                [f"{ACCOUNT};Example Shop...|{reference};21.01.2025;19.01.2025;-1.234,56;EUR"],
            )

            rows = list(enhancer.parse_input_file(input_path))

        self.assertEqual(len(rows), 1)
        self.assertEqual(list(rows[0]), EXPECTED_OUTPUT_COLUMNS)
        self.assertEqual(rows[0], {
            "account": ACCOUNT,
            "description": "Example Shop.",
            "transaction_type": "",
            "reference": "",
            "booking_date": "21.01.2025",
            "value_date": "19.01.2025",
            "amount": "-1.234,56",
            "currency": "EUR",
            "counterparty": "Example Shop...",
            "counterparty_iban": reference,
            "counterparty_bic": "",
        })

    def test_parse_credit_card_cash_withdrawal_fees_without_identifiers(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            input_path = root / "card.csv"
            output = root / "output.csv"
            fee = (
                f"{ACCOUNT};Cash withdrawal fee|BARAUSZAHLUNGSGEBUEHR;"
                "21.01.2025;19.01.2025;-3,00;EUR"
            )
            self.write_input(input_path, [fee, fee])

            self.assertEqual(enhancer.parse_files([input_path], output), 2)

            with output.open("r", encoding="utf-8-sig", newline="") as output_file:
                reader = csv.DictReader(output_file, delimiter=";")
                self.assertEqual(reader.fieldnames, EXPECTED_OUTPUT_COLUMNS)
                rows = list(reader)

        self.assertEqual(rows, [output_row(
            account=ACCOUNT,
            description="Cash withdrawal fee BARAUSZAHLUNGSGEBUEHR",
            booking_date="21.01.2025",
            value_date="19.01.2025",
            amount="-3,00",
            currency="EUR",
        )] * 2)

    def test_parse_credit_card_details_and_deduplicate_shared_id_fees_separately(self) -> None:
        identifier = "01234567890123456789012"
        withdrawal_id = "00000000000000000000023"
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            input_path = root / "card.csv"
            output = root / "output.csv"
            fee = f"{ACCOUNT};Manipulationsentgelt|USD 15,00|{identifier};21.01.2025;19.01.2025;-0,20;EUR"
            purchase = f"{ACCOUNT};Example Shop|USD 15,00|{identifier};21.01.2025;19.01.2025;-12,34;EUR"
            withdrawal = (
                f"{ACCOUNT};Cash withdrawal|Example ATM {VALID_IBAN}|{withdrawal_id};"
                "21.01.2025;19.01.2025;-50,00;EUR"
            )
            self.write_input(input_path, [
                fee, purchase, withdrawal, fee.replace("-0,20", "-0,21"),
                purchase.replace("-12,34", "-12,35"),
            ])

            self.assertEqual(enhancer.parse_files([input_path], output), 3)

            with output.open("r", encoding="utf-8-sig", newline="") as output_file:
                reader = csv.DictReader(output_file, delimiter=";")
                self.assertEqual(reader.fieldnames, EXPECTED_OUTPUT_COLUMNS)
                rows = list(reader)

        self.assertEqual(rows, [
            output_row(
                account=ACCOUNT, description=description, counterparty=counterparty,
                counterparty_iban=number, booking_date="21.01.2025", value_date="19.01.2025",
                amount=amount, currency="EUR",
            )
            for description, counterparty, number, amount in (
                ("Manipulationsentgelt USD 15,00", "Manipulationsentgelt", identifier, "-0,20"),
                ("Example Shop USD 15,00", "Example Shop", identifier, "-12,34"),
                (f"Cash withdrawal Example ATM {VALID_IBAN}", "Cash withdrawal", withdrawal_id, "-50,00"),
            )
        ])

    def test_parse_files_removes_duplicate_settlements_but_keeps_other_unreferenced_rows(self) -> None:
        reference = "01234567890123456789012"
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            card = root / "card.csv"
            bank = root / "bank.csv"
            output = root / "output.csv"
            settlement = f"{ACCOUNT};EINZUGSBETRAG;01.01.2025;01.01.2025;+12,34;EUR"
            self.write_input(card, [
                f"{ACCOUNT};Example Shop|{reference};01.01.2025;02.01.2025;-12,34;EUR",
                settlement,
                settlement,
                f"{ACCOUNT};MANIPULATIONSENTGELT GBR;02.01.2025;02.01.2025;-1,00;EUR",
            ])
            self.write_input(bank, [transaction_line()])

            count = enhancer.parse_files([card, bank, card], output)

            with output.open("r", encoding="utf-8-sig", newline="") as output_file:
                reader = csv.DictReader(output_file, delimiter=";")
                self.assertEqual(reader.fieldnames, EXPECTED_OUTPUT_COLUMNS)
                rows = list(reader)

        self.assertEqual(count, 5)
        self.assertEqual([row["reference"] for row in rows], ["123456789"] + [""] * 4)
        self.assertEqual([row["description"] for row in rows[1:]], [
            "MANIPULATIONSENTGELT GBR", "MANIPULATIONSENTGELT GBR", "Example Shop", "EINZUGSBETRAG",
        ])
        for row in rows[1:]:
            with self.subTest(description=row["description"]):
                expected_identifier = reference if row["description"] == "Example Shop" else ""
                self.assertEqual(row["counterparty_iban"], expected_identifier)
                expected_counterparty = row["description"] if expected_identifier else ""
                self.assertEqual(row["counterparty"], expected_counterparty)
                for column in ("transaction_type", "counterparty_bic"):
                    self.assertEqual(row[column], "")

    def test_credit_card_counterparty_normalizes_text_with_or_without_identifier(self) -> None:
        cases = (
            (r"  Example\\Shop..  |01234567890123456789012", "Example Shop..", "Example Shop."),
            ("  EINZUGSBETRAG  ", "", "EINZUGSBETRAG"),
            ("MANIPULATIONSENTGELT GBR", "", "MANIPULATIONSENTGELT GBR"),
            ("Example Shop", "", "Example Shop"),
        )
        with tempfile.TemporaryDirectory() as directory:
            input_path = Path(directory) / "card.csv"
            for description, counterparty, expected_description in cases:
                with self.subTest(description=description):
                    self.write_input(input_path, [
                        f"{ACCOUNT};{description};01.01.2025;01.01.2025;-1,00;EUR",
                    ])

                    rows = list(enhancer.parse_input_file(input_path))

                    self.assertEqual(rows[0]["counterparty"], counterparty)
                    self.assertEqual(rows[0]["description"], expected_description)

    def test_credit_card_sorting_uses_booking_dates_not_identifiers(self) -> None:
        cases = [
            ("Old year", "99999999999999999999999", "31.12.2024", "03.01.2025"),
            ("New year", "11111111111111111111111", "01.01.2025", "31.12.2024"),
            ("Settlement", "", "01.02.2025", "01.02.2025"),
            ("Same date", "22222222222222222222222", "01.01.2025", "01.01.2025"),
        ]
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            input_path = root / "card.csv"
            output = root / "output.csv"
            self.write_input(input_path, [
                f"{ACCOUNT};{description}{'|' + identifier if identifier else ''};{booking_date};{value_date};-1,00;EUR"
                for description, identifier, booking_date, value_date in cases
            ])

            self.assertEqual(enhancer.parse_files([input_path], output), 4)

            with output.open("r", encoding="utf-8-sig", newline="") as output_file:
                rows = list(csv.DictReader(output_file, delimiter=";"))

        self.assertEqual([row["description"] for row in rows], [
            "Settlement", "New year", "Same date", "Old year",
        ])
        self.assertTrue(all(row["reference"] == "" for row in rows))

    def test_invalid_card_booking_date_is_not_hidden_by_deduplication(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            input_path = root / "card.csv"
            output = root / "output.csv"
            valid = f"{ACCOUNT};Example Shop|01234567890123456789012;29.02.2024;01.03.2024;-1,00;EUR"
            invalid = valid.replace("29.02.2024", "29.02.2025")
            self.write_input(input_path, [valid, invalid])
            output.write_bytes(b"existing output")

            message = f"Line 2 in '{input_path}' has an invalid credit card booking date."
            with self.assertRaisesRegex(ValueError, re.escape(message)):
                enhancer.parse_files([input_path], output, input_format="credit-card")

            self.assertEqual(output.read_bytes(), b"existing output")
            self.assertEqual(list(root.glob(".output.csv.*.tmp")), [])

    def test_parse_credit_card_rejects_malformed_rows_and_preserves_output(self) -> None:
        descriptions = (
            "Shop|ABC123",
            "Shop|",
            "Shop|123|456",
            "Shop| |123",
            "Shop|USD 15,00|ABC123",
            "Shop|USD 15,00|Extra|123",
            "Shop ZA/12345|USD 15,00|123",
            "Cash withdrawal fee|BARAUSZAHLUNGSGEBUEHRX",
            "Cash withdrawal fee|BARAUSZAHLUNGSGEBUEHR|123",
            "",
        )
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            input_path = root / "card.csv"
            output = root / "output.csv"
            output.write_bytes(b"existing output")
            for description in descriptions:
                with self.subTest(description=description):
                    self.write_input(input_path, [
                        f"{ACCOUNT};Shop|01234567890123456789012;01.01.2025;02.01.2025;-1,00;EUR",
                        f"{ACCOUNT};{description};01.01.2025;02.01.2025;-1,00;EUR",
                    ])
                    with self.assertRaisesRegex(ValueError, "Line 2 .*expected format"):
                        enhancer.parse_files([input_path], output)
                    self.assertEqual(output.read_bytes(), b"existing output")
                    self.assertEqual(list(root.glob(".output.csv.*.tmp")), [])

    def test_parse_input_file_collapses_consecutive_periods_in_description(self) -> None:
        cases = (
            ("Payment... pending..", "", "Payment. pending."),
            ("Payment.", "Reference.... end..", "Payment. Reference. end."),
            ("Version 1.2", "", "Version 1.2"),
            ("Payment", "", "Payment"),
            ("", "Reference...", "Reference."),
        )
        with tempfile.TemporaryDirectory() as temporary_directory:
            input_path = Path(temporary_directory) / "input.csv"
            for description, extra, expected in cases:
                with self.subTest(description=description, extra=extra):
                    self.write_input(
                        input_path,
                        [transaction_line(description=description, extra=extra)],
                    )

                    rows = list(enhancer.parse_input_file(input_path))

                    self.assertEqual(rows[0]["description"], expected)

    def test_description_normalization_preserves_other_columns(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            input_path = Path(directory) / "input.csv"
            self.write_input(
                input_path,
                [transaction_line(extra=f"{VALID_IBAN}|Example.. Ltd.", amount="-1.234,56")],
            )

            row = next(enhancer.parse_input_file(input_path))

            self.assertEqual(row["description"], "Payment Example. Ltd.")
            self.assertEqual(row["counterparty"], "Example.. Ltd.")
            self.assertEqual(row["booking_date"], "01.01.2025")
            self.assertEqual(row["amount"], "-1.234,56")

    def test_parse_input_file_parses_every_output_column(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            input_path = Path(directory) / "input.csv"
            self.write_input(
                input_path,
                [
                    transaction_line(
                        description="Invoice payment",
                        extra=f"{VALID_BIC} {VALID_IBAN}|Alice Example",
                        booking_date="31.01.2025",
                        value_date="01.02.2025",
                        amount="-1.234,56",
                    )
                ],
            )

            rows = list(enhancer.parse_input_file(input_path))

            self.assertEqual(len(rows), 1)
            expected = {
                "account": ACCOUNT,
                "description": "Invoice payment Alice Example",
                "transaction_type": "ZA",
                "reference": "123456789",
                "booking_date": "31.01.2025",
                "value_date": "01.02.2025",
                "amount": "-1.234,56",
                "currency": "EUR",
                "counterparty": "Alice Example",
                "counterparty_iban": VALID_IBAN,
                "counterparty_bic": VALID_BIC,
            }
            self.assertEqual(list(rows[0]), EXPECTED_OUTPUT_COLUMNS)
            for column, expected_value in expected.items():
                with self.subTest(column=column):
                    self.assertEqual(rows[0][column], expected_value)

    def test_parse_input_file_skips_blank_lines_and_reads_cp1252(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            input_path = Path(directory) / "input.csv"
            input_path.write_text(
                f"\n{transaction_line(description='Café')}\n\n",
                encoding="cp1252",
            )

            rows = list(enhancer.parse_input_file(input_path))

            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["description"], "Café")

    def test_parse_input_file_keeps_unavailable_counterparty_columns_empty(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            input_path = Path(directory) / "input.csv"
            self.write_input(
                input_path,
                [
                    transaction_line(
                        description="Service fee",
                        transaction_type="SG",
                        reference="987654321",
                        amount="+12,34",
                        currency="USD",
                    )
                ],
            )

            row = next(enhancer.parse_input_file(input_path))

            self.assertEqual(row["description"], "Service fee")
            self.assertEqual(row["amount"], "+12,34")
            self.assertEqual(row["currency"], "USD")
            self.assertEqual(row["counterparty"], "")
            self.assertEqual(row["counterparty_iban"], "")
            self.assertEqual(row["counterparty_bic"], "")

    def test_parse_input_file_rejects_malformed_line_with_file_and_line_number(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            input_path = Path(directory) / "input.csv"
            self.write_input(input_path, [transaction_line(), "malformed"])
            expected_error = re.escape(f"Line 2 in '{input_path}' does not match")

            with self.assertRaisesRegex(ValueError, expected_error):
                list(enhancer.parse_input_file(input_path))

    def test_parse_input_file_rejects_unsupported_layouts(self) -> None:
        cases = {
            "header": ";".join(enhancer.OUTPUT_COLUMNS),
            "whitespace": "   ",
            "account": transaction_line(account="DE123456789012345678"),
            "reference": transaction_line(reference="12345678"),
            "transaction_type": transaction_line(transaction_type="za"),
            "booking_date": transaction_line(booking_date="2025-01-01"),
            "value_date": transaction_line(value_date="2.1.2025"),
            "unsigned_amount": transaction_line(amount="1,00"),
            "decimal_separator": transaction_line(amount="+1.00"),
            "thousands_grouping": transaction_line(amount="+12.34,56"),
            "extra_column": transaction_line() + ";unexpected",
            "extra_column_before_giro_marker": transaction_line(description="Payment;Unexpected field"),
        }
        with tempfile.TemporaryDirectory() as directory:
            input_path = Path(directory) / "input.csv"
            for name, line in cases.items():
                with self.subTest(layout=name):
                    self.write_input(input_path, ["", line])
                    with self.assertRaisesRegex(ValueError, "Line 2 .*expected format"):
                        list(enhancer.parse_input_file(input_path))

    def test_write_output_file_creates_parent_header_and_rows(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "nested" / "output.csv"
            rows = [
                output_row(description="First", amount="+1,00"),
                output_row(description="Second", amount="-2,00"),
            ]

            row_count = enhancer.write_output_file(rows, output)

            self.assertEqual(row_count, 2)
            text = output.read_text(encoding="utf-8-sig")
            self.assertEqual(text.splitlines()[0], ";".join(EXPECTED_OUTPUT_COLUMNS))
            with output.open("r", encoding="utf-8-sig", newline="") as output_file:
                written_rows = list(csv.DictReader(output_file, delimiter=";"))
            self.assertEqual([row["description"] for row in written_rows], ["First", "Second"])
            self.assertEqual(list(output.parent.iterdir()), [output])

    def test_write_output_file_preserves_existing_output_when_rows_fail(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            output = root / "output.csv"
            output.write_bytes(b"existing output")

            def failing_rows():
                yield output_row(description="First")
                raise ValueError("row generation failed")

            with self.assertRaisesRegex(ValueError, "row generation failed"):
                enhancer.write_output_file(failing_rows(), output)

            self.assertEqual(output.read_bytes(), b"existing output")
            self.assertEqual(list(root.iterdir()), [output])

    def test_write_output_file_handles_failure_before_temporary_file_exists(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "output.csv"
            with patch(
                "enhancer.tempfile.NamedTemporaryFile",
                side_effect=OSError("temporary file failed"),
            ):
                with self.assertRaisesRegex(OSError, "temporary file failed"):
                    enhancer.write_output_file([], output)

            self.assertFalse(output.exists())

    def test_write_output_file_preserves_output_when_replace_fails(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            output = root / "output.csv"
            output.write_bytes(b"existing output")

            with patch.object(Path, "replace", side_effect=PermissionError("output locked")):
                with self.assertRaisesRegex(PermissionError, "output locked"):
                    enhancer.write_output_file([output_row(description="New")], output)

            self.assertEqual(output.read_bytes(), b"existing output")
            self.assertEqual(list(root.iterdir()), [output])

    def test_write_output_file_cleans_up_after_backup_failure(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            output = root / "output.csv"
            original = b"existing output"
            output.write_bytes(original)

            def fail_copy(source: BinaryIO, backup: BinaryIO) -> None:
                backup.write(source.read(1))
                raise OSError("backup failed")

            with patch("enhancer.copyfileobj", side_effect=fail_copy):
                with self.assertRaisesRegex(OSError, "backup failed"):
                    enhancer.write_output_file([], output)

            self.assertEqual(output.read_bytes(), original)
            self.assertEqual(list(root.iterdir()), [output])

    def test_write_output_file_cleans_up_after_keyboard_interrupt(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            output = root / "output.csv"

            def interrupted_rows():
                yield output_row(description="First")
                raise KeyboardInterrupt

            with self.assertRaises(KeyboardInterrupt):
                enhancer.write_output_file(interrupted_rows(), output)

            self.assertFalse(output.exists())
            self.assertEqual(list(root.glob(".output.csv.*.tmp")), [])

    def test_write_output_file_creates_timestamped_backup_and_replaces_output(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "output.csv"
            original = b"\xef\xbb\xbfexisting output\r\n"
            output.write_bytes(original)
            description = 'Invoice; "Example"\nSecond line'

            with patch("enhancer.datetime") as clock:
                clock.now.return_value = datetime(2026, 11, 25, 21, 30, 0)
                self.assertEqual(
                    enhancer.write_output_file([output_row(description=description)], output),
                    1,
                )

            backup = output.with_name("output_20261125-213000.csv")
            self.assertEqual(backup.read_bytes(), original)
            self.assertTrue(output.read_bytes().startswith(b"\xef\xbb\xbf"))
            with output.open("r", encoding="utf-8-sig", newline="") as output_file:
                reader = csv.DictReader(output_file, delimiter=";")
                self.assertEqual(reader.fieldnames, EXPECTED_OUTPUT_COLUMNS)
                self.assertEqual(list(reader), [output_row(description=description)])

    def test_write_output_file_does_not_overwrite_backup_in_same_second(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            output = root / "output.csv"
            output.write_bytes(b"first output")

            with patch("enhancer.datetime") as clock:
                clock.now.return_value = datetime(2026, 11, 25, 21, 30, 0)
                enhancer.write_output_file([output_row(description="Second")], output)
                second = output.read_bytes()
                enhancer.write_output_file([output_row(description="Third")], output)

            self.assertEqual((root / "output_20261125-213000.csv").read_bytes(), b"first output")
            self.assertEqual((root / "output_20261125-213000_2.csv").read_bytes(), second)
            self.assertNotEqual(output.read_bytes(), second)

    def test_parse_files_sorts_transactions_by_reference(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            first = root / "first.csv"
            second = root / "second.csv"
            output = root / "combined.csv"
            self.write_input(
                first,
                [transaction_line(description="First", reference="123456788")],
            )
            self.write_input(
                second,
                [
                    transaction_line(
                        description="Second",
                        reference="123456789",
                        amount="-2,50",
                    )
                ],
            )

            row_count = enhancer.parse_files([first, second], output)

            self.assertEqual(row_count, 2)
            with output.open("r", encoding="utf-8-sig", newline="") as output_file:
                rows = list(csv.DictReader(output_file, delimiter=";"))
            self.assertEqual([row["description"] for row in rows], ["Second", "First"])
            self.assertEqual(
                [row["reference"] for row in rows],
                ["123456789", "123456788"],
            )

    def test_expand_input_paths_expands_wildcards_in_sorted_order(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            first = root / "a.csv"
            second = root / "b.csv"
            (root / "ignored.csv").mkdir()
            self.write_input(first, [transaction_line(description="First")])
            self.write_input(second, [transaction_line(description="Second")])

            expanded_paths = enhancer.expand_input_paths([root / "*.csv"])

            self.assertEqual(expanded_paths, [first, second])

    def test_expand_input_paths_recurses_and_preserves_argument_order(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            nested = root / "nested"
            nested.mkdir()
            first = root / "a.csv"
            second = nested / "b.csv"
            explicit = root / "explicit.txt"
            for path in (first, second, explicit):
                self.write_input(path, [transaction_line()])

            paths = enhancer.expand_input_paths([explicit, root / "**" / "*.csv", first])

            self.assertEqual(paths, [explicit, first, second, first])

    def test_parse_files_removes_duplicate_transactions(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            first = root / "first.csv"
            second = root / "second.csv"
            output = root / "combined.csv"
            self.write_input(
                first,
                [
                    transaction_line(description="Original"),
                    transaction_line(description="Unique", reference="123456788"),
                ],
            )
            self.write_input(
                second,
                [
                    transaction_line(description="Changed duplicate", amount="-9,99"),
                    transaction_line(
                        description="Other account",
                        account="AT987654321098765432",
                    ),
                ],
            )

            row_count = enhancer.parse_files([first, second], output)

            self.assertEqual(row_count, 3)
            with output.open("r", encoding="utf-8-sig", newline="") as output_file:
                rows = list(csv.DictReader(output_file, delimiter=";"))
            self.assertEqual(
                [row["description"] for row in rows],
                ["Original", "Other account", "Unique"],
            )

    def test_parse_files_rejects_wildcard_without_matching_files(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            pattern = root / "missing-*.csv"
            output = root / "output.csv"

            with self.assertRaisesRegex(
                FileNotFoundError,
                "Input pattern matched no files",
            ):
                enhancer.parse_files([pattern], output)

            self.assertFalse(output.exists())

    def test_parse_files_rejects_empty_input_list(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "output.csv"
            with self.assertRaisesRegex(ValueError, "At least one input file"):
                enhancer.parse_files([], output)

    def test_parse_files_rejects_missing_input(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            missing = root / "missing.csv"
            output = root / "output.csv"

            with self.assertRaisesRegex(FileNotFoundError, re.escape(str(missing))):
                enhancer.parse_files([missing], output)

            self.assertFalse(output.exists())

    def test_parse_files_rejects_input_equal_to_output(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "transactions.csv"
            self.write_input(path, [transaction_line()])

            with self.assertRaisesRegex(ValueError, "must not be identical"):
                enhancer.parse_files([path], path)

    def test_parse_files_rejects_output_hard_link_to_input(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            input_path = root / "input.csv"
            output = root / "output.csv"
            self.write_input(input_path, [transaction_line()])
            try:
                output.hardlink_to(input_path)
            except OSError as error:
                self.skipTest(f"Hard links unavailable: {error}")
            original = input_path.read_bytes()

            with self.assertRaisesRegex(ValueError, "must not be identical"):
                enhancer.parse_files([input_path], output)

            self.assertTrue(output.samefile(input_path))
            self.assertEqual(output.read_bytes(), original)

    def test_malformed_later_input_preserves_output_without_temporary_files(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            valid = root / "valid.csv"
            malformed = root / "malformed.csv"
            output = root / "combined.csv"
            self.write_input(valid, [transaction_line(description="Valid")])
            self.write_input(malformed, ["not a BAWAG transaction"])
            output.write_bytes(b"existing output")

            expected_error = re.escape(f"Line 1 in '{malformed}' does not match")
            with self.assertRaisesRegex(ValueError, expected_error):
                enhancer.parse_files([valid, malformed], output)

            self.assertEqual(output.read_bytes(), b"existing output")
            self.assertEqual(list(root.glob(".combined.csv.*.tmp")), [])


class CliTests(unittest.TestCase):
    def test_main_accepts_matching_formats_and_mixed_auto(self) -> None:
        giro = transaction_line()
        card = f"{ACCOUNT};Example Shop|01234567890123456789012;01.01.2025;02.01.2025;-1,00;EUR"
        for mode, lines in (("giro", [giro]), ("credit-card", [card]), ("auto", [giro, card])):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                input_path = root / "input.csv"
                output = root / "output.csv"
                input_path.write_text("\n".join(lines) + "\n", encoding="cp1252")
                stdout = io.StringIO()
                stderr = io.StringIO()
                argv = ["enhancer.py", "--format", mode, str(input_path), str(output)]

                with patch.object(sys, "argv", argv), redirect_stdout(stdout), redirect_stderr(stderr):
                    exit_code = enhancer.main()

                self.assertEqual(exit_code, 0, stderr.getvalue())
                self.assertIn(f"Success: wrote {len(lines)} transactions", stdout.getvalue())
                self.assertTrue(output.is_file())

    def test_main_rejects_mismatched_format_in_later_input_and_preserves_output(self) -> None:
        lines = {
            "giro": transaction_line(),
            "credit-card": f"{ACCOUNT};EINZUGSBETRAG;01.01.2025;01.01.2025;+1,00;EUR",
        }
        for expected, actual in (("giro", "credit-card"), ("credit-card", "giro")):
            with self.subTest(expected=expected), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                first = root / "BAWAG_a.csv"
                second = root / "BAWAG_b.csv"
                output = root / "output.csv"
                first.write_text(lines[expected] + "\n", encoding="cp1252")
                second.write_text("\n" + lines[actual] + "\n", encoding="cp1252")
                output.write_bytes(b"existing output")
                stdout = io.StringIO()
                stderr = io.StringIO()
                argv = ["enhancer.py", "--format", expected, str(root / "BAWAG_*.csv"), str(output)]

                with patch.object(sys, "argv", argv), redirect_stdout(stdout), redirect_stderr(stderr):
                    exit_code = enhancer.main()

                self.assertEqual(exit_code, 1)
                self.assertEqual(stdout.getvalue(), "")
                self.assertEqual(
                    stderr.getvalue(),
                    f"Error: Line 2 in '{second}' uses the {actual} format, "
                    f"but --format {expected} was requested.\n",
                )
                self.assertEqual(output.read_bytes(), b"existing output")
                self.assertEqual(list(root.glob(".output.csv.*.tmp")), [])

    def test_main_reports_duplicate_counts_for_both_formats(self) -> None:
        for reference in ("123456789", "01234567890123456789012"):
            with self.subTest(reference=reference), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                first = root / "first.csv"
                second = root / "second.csv"
                output = root / "output.csv"
                if len(reference) == 9:
                    original = transaction_line(reference=reference)
                else:
                    original = f"{ACCOUNT};Example Shop|{reference};01.01.2025;02.01.2025;-1,00;EUR"
                settlement = f"{ACCOUNT};EINZUGSBETRAG;01.01.2025;01.01.2025;+1,00;EUR"
                other_account = original.replace(ACCOUNT, "AT987654321098765432", 1)
                first.write_text("\n".join([original, original, settlement]) + "\n", encoding="cp1252")
                second.write_text("\n".join([original, other_account, settlement]) + "\n", encoding="cp1252")
                stdout = io.StringIO()
                stderr = io.StringIO()

                with patch.object(
                    sys, "argv", ["enhancer.py", str(first), str(second), str(output)]
                ), redirect_stdout(stdout), redirect_stderr(stderr):
                    exit_code = enhancer.main()

                self.assertEqual(exit_code, 0)
                self.assertEqual(stderr.getvalue(), "Info: removed 3 duplicate transactions.\n")
                self.assertIn("Success: wrote 3 transactions", stdout.getvalue())
                with output.open("r", encoding="utf-8-sig", newline="") as output_file:
                    rows = list(csv.DictReader(output_file, delimiter=";"))
                self.assertEqual(len(rows), 3)
                self.assertEqual(sum(row["description"] == "EINZUGSBETRAG" for row in rows), 1)

    def test_main_does_not_report_removed_duplicates_when_output_fails(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            input_path = root / "input.csv"
            output = root / "output.csv"
            input_path.write_text((transaction_line() + "\n") * 2, encoding="cp1252")
            stdout = io.StringIO()
            stderr = io.StringIO()

            with patch.object(
                sys, "argv", ["enhancer.py", str(input_path), str(output)]
            ), patch("enhancer.write_output_file", side_effect=OSError("output locked")), redirect_stdout(stdout), redirect_stderr(stderr):
                exit_code = enhancer.main()

            self.assertEqual(exit_code, 1)
            self.assertEqual(stdout.getvalue(), "")
            self.assertEqual(stderr.getvalue(), "Error: output locked\n")

    def test_main_reports_malformed_input_and_preserves_existing_output(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            input_path = root / "input.csv"
            output = root / "output.csv"
            input_path.write_text(f"{ACCOUNT};Private transaction details\n", encoding="cp1252")
            output.write_bytes(b"existing output")
            stdout = io.StringIO()
            stderr = io.StringIO()

            with patch.object(
                sys, "argv", ["enhancer.py", str(input_path), str(output)]
            ), redirect_stdout(stdout), redirect_stderr(stderr):
                exit_code = enhancer.main()

            self.assertEqual(exit_code, 1)
            self.assertEqual(
                stderr.getvalue(),
                f"Error: Line 1 in '{input_path}' does not match the expected format.\n",
            )
            self.assertEqual(stdout.getvalue(), "")
            self.assertEqual(output.read_bytes(), b"existing output")

    def test_main_combines_multiple_inputs_and_reports_success(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            first = root / "first.csv"
            second = root / "second.csv"
            output = root / "output.csv"
            first.write_text(transaction_line(description="First") + "\n", encoding="cp1252")
            second.write_text(
                transaction_line(description="Second", reference="123456788") + "\n",
                encoding="cp1252",
            )
            stdout = io.StringIO()
            stderr = io.StringIO()

            with patch.object(
                sys,
                "argv",
                ["enhancer.py", str(first), str(second), str(output)],
            ), redirect_stdout(stdout), redirect_stderr(stderr):
                exit_code = enhancer.main()

            self.assertEqual(exit_code, 0)
            self.assertIn("Success: wrote 2 transactions", stdout.getvalue())
            self.assertEqual(stderr.getvalue(), "Info: removed 0 duplicate transactions.\n")
            self.assertTrue(output.is_file())

    def test_main_accepts_quoted_wildcard_input(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "a.csv").write_text(
                transaction_line(description="First") + "\n",
                encoding="cp1252",
            )
            (root / "b.csv").write_text(
                transaction_line(description="Second", reference="123456788") + "\n",
                encoding="cp1252",
            )
            output = root / "output.out"
            stdout = io.StringIO()

            with patch.object(
                sys,
                "argv",
                ["enhancer.py", str(root / "*.csv"), str(output)],
            ), redirect_stdout(stdout):
                exit_code = enhancer.main()

            self.assertEqual(exit_code, 0)
            self.assertIn("Success: wrote 2 transactions", stdout.getvalue())

    def test_main_reports_error_for_missing_input(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            missing = root / "missing.csv"
            output = root / "output.csv"
            stderr = io.StringIO()

            with patch.object(
                sys,
                "argv",
                ["enhancer.py", str(missing), str(output)],
            ), redirect_stderr(stderr):
                exit_code = enhancer.main()

            self.assertEqual(exit_code, 1)
            self.assertIn("Error: Input file not found", stderr.getvalue())
            self.assertFalse(output.exists())

    def test_script_entry_point_exits_with_main_result(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            input_path = root / "input.csv"
            output = root / "output.csv"
            input_path.write_text(transaction_line() + "\n", encoding="cp1252")

            with patch.object(
                sys,
                "argv",
                ["enhancer.py", str(input_path), str(output)],
            ), redirect_stdout(io.StringIO()):
                with self.assertRaises(SystemExit) as raised:
                    runpy.run_path(enhancer.__file__, run_name="__main__")

            self.assertEqual(raised.exception.code, 0)
            self.assertTrue(output.exists())


if __name__ == "__main__":
    unittest.main()
