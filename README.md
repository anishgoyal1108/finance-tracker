# finance-tracker

A read-only personal finance tracker that keeps its output in an Obsidian vault. Statement and
brokerage exports (and, if you want, the SimpleFIN read API) go into a local SQLite ledger, a rules
file categorises the rows, and the tool writes plain Markdown notes: a money block for each day, a
review for each month, and a dashboard.

I'm a grad student and I wanted my bank and brokerage numbers next to everything else I keep in
Obsidian. The apps that do this want my bank logins and then keep my transactions on their
servers; the alternative was a spreadsheet I would have to feed by hand. This replaced both. I
download the exports my bank already offers, drop them in `~/Downloads`, and the notes update.
Nothing in it can move money: it has no bank login, places no trades and pays nothing. It reads
and reports.

<!-- screenshot: the dashboard note (Finance/💰 Finance.md) in Obsidian reading view with Dataview on: the KPI tiles, net-worth sparkline and month meters. Capture it from the example vault under "Try it", not from real accounts. -->

## What it does

- Parses Bank of America checking/savings CSV exports, credit-card statement PDFs and the card
  year-end summary, and Fidelity positions and history CSVs. Each file is validated as a whole
  (balance chain, section totals) and rejected as a whole if it doesn't add up.
- Optionally pulls balances, transactions and holdings twice a day through
  [SimpleFIN Bridge](https://www.simplefin.org/), a paid read-only feed, so the notes stay
  current between statements. Statements outrank the feed where they overlap.
- Categorises with `rules.toml` (regex rules, one-off overrides, splits, recurring-charge
  detection) and measures the result against `budget.toml`: monthly budgets, a checking floor, an
  emergency fund, contribution targets, a "next dollar" list, invoices for contract work, and an
  estimated-tax calculation for a sole proprietor.
- Writes `Finance/_Daily/<date>.md` (embed it in your daily note), `Finance/Monthly/<YYYY-MM>.md`,
  the `Finance/💰 Finance.md` dashboard and the JSON behind it. Alerts show up in the daily block
  and as desktop notifications (title only, no amounts).

<!-- screenshot: a daily note in reading view showing its "## 💰 Money" section, i.e. the embedded Finance/_Daily/<date>.md: the net-worth line, the month-to-date table and the next-dollar list. Example vault, not real accounts. -->

The policy side is mine and it is American: the next-dollar order is the r/personalfinance
flowchart (checking floor, card in full, tax reserve, emergency fund, debt, Roth IRA, Solo 401(k),
taxable), and the tax estimate assumes a single filer with a Schedule C business. Steps you don't
configure show as n/a. It is tracking and planning arithmetic, not advice.

## What you need

- Linux and Python 3.11 or newer. No Python packages: it is standard library only. It uses
  `fcntl` and `pwd`, so it will not run on Windows, and I have not tried macOS.
- `pdftotext` from poppler, for the card statement PDFs.
- Optional: a SimpleFIN Bridge subscription for the daily pull.
- Optional: Obsidian with the Dataview plugin (JavaScript queries enabled) for the dashboard. The
  daily and monthly notes are plain Markdown and need no plugin.
- Optional: `notify-send` for alerts, and systemd user units to run it on a schedule.

The statement parsers cover Bank of America and Fidelity, because those are the accounts I have.
The Fidelity parsers follow the documented export layouts and refuse a header they don't
recognise. Any other institution needs a parser: `bofa.py` and `fidelity.py` are the examples to
copy, and `docs/reference.md` lists what a parser returns. An account at another bank can still
come in through SimpleFIN without one.

## Install

```sh
git clone https://github.com/anishgoyal1108/finance-tracker
cd finance-tracker
ln -s "$PWD/finance.py" ~/.local/bin/finance

mkdir -p ~/.config/finance
cp examples/env.example ~/.config/finance/env
chmod 600 ~/.config/finance/env        # then set VAULT= in it

VAULT=/path/to/your/vault
mkdir -p "$VAULT/Finance/_store" "$VAULT/Finance/_view"
cp examples/rules.toml examples/budget.toml "$VAULT/Finance/_store/"
cp dv/finance.js "$VAULT/Finance/_view/"
```

Everything personal lives in two files in `Finance/_store/`: `rules.toml` (your accounts by
last four digits, and how rows are categorised) and `budget.toml` (your budgets and targets). The
examples are invented and match the synthetic files in `tests/fixtures/`. The folder name
`Finance` is the default; `FINANCE_OUTPUT` changes it and the notes' links follow.

To have it run by itself, copy `systemd/*` to `~/.config/systemd/user/` and enable
`finance-ingest.path` (imports when something lands in `~/Downloads`) and `finance-daily.timer`
(06:00 and 18:00).

### Try it

This runs the example configuration on the synthetic fixtures in a throwaway vault. The bank
fixture is dated March 2031, hence `FINANCE_TODAY`; the brokerage fixtures are from 2026, so the
notes will call those two accounts stale. `FINANCE_CONF` keeps it away from a real
`~/.config/finance/env`. `finance ingest FILE` moves the file into the store's archive, so the
fixtures are copied first.

```sh
export VAULT=$(mktemp -d) FINANCE_DATA=$(mktemp -d) FINANCE_CONF=$(mktemp -d)
export FINANCE_TODAY=2031-04-02 FINANCE_NO_NOTIFY=1
mkdir -p "$VAULT/Finance/_store" "$VAULT/Finance/_view"
cp examples/rules.toml examples/budget.toml "$VAULT/Finance/_store/"
cp dv/finance.js "$VAULT/Finance/_view/"
cp tests/fixtures/bofa_checking.csv "$VAULT/Checking account.csv"
cp tests/fixtures/fidelity_*.csv "$VAULT/"
./finance.py ingest "$VAULT/Checking account.csv" "$VAULT"/fidelity_*.csv
./finance.py status
./finance.py next
```

Open `$VAULT` in Obsidian to see the notes.

## First run with your own accounts

1. Edit `rules.toml`: one `[accounts.<key>]` per account with its last four digits, then rules for
   the descriptions you see. Edit `budget.toml` to taste; most of it is optional.
2. Download exports from the bank and the brokerage into `~/Downloads`. The file names the sweep
   looks for are `eStmt_*.pdf`, `YearEndSummary_*.pdf`, `*account*.csv`,
   `Portfolio_Positions_*.csv`, `History_for_Account_*.csv` and `Accounts_History*.csv`. A Bank of
   America CSV carries no account number, so `csv_name` in `rules.toml` says which file name
   belongs to which account.
3. `finance ingest --dry-run` shows what would be imported; `finance ingest` does it. Imported
   files move from `~/Downloads` into `Finance/_store/raw/`; importing the same file twice is a
   no-op.
4. `finance status` shows how far each account's data goes and how many rows are still
   uncategorised. Add rules, run `finance categorize`, repeat.
5. Put `![[Finance/_Daily/<date>]]` under a heading in your daily-note template (with Templater
   and notes named `YYYY-MM-DD`, `![[Finance/_Daily/<% tp.file.title %>]]`), and open
   `Finance/💰 Finance.md`.

For SimpleFIN: create a setup token at the bridge, run `finance simplefin claim` and paste it at
the prompt, run `finance simplefin accounts`, and put each account's id in `rules.toml` as
`simplefin = ["ACT-..."]`. `finance daily` pulls from then on. Set `FINANCE_TIMEZONE` so
timestamps land on the right day.

## Everyday commands

```
finance status                  what is loaded, how fresh, anything failed
finance ingest [FILES...]       import exports (default: sweep ~/Downloads)
finance daily                   SimpleFIN pull, sweep, categorise, render, alerts (the timer runs this)
finance categorize              re-apply rules.toml after editing it
finance render                  rewrite the notes
finance report --month          this month by category; --ytd, --json
finance next | networth | contrib | tax | alerts
finance check                   balances reconcile, transfers pair up, categories match budget.toml
                                [verify]; --privacy scans the code for your account numbers
finance invoice list|add|sent|paid|void
```

`--dry-run` on any command writes nothing. The full list, every `rules.toml` and `budget.toml`
key, the alerts and the module layout are in [docs/reference.md](docs/reference.md).

Daily notes can also carry the numbers as frontmatter (`money_net_worth`, `money_spent`, ...) for
Dataview charts. That is off until `FINANCE_DAILY_PATTERN` says where your daily notes are. It
only edits those keys in notes that already exist.

## Privacy

- There is one credential, the SimpleFIN access URL, and it is optional. It stays in
  `~/.config/finance/env` (mode 600) on each machine. It is never printed, logged, exported to
  the environment, or written into the vault; archived pulls are scrubbed of it.
- Account numbers never reach the ledger. Descriptions are masked on the way in: any run of seven
  or more digits and any spaced card number becomes `…` plus the last four. Last-fours are the
  only account identifiers kept.
- Logs and the journal get counts and statuses, not rows. Notification text is the alert title
  with amounts stripped.
- Bank text is treated as untrusted. Everything rendered into a note is escaped, so a payee or
  memo cannot smuggle in a Templater command, a Dataview query or a link.
- The code holds nothing personal: your accounts, names and amounts belong in the store.
  `finance check --privacy` scans the checkout for every last-four and alias in your `rules.toml`
  and for the names in its `[privacy] denylist`, and reports file and line. Run it before you
  push a fork. With the example rules it reports the synthetic numbers in `tests/`,
  `examples/` and `docs/`, which is the check working.

What does leave the machine depends on your vault. The store sits inside the vault by default,
and it holds your rules, your archived statements and a text dump of the ledger. If your vault
syncs, those sync with it. That is what I want, because it is how my second machine gets the
ledger. If you don't, point `FINANCE_STORE` somewhere else.

## Several machines

On one machine there is nothing to set up. If the vault syncs between machines, install the tool
on each and set `FINANCE_HOST_GATE` to a command that exits 0 for `is-active` on exactly one of
them. That machine imports, pulls and renders. The others only move recognised downloads into
`Finance/_store/inbox/` for it, and every machine reads the same ledger: each write ends by
publishing a deterministic dump (`ledger.sql` plus a checksum sidecar) to the store, and each run
starts by adopting a newer one. A machine never writes on top of a ledger it hasn't caught up
with, and a gate that is missing or broken counts as "not active". `finance status` says which
role a machine has. The SimpleFIN credential does not sync; copy `~/.config/finance/env` to the
second machine by hand.

## Tests

```sh
python3 -B -m unittest discover -s tests
```

Run them as a normal user; the tool refuses to run as root. All test data is synthetic.

## License

MIT. See [LICENSE](LICENSE).
