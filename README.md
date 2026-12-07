# BAWAG CSV Enhancer

A dependency-free Python CLI that cleans BAWAG/PSK giro and credit card exports and adds counterparty information.

## Requirements and usage

Requires Python 3.10 or newer. On Windows, use `py` instead of `python` in the examples below.

```bash
python enhancer.py [--format {auto,giro,credit-card}] <input.csv> [<input.csv> ...] <output.csv>
```

Multiple files and quoted wildcard patterns are supported, for example:

```bash
python enhancer.py "exports/*.csv" cleaned-transactions.csv
```

Patterns support `*`, `?`, bracket expressions such as `[0-9]`, and recursive `**`. Arguments retain their order; wildcard matches are sorted by path. A pattern that matches no files causes an error.

By default (`--format auto`), the layout is detected for each row, so mixed exports are accepted. Use `--format giro` or `--format credit-card` to require that layout for every transaction in all input files. A mismatch reports the file and line number and leaves any existing output untouched.

```bash
python enhancer.py --format giro "giro-exports/BAWAG_*.csv" cleaned-giro.csv
python enhancer.py --format credit-card "card-exports/BAWAG_*.csv" cleaned-card.csv
```

## Input format

Input is read as `cp1252`, without a header. Each transaction must contain exactly six semicolon-separated fields.

**Giro account:**

```text
AT##################;Description TT/123456789|Extra data;DD.MM.YYYY;DD.MM.YYYY;+1.234,56;EUR
```

**Credit card:**

```text
AT##################;Example Shop|01234567890123456789012;DD.MM.YYYY;DD.MM.YYYY;-12,34;EUR
AT##################;Example Shop|USD 15,00|09876543210987654321098;DD.MM.YYYY;DD.MM.YYYY;-12,34;EUR
AT##################;Manipulationsentgelt|USD 15,00|09876543210987654321098;DD.MM.YYYY;DD.MM.YYYY;-0,20;EUR
AT##################;EINZUGSBETRAG;DD.MM.YYYY;DD.MM.YYYY;+12,34;EUR
AT##################;Cash withdrawal fee|BARAUSZAHLUNGSGEBUEHR;DD.MM.YYYY;DD.MM.YYYY;-3,00;EUR
```

Both layouts require `AT` followed by 18 digits in the account field, `DD.MM.YYYY` dates, a signed European-format amount, and a three-letter uppercase currency code. Giro rows also require a two-letter transaction type and nine-digit reference; their supplementary data is optional. Credit card booking dates are checked for calendar validity, even in duplicate rows. Other date fields are checked for format only.

For credit card rows with a numeric identifier after `|`, the text before the first `|` becomes both `description` and `counterparty`. If there is an extra text segment between that text and the identifier, it is appended to `description` with a space. The middle segment must not be empty, all digits, or the cash withdrawal fee marker. The identifier becomes `counterparty_iban`; it is **not an IBAN** and retains its full length and leading zeros.

For cash withdrawal fees, `|BARAUSZAHLUNGSGEBUEHR` becomes ` BARAUSZAHLUNGSGEBUEHR` in `description`, leaving `counterparty` and `counterparty_iban` empty, just like rows without a suffix. No other non-numeric suffix is accepted without a final identifier. `transaction_type`, `reference`, and `counterparty_bic` stay empty for all credit card rows.

Empty lines are skipped. Headers, malformed non-empty lines, and unsupported layouts fail with the file and line number, without printing the transaction contents. A malformed giro marker such as `ZA/12345` directly before `|` or `;` is not treated as a credit card description.

## Output

```text
account;description;transaction_type;reference;booking_date;value_date;amount;currency;counterparty;counterparty_iban;counterparty_bic
```

Output uses semicolons, one header, and UTF-8 with BOM (`utf-8-sig`). Dates and amounts remain strings. Missing fields are empty.

- **Cleaning:** normalize whitespace and backslashes, merge supplementary text into descriptions, and collapse consecutive periods only in `description`.
- **Counterparties:** giro rules recognize IBAN/BIC, card, POS, and legacy formats; the first successful rule wins. Detected IBANs require a valid modulo-97 checksum; numeric credit card identifiers are exempt.
- **Duplicates:** match by account plus giro reference or credit card identifier, keeping the first occurrence. The two identifier types are separate. Credit card rows labeled `Manipulationsentgelt` are matched separately from other card rows, so a purchase and its fee can share an identifier without either being discarded. Credit card settlement rows labeled `EINZUGSBETRAG` without an identifier are deduplicated only when the account, booking date, value date, amount, and currency all match. Other rows without identifiers are all retained.
- **Sorting:** giro rows first, by reference descending; credit card rows next, by booking date newest first, including rows without identifiers. Equal sort keys retain input order.
- **Logging:** only after a successful export, stderr reports the total removed, including zero: `Info: removed 0 duplicate transactions.`

## Safety and privacy

Input and output must be different files; a hard link or symbolic link to an input is not a valid output. Output is written to a temporary file and replaces the target only on success; failures preserve existing output and remove temporary files.

Before replacing an existing output, the program saves the old contents in the same directory as `<name>_YYYYMMDD-HHMMSS<extension>` using local time, for example `Total_20261125-213000.csv`. If the name is already taken, it adds `_2`, `_3`, and so on before the extension. Use input patterns that match only original exports, not generated backups.

Bank exports and their backups contain sensitive data. Use synthetic test fixtures and never commit real CSV files; `.gitignore` does not globally exclude them.

## License

[MIT](LICENSE)
