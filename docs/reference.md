# Reference

This is the developer reference: the configuration, the commands, how several machines share one
ledger, the module contract, the report model, every `rules.toml` and `budget.toml` key the code
reads, and the alerts. The [README](../README.md) is the place to start.

Everything here is read-only toward money: nothing moves money, trades, pays bills or logs into a
bank. Policy in the notes is the order chosen in `budget.toml`; it is tracking, not advice.

## Configuration

`finance` reads `~/.config/finance/env` (`KEY=VALUE` lines) on every run. Keys that do not start
with `SIMPLEFIN_` go into the environment unless it already sets them; the `SIMPLEFIN_*` values
are secrets and stay out of it. See `examples/env.example`.

| Variable | Default | What |
|---|---|---|
| `VAULT` | the current directory | the Obsidian vault |
| `FINANCE_OUTPUT` | `<vault>/Finance` | where the notes go; links in the notes follow it |
| `FINANCE_STORE` | `<output>/_store` | the shared store (rules, budget, archived exports, ledger dump) |
| `FINANCE_DATA` | `~/.local/share/finance` | this machine's working ledger, lock, logs, backups |
| `FINANCE_CONF` | `~/.config/finance` | holds `env`, the per-machine credential file |
| `FINANCE_DOWNLOADS` | `~/Downloads` | where exports are picked up |
| `FINANCE_HOST_GATE` | unset: single-machine mode | election command for several machines (below) |
| `FINANCE_VIEW` | `<output>/_view/finance` | vault-relative path of `dv/finance.js` for the dashboard (`.js` optional) |
| `FINANCE_DAILY_PATTERN` | unset: off | strftime pattern of the daily notes, relative to the vault (`Daily/%Y-%m-%d.md`) |
| `FINANCE_DAILY_LOCK` | unset | pid file of another program that rewrites the same daily notes |
| `FINANCE_TIMEZONE` | `UTC` | turns SimpleFIN timestamps into dates |
| `FINANCE_NO_NOTIFY` | unset | any value: no desktop notifications |
| `FINANCE_TODAY` | today | `YYYY-MM-DD`: pins the date (tests, re-rendering a past day) |
| `FINANCE_SETTLE_MAX` | `30` | seconds to wait for downloads to settle |
| `FINANCE_SYNC_WAIT` | `60` | seconds a write run waits for a ledger dump that is still syncing |
| `FINANCE_SOURCE` | this checkout | what `finance check --privacy` scans |
| `FINANCE_MACHINE_ID` | `/etc/machine-id` | this machine's id in the ledger sidecar |
| `FINANCE_HOST_LABEL` | Tailscale DNS name, else hostname | readable machine name in the sidecar and `finance status` |
| `SIMPLEFIN_ACCESS_URL` | none | the credential; written by `finance simplefin claim`, read only from the env file |

`HOME` is taken from the passwd entry, not `$HOME`. The tool refuses to run as root and sets
umask 077.

## Commands

```
finance ingest [FILES...] [--watch] [--no-alerts] [--no-render | --render]
finance daily [--no-alerts]
finance categorize
finance render [--date YYYY-MM-DD] [--all-months]
finance report [--month [YYYY-MM] | --ytd] [--section S] [--json]
finance contrib | fun | 529 | networth | next | investments | alerts
finance tax [--year Y]
finance status
finance invoice list | add --client C --start D --end D --amount X [--on D] [--sent D] [--status S] [--note T]
                | sent ID [--on D] | paid ID [--on D] [--fp FP] | void ID [--note T]
finance simplefin accounts | pull | claim
finance check [--categories] [--transfers] [--balances] [--privacy] [--all]
finance backup | rebuild | migrate-store
```

Every command takes `--dry-run` (no writes, no lock) and `--force` (run a gated command although
this machine is not the elected one). `report --section` takes `summary`, `ytd`, `month`,
`contrib`, `fun`, `529`, `tax`, `networth`, `next`, `investments` or `alerts`. `check` with no flag
runs all four checks and exits 1 when any fails. `ingest FILE` moves the file into the store's
`raw/` once it is imported. `rebuild` re-imports everything in `raw/` into a fresh ledger.
`migrate-store` is a one-time move from an older layout that kept `rules.toml`, `budget.toml` and
`raw/` in `~/.local/share/finance`; a new install does not need it.

## Privacy

- **The data goes wherever the vault goes.** The notes and the store live in the vault by
  default, so whatever syncs the vault carries them to the owner's other machines. Store
  directories are 755 and files 644. `FINANCE_STORE` can put the store anywhere else.
- **The SimpleFIN credential stays per machine.** `~/.config/finance/env` (600) holds the access
  URL. It is never printed, logged, put in `os.environ`, archived or included in an exception;
  only `simplefin.py` reads it (through `model.load_env()`), and archived pulls are scrubbed of it.
  Copy the file to a second machine by hand.
- **Masking to last-4.** Descriptions are masked on the way in (`model.mask_digits`: runs of seven
  or more digits and spaced card numbers become `…` plus the last four). Last-4s are the only
  account identifiers kept anywhere. Logs and the journal carry counts and statuses only;
  tracebacks go to `<data>/logs/`.
- **The code stays generic.** No account numbers or last-4s, no names of people or companies, no
  amounts, no merchant patterns: those belong in `rules.toml` and `budget.toml`.
  `finance check --privacy` scans the code (this checkout, or `FINANCE_SOURCE`; `.git`,
  `__pycache__`, `.venv` and `.pytest_cache` are skipped) for every `last4` and `aliases` entry in
  `rules.toml` and the `[privacy] denylist`, and reports file, line and the token's index, never the
  token. Tokens shorter than four characters are ignored.
- **Tests use synthetic data only** (fake last-4s `1111`–`6666`).
- **Bank text is untrusted.** Everything rendered into a note goes through `render.md_safe()`,
  which neutralises Templater `<% %>`, inline Dataview, wikilinks and embeds, HTML, math, comments
  and table-breaking pipes. The dashboard JSON carries aggregates only. A synced dump is executed
  into a fresh database with ATTACH disabled, so it cannot reach any other file.

## Several machines

- **Election.** Without `FINANCE_HOST_GATE` there is one machine and it always writes. With it,
  `<gate> is-active` decides: exit 0 means this machine imports, pulls SimpleFIN, renders and
  notifies. The gate fails closed: a missing or non-executable gate, a timeout (30 s) or any
  other exit status means standby. Any executable works (a script that compares the hostname, a
  lock on a shared drive, an election service). `finance status` prints which role this machine
  has.
- **The store**, `<output>/_store/`: `rules.toml`, `budget.toml`, `raw/<source>/`,
  `raw/simplefin/`, `raw/_failed/`, `inbox/`, `ledger.sql`, `ledger.json`. Until it exists on a
  machine, the write commands there (and so both systemd units) exit 0 with one log line.
- **The handoff.** Each machine works on `<data>/ledger.sqlite` (600).
  - Every write run (`ingest`, `daily`, `categorize`, `invoice add|sent|paid|void`,
    `simplefin pull`, `rebuild`, `render`, `migrate-store`) ends, still inside the lock, with
    `ledger.publish`: the deterministic dump (`ledger.dump_text`: user_version, tables by name with
    rows by rowid, then indexes and views; the local meta `generation` left out) goes to
    `ledger.sql`, then the one-line sidecar `ledger.json` = `{generation, sha256, bytes,
    machine_id, label, published_at, schema}`, each through a temp file, fsync and `os.replace`
    (644). generation = max(local, sidecar) + 1. An unchanged dump (same sha256) writes nothing,
    and an empty ledger (no imports, no invoices) is never published.
  - Every run starts with `ledger.sync_in`: when the sidecar's generation is greater than the
    local one (0 without a local copy) and `sha256(ledger.sql)` matches it, the dump is loaded into
    a temp database in `<data>/` (user_version and generation set, `integrity_check` ok), the old
    copy is backed up (`backups/ledger-YYYYMMDD-before-g<N>.sqlite`) and replaced. A mismatch
    means the dump is still syncing.
  - A write run never starts on a copy older than the store: when the newer generation cannot be
    restored yet (its dump still mismatched after `FINANCE_SYNC_WAIT` seconds, or it needs newer
    code, or it failed to load), the run logs one line (`ledger dump from <label> g<N> still
    syncing; skipped`) and exits 0 before doing anything. The next run tries again. As a
    backstop `publish` refuses (reason `behind`) whenever the sidecar's generation is above the
    local one. Read-only commands and dry runs load a newer dump into memory, or use the local copy
    meanwhile (a note on stderr).
  - Alert-log writes made after the lock is released (notifications) go out with the next
    publish; after a failed publish the next write run publishes.
  - If another machine publishes while a run is going, that run's publish is refused and its
    changes stay local until the next restore replaces them (the old copy is kept in `backups/`).
    Manual writes belong on the elected machine.
- **The inbox.** On a standby machine `ingest --watch` (and `daily`, as the catch-up sweep)
  settles and sniffs `~/Downloads`, moves recognised exports to `_store/inbox/` as
  `<YYYYMMDD>_<sha8>_<name>` (644), leaves everything else alone and never touches the ledger. The
  elected machine's `ingest` and `daily` import the inbox with Downloads (archive to `raw/`, then
  remove it); a forwarded file whose bytes do not match its sha8 yet is left for the next run.

## Layout

| Where | What |
|---|---|
| `finance.py` | CLI (symlink it as `~/.local/bin/finance`). Refuses root, umask 077, host gate, flock, sync in before and publish after |
| `model.py` | shared types and helpers (the contract between modules), paths, machine id and label |
| `ledger.py` | SQLite schema and queries; edge shadowing, transfer pairing, continuity, rebuild, backup; dump, publish, sync_in |
| `ingest.py` | Downloads and inbox sweeper: sniff, settle, parse, archive to the store's `raw/`, import; standby forwarding |
| `bofa.py` | Bank of America: checking/savings CSV, card eStmt PDF (`pdftotext -layout`), year-end summary PDF |
| `fidelity.py` | Fidelity: `Portfolio_Positions_*.csv`, `History_for_Account_*.csv` / `Accounts_History*.csv` |
| `simplefin.py` | SimpleFIN Bridge: claim (stdin), pull, account listing |
| `classify.py` | rules engine, overrides, splits, recurring detection, 529 tagging |
| `policy.py` | budgets, fun fund, reserves, next-dollar list, capacity, contributions, 529, invoices, alerts, reports |
| `taxes.py` | estimated-tax arithmetic (pure functions) |
| `render.py` | notes, dashboard JSON, notify-send, the optional daily-note keys |
| `frontmatter.py` | line-based front matter upsert for existing notes (used by the daily-note keys) |
| `dv/finance.js` | the Dataview view the dashboard note calls |
| `systemd/` | `finance-ingest.{path,service}`, `finance-daily.{service,timer}` (user units) |
| `examples/` | invented `rules.toml`, `budget.toml` and `env` |
| `tests/` | `python3 -B -m unittest discover -s tests`, as a normal user |
| `<output>/_store/` | shared: `rules.toml`, `budget.toml`, `raw/<source>/`, `raw/_failed/`, `raw/simplefin/`, `inbox/`, `ledger.sql`, `ledger.json` (755/644) |
| `<output>/` | `💰 Finance.md`, `_Daily/<date>.md`, `Monthly/<YYYY-MM>.md`, `_data/finance.json` (755/644) |
| `~/.local/share/finance/` | this machine: `ledger.sqlite` (the working copy), `finance.lock`, `logs/`, `backups/` (700/600) |
| `~/.config/finance/env` | this machine: settings and the SimpleFIN credential (600) |

Generated notes carry `generator: finance` in their front matter; `render` only replaces files
that have it (or are empty) and never rewrites a file whose bytes would not change. The notes set
`cssclasses` (`finance`, `wide-page`, and `home` on the dashboard) as hooks for CSS snippets;
nothing depends on them. The view brings its own fallback styles.

### Daily-note money keys

Off unless `FINANCE_DAILY_PATTERN` is set. Then `render` (and `daily`) also writes the last 7
days' `policy.day_metrics` into the front matter of the daily notes that already exist at that
pattern, through `frontmatter.py`: it never creates a note, changes only these keys, leaves every
other line and the body byte for byte, and skips a note that is still empty or raw Templater, or
whose front matter it cannot edit safely. With `FINANCE_DAILY_LOCK` it waits up to 60 s while
another process holds that pid file (a file older than 30 minutes is ignored), then skips the run.

Dollars as of the end of the day, your own accounts only (`owner = "self"`): `money_net_worth`,
`money_cash` (checking + savings), `money_card` (owed), `money_invested`, `money_spent` (that day),
`money_spent_mtd` (the month-to-date total in the daily embed). Unknown figures are left out.

```dataview
TABLE money_net_worth AS "Net worth", money_spent AS "Spent", money_spent_mtd AS "MTD"
FROM "Daily" WHERE money_net_worth != null SORT file.name DESC LIMIT 30
```

## Ledger conventions

- `cents` is the effect on the owner's cash in that account: money out < 0. Card charges < 0, card
  payments > 0 (statements print the opposite; the Bank of America parsers flip it). Card balances
  owed are < 0 in `balance`; `statement` keeps the printed (card-perspective) numbers.
- Row identity `fp` (`model.txn_fp`): `sha1(account|posted|cents|desc_key|dup_seq)`, or
  `sha1(ext|source|account|ext_id)` for SimpleFIN. `desc_key_v1` is frozen.
- Precedence: `model.RANK` (statement, CSV and brokerage export 3 > SimpleFIN 2 > year-end
  summary 1). A row is hidden by the `v_txn` view when a higher-ranked import window of the same
  account covers its posted date; `apply_edge_shadowing` hides near-edge duplicates. Nothing is
  deleted.
- `windows` = the posting-date range each import fully covers, per account.
- `balance.kind`: `csv_begin`, `csv_end`, `stmt_prev`, `stmt_new`, `simplefin`,
  `simplefin_available`, `holdings_total`, `manual`.
- Derived columns (`kind`, `category`, `merchant`, `biz`, `tags` comma-joined, `recurring_id`,
  `tax_class`, `rule_id`) are rewritten by `classify.categorize` for **all** rows (shadowed ones
  too).

## Adding a parser

A parser takes `(path, rules)` and returns a `model.ParsedFile`, or raises `model.NotMine` (not its
file: left where it is) or `model.ParseError` (its file, but it does not add up: moved to
`raw/_failed/`). Validate the whole file and reject it whole; error messages must not contain row
text, amounts or account numbers.

```text
ParsedFile   source (a key of model.RANK), rank, accounts [key], windows {account: (start, end)},
             txns [RawTxn], balances [Balance], statement Statement|None, holdings [Holding],
             contributions [Contribution], warnings [str] (data-free), file_name, sha256
RawTxn       account, posted, date, cents, desc_raw (already through mask_digits), source,
             ext_id, payee, pending, extra {}
Balance      account, date, cents, kind, source
Statement    account, last4, period_start, period_end, closing_date, due_date, prev_cents,
             new_cents, payments_cents, purchases_cents, fees_cents, interest_cents, min_due_cents,
             credit_line_cents, promo_end, mail_city
Holding      account, as_of, symbol, description, value_cents, quantity, price_cents,
             cost_basis_cents, kind (stock|etf|fund|cash|bond|other), source
Contribution account, date, cents, tax_year, kind (model.CONTRIB_KINDS), source, desc
```

Accounts are found by last-4 (`model.account_for_last4`) or, for exports without a number, by a
`rules.toml` key such as `csv_name`. To wire a new source in: add its rank to `model.RANK`, its
parse function to `ingest.PARSERS`, a branch in `ingest.sniff` that recognises its files, and its
file-name pattern to `ingest.GLOBS`. `bofa.py` and `fidelity.py` are the examples, and
`tests/test_bofa.py` and `tests/test_fidelity.py` show how to test one on synthetic fixtures.

## Module contract

```python
# bofa.py (pdftotext via subprocess: ["pdftotext", "-layout", str(path), "-"], timeout 60)
sniff_csv(path) -> bool                      # first line is "Description,,Summary Amt."
sniff_pdf(path) -> str | None                # 'bofa-estmt' (card) | 'bofa-estmt-deposit' | 'bofa-yes' | None
parse_csv(path, rules) -> ParsedFile         # account from rules [accounts.*].csv_name (file-name regex); rank 3
parse_estmt(path, rules) -> ParsedFile       # card statement; raises NotMine for deposit statements
parse_yes(path, rules) -> ParsedFile         # year-end summary, rank 1, window = that calendar year
# fidelity.py
sniff(path) -> str | None                    # 'fidelity-positions' | 'fidelity-history' | None
parse_positions(path, rules) -> ParsedFile   # holdings + Balance(kind='holdings_total') per account
parse_history(path, rules) -> ParsedFile     # RawTxn per cash row + Contribution per contribution row
# model.py (beyond the types and helpers)
paths() -> Paths                             # resolved on every call from the environment
machine_id() -> str                          # /etc/machine-id (FINANCE_MACHINE_ID overrides)
host_label() -> str                          # Tailscale DNS name's first label, else the hostname (FINANCE_HOST_LABEL)
shared_dir(d) -> Path                        # mkdir -p as 755 (store and output dirs)
load_env(path=None) -> dict[str, str]        # KEY=VALUE lines of the env file; values are secrets
# ledger.py (cross-machine handoff; the rest of ledger.py is documented in its docstrings)
dump_text(conn) -> str                       # deterministic; LOCAL_META ('generation') left out
publish(conn) -> dict                        # {'published','generation','bytes','sha256','reason': None|'unchanged'|'empty'|'behind'}
sync_in(readonly=False, wait=None) -> sqlite3.Connection
    # raises StoreBehind (write runs: a newer generation can't be restored yet; `finance` logs its
    # one-line message and exits 0) or NoLedger (nothing to read or start from); both data-free
read_sidecar(p=None) -> dict                 # store/ledger.json ({} while missing or partial)
store_status(p=None) -> dict                 # {'generation','label','machine_id','published_at','bytes','verified'} | {}
local_generation(conn) -> int
db_generation(path=None) -> int | None
backup(conn, backups_dir, keep=14, label='') -> Path   # ledger-YYYYMMDD-<label>.sqlite, pruned apart
# simplefin.py
claim_from_stdin() -> str                    # status line only
parse_pull(data: dict, rules, fetched_at: str) -> ParsedFile   # pure; source 'simplefin', rank 2
pull(conn, rules, dry=False, days=60) -> dict   # {'accounts','mapped','unmapped','new','dup','errors'}
list_accounts(rules) -> list[str]            # one line per SimpleFIN account: id, org, masked name, mapped key
# ingest.py
GLOBS: tuple[str, ...]
candidates(downloads: Path) -> list[Path]
settle(paths: list[Path], max_wait: float = 300) -> list[Path]
sniff(path: Path) -> str | None
run(files: list[Path] | None, rules: dict, conn, dry: bool) -> dict
    # files None: the settled candidates in Downloads plus the store inbox
    # {'new','dup','failed','rejected','files':[{'name','status','source','rows','new','dup'}]}
    # status: imported | duplicate | archived | failed | not-mine | dry-ok | dry-fail
forward(files: list[Path] | None, dry: bool = False) -> dict   # standby: recognised files -> store inbox, no ledger
    # {'forwarded','duplicate','rejected','failed','files':[{'name','status','source'}]}
    # status: forwarded | duplicate | not-mine | failed | dry-ok
inbox_files() -> list[Path]                  # waiting in the store inbox (still-syncing ones left out)
failed_files() -> list[dict]                 # [{'name','date'}] in raw/_failed
# classify.py
categorize(conn, rules, budget, dry=False) -> dict   # {'rows','changed','uncategorized','by_rule':{id:n}}
lines(conn, rules, budget, start, end, by='date') -> list[dict]
    # visible rows with splits expanded and amortization applied; keys: fp, account, date, posted,
    # cents, kind, category, merchant, biz, tags (list), tax_class, desc, recurring_id, split, amortized
recurring(conn, rules, budget, today) -> list[dict]
    # {'id','merchant','cadence','last_cents','last_date','status','change','prev_cents','monthly_equiv_cents','biz','count'}
# taxes.py (pure)
estimate(year: int, inc: dict, budget: dict, *, paid=None, income_start=None) -> dict
solo401k_ceiling(net_se_cents: int, year: int, budget: dict, *, w2_cents=0) -> dict
quarterly(year: int, budget: dict, total_cents: int | None, paid=None, *, required_cents=None, income_start=None) -> list[dict]
bracket_tax(cents: int, brackets) -> int
# policy.py
match_invoices(conn, rules, budget) -> dict
months_to_render(conn, today, all_months=False) -> list[str]
build_model(conn, rules, budget, today) -> dict          # the report model (below)
build_month(conn, rules, budget, month: str) -> dict     # the month model (below)
day_metrics(conn, rules, budget, day) -> dict            # the daily-note money keys, in cents
tax_inputs(conn, rules, budget, year: int) -> dict       # raises ValueError for a year out of scope
tax_report(conn, rules, budget, year: int, today) -> dict
report_text(data: dict, section: str) -> str             # summary|ytd|month|contrib|fun|529|tax|networth|next|investments|alerts
verify_balances(conn, rules, budget) -> list[str]
transfer_report(conn, rules) -> dict                     # {'text','bad'}
verify_categories(conn, rules, budget) -> dict           # {'text','bad'}
# render.py
md_safe(s, limit: int = 80) -> str
render_all(model: dict, months: list[dict], dry: bool = False, *, dashboard: bool = True) -> dict
    # {'written':[rel],'unchanged':n,'skipped':[rel]}; dashboard=False skips the dashboard note and JSON
notify(conn, alerts: list[dict], day: str, dry: bool = False) -> int
view_path() -> str                           # FINANCE_VIEW, default <output>/_view/finance
daily_pattern() -> str | None                # FINANCE_DAILY_PATTERN
daily_note_path(day) -> Path | None          # ValueError for a pattern that leaves the vault
update_daily_notes(metrics: list[dict], dry: bool = False) -> dict   # {'updated':[day],'unchanged':n,'missing':[day]}
# frontmatter.py
read_frontmatter(path) -> tuple[dict, str]
merge(text, updates) -> tuple[str, dict]     # {key: (old, new)} for the changed keys
upsert_frontmatter(path, updates, dry_run=False) -> dict   # FileNotFoundError, FrontmatterError
```

## Report model

`policy.build_model` → `render`. JSON-serialisable, money in int cents, ISO dates.

```text
as_of, policy_note
data_through        {account: date}
stale               [{account, label, days}]
accounts            [{key, label, last4, kind, owner, institution, investment, cents, date, anchor_kind}]
networth            {yours_cents, commingled_cents, unknown_cents, delta_1d_cents|null, series: [[date, cents]]}  (≤ 180 days, yours)
checking            {account, label, cents, date, floor_cents, below_floor} | null
card                {account, label, statement_cents (owed ≥ 0), closing_date, due_date, credit_line_cents,
                     utilization, autopay, paid_since_close_cents, paid_in_full|null} | null
fun_fund            {active, start, monthly_cents, accrued_cents, spent_cents, balance_cents}
yesterday           {date, complete, rows: [{account, label, merchant, category, cents, desc}]}   (desc/merchant untrusted)
month               {month, days_elapsed, days_in_month, spent_cents, budget_cents, income_cents, biz_cents,
                     by_category: [{category, spent_cents, budget_cents|null, biz_cents}]}
investments         [{account, label, owner, value_cents, date, delta_1d_cents|null, delta_mtd_cents|null,
                      delta_ytd_cents|null, net_flows_ytd_cents, holdings: [{symbol, description, value_cents, weight}]}]
individual_stocks   {value_cents, share|null, cap_low, cap_high, over_cap|null}
next_dollar         [{step, id, title, status: done|todo|blocked|n/a, amount_cents|null, detail}]
alerts              [{key, severity: info|warn|crit, title, detail, kind: state|event, since, notify}]
contributions       {year, items: [{kind, label, ytd_cents, target_cents|null, limit_cents|null, deadline, pace: ahead|on|behind|n/a, note}]}
receivables         {open_cents, items: [{id, client, period, cents, status, invoiced_on, sent_on, days_outstanding}]}
five29              {year, withdrawals_cents, qualified_cents, pending_cents, credit_candidate_cents, balance_cents, owner, status: ok|short|pending|n/a, note}
taxes               {year, assumption, total_cents, federal_cents, se_cents, state_local_cents, reserve_cents|null,
                     reserve_target_cents, next_due: {date, amount_cents}|null, quarters: [{due, amount_cents, paid_cents}],
                     marginal_rate, lines: {name: cents}, notes: [str], required_cents, to_date_total_cents, to_date_lines}
                    (taxes, contributions and five29 carry out_of_scope: true and no figures when the model's
                     year has no [tax.<year>] table: see "Tax scope")
capacity            {basis, gross_cents, tax_reserve_cents, after_tax_reserve_cents, spending_cents, investable_cents,
                     split: [{bucket, cents}], note}
recurring           {monthly_total_cents, items: [{merchant, cadence, last_cents, last_date, status, change|null, prev_cents|null}]}
levers              [{id, title, status, est_savings_cents|null, detail}]
todos               [{id, title, status, due|null}]
questions           [{id, text, status}]
warnings            [str]
```

The tax `lines` are `schedule_c_gross`, `biz_expenses`, `home_office`, `schedule_c_net`, `nese`,
`se_tax`, `half_se`, `agi`, `std_deduction`, `taxable_before_qbi`, `qbi_deduction`,
`taxable_income`, `federal_ordinary_tax`, `federal_pref_tax`, `state_taxable`, `state_tax`,
`local_tax`, plus the income lines.

Month model (`policy.build_month`): `month, complete, data_through, by_category: [{category,
spent_cents, budget_cents|null, biz_cents, trend: [3 prior months' spent_cents]}], income: [{label,
cents, tax_class}], income_cents, gifts_cents, withdrawals_529_cents, spent_cents, budget_cents,
biz_cents, personal_cents, surplus: {cents, target_cents, note}, recurring_changes: [{merchant,
change, cents, prev_cents}], capacity (as above), amortized: [{name, cents}], notes: [str]`.

## `rules.toml`

In the store. The order of `[[rule]]` tables matters: the first match wins.

```toml
version = 1                  # a format marker; nothing reads it yet
[accounts.checking]          # the key used everywhere
label = "Example checking"
institution = "bofa"
kind = "checking"            # checking savings credit brokerage ira-roth ira-trad solo401k 529 cash other
owner = "self"               # self | commingled | unknown
last4 = "1111"
aliases = []                 # other last-4s of the same account (a replaced card)
csv_name = "^Checking account"   # Bank of America CSV file-name regex
simplefin = []               # SimpleFIN account ids
credit_line = 0              # dollars (cards)
investment = false
manual_balance = 0           # dollars, with manual_as_of, for an account with no feed
manual_as_of = 2031-01-01

[[rule]]
id = "card-payment"          # stable id
match = 'regex'              # re.search(match, description, re.I)
account = ["checking"]       # optional (string or list)
sign = "out"                 # optional: in | out
min = 0.0                    # optional |amount| bounds (dollars)
max = 1e9
from = 2031-01-01            # optional transaction-date window
to = 2031-12-31
kind = "transfer"            # spend refund income gift transfer interest fee; without it, spend or refund by sign
category = "Internal transfer"
merchant = "Card payment"    # trusted display name
biz = "biz"                  # optional: biz | biz?
tags = ["internal"]          # internal external 529q gamestore fun review splurge-exempt
                             # 529q-window: becomes 529q only inside a budget.toml [[enrollment]] window
                             # 529q-or-credit: counts for the 529 *or* the education credit (policy allocates)
tax_class = "w2"             # se fellowship w2 interest dividend none unknown
recurring = "monthly"        # optional hint: monthly | annual | none
client = "acme"              # a payment from budget.toml [clients.acme] (invoice matching)

[[override]]                 # one transaction, applied after the rules
account = "checking"
date = 2031-03-14            # transaction date
cents = -12345               # optional
match = 'regex'              # optional
set = { category = "Travel", merchant = "Airline", note = "…" }   # kind category merchant tags biz tax_class, and note

[[split]]                    # one transaction -> parts (reports use the parts)
account = "checking"
date = 2031-02-10
cents = -65432
match = 'regex'
status = "pending"           # pending | final; pending: the whole amount stays on pending_category
pending_category = "Education"
[[split.part]]
name = "Meal plan"
category = "Food: meal plan"
cents = 0                    # final parts are negative and sum to the parent
tags = ["529q"]
amortize = { start = 2031-02-01, months = 4 }

[recurring."Merchant"]       # recurring-status overrides
status = "ended"             # active | ended | variable | ignore
ended = 2031-10-05
cadence = "monthly"          # monthly | annual | none
known_prices = [3.49, 7.49]
note = "…"

[fidelity]
contribution = [{ match = 'CONTRIBUTION', kind = "roth-ira", account = "roth" }]

[privacy]
denylist = []                # strings that must never appear in the code
```

Rule validation errors name the table and the problem (`rules.toml [[rule]] #3: unknown kind`),
never the pattern or the description.

## `budget.toml`

In the store. Every table is optional; a step or a figure without its table shows as n/a.
Amounts are dollars unless the key says `cents`.

- top level: `policy_note` (shown with the next-dollar list in the daily note and the dashboard)
- `[policy]` `checking_account`, `checking_floor`, `card_account`, `card_utilization_max`,
  `card_autopay` (none | minimum | full), `splurge_threshold`, `splurge_exclude_categories`,
  `discretionary`, `game_store_7d_max`, `stale_days` (default 7), `individual_stocks_cap`
  (`[low, high]` share, default `[0.05, 0.10]`), `simplefin_stale_days` (default 2), `surplus_to`
  (a label for where the surplus goes)
- `[fun_fund]` `start`, `monthly`, `opening`, `categories`, `tags`
- `[reserves.tax]` `account`, `pct_of = {<income id> = share of each payment}`,
  `monthly_from = {<income id> = dollars per month}`, `payment_categories` (default
  `["Estimated tax"]`)
- `[reserves.emergency]` `account`, `target`
- `[budget.monthly]` category = dollars · `[budget.covered]` `categories` (paid from the 529, left
  out of the cash budget)
- `[[income]]` `id`, `label`, `account`, `rule` (a rule id), `client`, `monthly`, `day`,
  `grace_days`, `start`, `end`, `tax_class`
- `[clients.<key>]` `label`, `terms_days`, `cadence` (default monthly), `period_anchor_day`,
  `send_grace_days`, `start`
- `[entity]` `status` (disregarded | s-corp | pending)
- `[five29]` `balance` or `account`, `owner`, `withdrawal_category` (default "529 withdrawal"),
  `qualified_tags` (default `["529q"]`), `roth_rollover_deadline`
- `[[enrollment]]` `start`, `end`
- `[contrib.<year>]` `roth_ira`, `roth_deadline`, `roth_via_529_rollover`,
  `roth_rollover_deadline`, `solo401k`, `solo401k_deadline`, `taxable`
- `[[contribution]]` manual entries: `date`, `cents`, `kind` (`model.CONTRIB_KINDS`), `tax_year`
- `[tax.<year>]` `std_deduction`, `brackets` (`[[floor, rate], ...]`), `se_rate`, `se_base`,
  `ss_wage_base`, `qbi_rate`, `ira_limit`, `k401_deferral`, `ltcg_zero_max`, `estimates_due`
  (dates), `prior_year`, `notes`, `income_start` (annualised-income method), and the state and
  local figures either flat (`state_std_deduction`, `state_exemption`, `state_brackets`,
  `local_rate`) or as a `[tax.<year>.state]` table (`std_deduction`, `exemption`, `brackets`,
  `local_rate`), which wins over the flat keys. A state without an income tax is zero deduction,
  zero exemption, `brackets = [[0, 0]]` and `local_rate = 0`. Without all of `std_deduction`,
  `brackets`, `se_rate`, `se_base`, `ss_wage_base`, `qbi_rate`, the four state/local figures and
  `ltcg_zero_max` the year is not estimated.
- `[biz_use]` merchant = business share (0–1, or "?" for unknown)
- `[home_office]` `sqft`, `exclusive` (the deduction is taken only when `exclusive = true`)
- `[[lever]]` `id`, `title`, `status`, `detail`, `est_savings` · `[[todo]]` `id`, `title`,
  `status`, `due` · `[[question]]` `id`, `text`, `status`
- `[capacity]` `year`, `basis`, `gross`, `tax_reserve`, `spending` (dollars per month; each
  derived from `[[income]]`, `[reserves.tax]` and `[budget.monthly]` when missing), `split`
  (bucket = share ≤ 1, dollars per month, or "rest"; default the `[contrib.<year>]` Roth IRA and
  Solo 401(k) targets / 12 and the rest to taxable), `note`
- `[verify]` `start`, `end`, `sources`, `exclude`, `exclude_rules`, `tolerance`, `total`, and
  `[verify.categories]`, `[verify.accepted]`, `[verify.balances]` (used by `finance check`, below)

The tax side models a single filer with a Schedule C business (SE tax, QBI, the safe-harbor and
annualised installment rules). An S-corp status is reported as not modelled.

### `finance check --categories` (`[verify]`)

Ledger spending by transaction date per category over `[verify] start..end`, against
`[verify.categories]` (category = expected dollars; `total` = expected dollars for the TOTAL row).
Categories in `exclude` and lines of rules in `exclude_rules` (split parts included) are left out.

- `sources` (default: all): the import sources that count, e.g. `["bofa-csv", "bofa-estmt", "bofa-yes"]`
  to compare against figures taken from statements and exports only (SimpleFIN rows posted after
  the last statement would otherwise fall inside a fixed window).
- `[verify.accepted]`: an explained residual per category (or `TOTAL`), in dollars, with a note:
  `"Category" = { amount = 1.23, note = "why" }` (a bare number is accepted without a note). A row
  passes when |ledger − expected − accepted| ≤ `tolerance` (dollars, default 1) and is then marked
  `accepted <amount>: <note>`; an accepted residual that no longer matches fails, so stale
  acceptances surface.

### Tax scope

Tax items exist only for years with a `[tax.<year>]` table in `budget.toml`. Any other year (a
past year that is already handled, or a year not set up yet) is out of scope: `finance tax --year Y`
prints only a short refusal (no figures), `policy.tax_inputs` raises `ValueError`, a model built
for such a year has `taxes`, `contributions` and `five29` placeholders with `out_of_scope: true`
and no figures (next-dollar steps 3, 6 and 7 are `n/a`; no tax-deadline, contribution-pace or 529
alerts), and a `prior_year` without a table is never estimated.

## Alerts

`policy.build_model` → `alerts`. Titles never carry amounts or merchant names (they reach
notifications); details may. `event` alerts need a row dated and imported within the last 7 days.
A notification repeats at most once every 7 days per alert.

| Key | Severity | When |
|---|---|---|
| `checking-floor` | warn (crit below 0) | checking below `[policy].checking_floor` |
| `card-utilization` | warn | latest statement balance / line above `card_utilization_max` |
| `card-autopay` | info | `card_autopay` is not `full` |
| `recurring-new:<id>:<date>` | info, event | `classify.recurring` reports a new series |
| `recurring-price:<id>:<date>` | warn (increase) / info (decrease), event | a series changed price |
| `splurge:<fp>` | info, event | a row tagged `splurge` |
| `game-stores-7d:<date>` | warn, event | `gamestore` rows over `game_store_7d_max` in 7 days |
| `tax-deadline:<date>` | warn (reserve short or not opened) / info (reserve covers it) | an estimated-tax installment due within 14 days (in January also the prior year's last one, if that year is in scope) |
| `invoice-unsent:<client>:<start>` | warn | a monthly billing period ended `send_grace_days` ago without a sent invoice |
| `invoice-unpaid:<id>` | warn | a sent invoice past `terms_days` |
| `roth-rollover:<year>` | warn (≤ 30 days to the deadline) / info | a Roth IRA target funded by a 529 rollover that is not done yet |
| `contribution-pace:<kind>:<year>` | warn (≤ 30 days to the deadline) / info | Roth IRA, Solo 401(k) or taxable behind pace |
| `five29-excess:<year>` | warn | from Dec 1: 529 withdrawals above qualified expenses |
| `income-late:<id>:<month>[:unverified]` | warn / info (data doesn't reach today) | an `[[income]]` payment missing after `day` + `grace_days` |
| `stale-data:<account>` | warn (info for investment accounts) | data older than `stale_days` |
| `failed-files` | warn | files in `raw/_failed` |
| `uncategorized` | info | uncategorised rows in the last 60 days |
| `review` | info | rows tagged `review` |
| `simplefin-unmapped` | info | SimpleFIN accounts that no `rules.toml` account lists |
| `simplefin-errors` | warn | the last pull reported connection errors: open SimpleFIN Bridge to fix the connection |
| `simplefin-failing` | warn | an account maps a `simplefin` id and the newest successful pull is more than `simplefin_stale_days` (default 2) days old, or there is none: see `journalctl --user -u finance-daily` |

## Tests

Run as a normal user (never root) from the checkout: `python3 -B -m unittest discover -s tests`.
`tests/util.py` gives a temp environment (`TempEnv`): a temp vault whose `Finance/_store` holds
fake rules and budget (`FINANCE_STORE`), a temp data dir and database, a host gate that exits 0
(or none at all, for single-machine mode), a fixed machine id and label (`FINANCE_MACHINE_ID`,
`FINANCE_HOST_LABEL`), no notifications, and `sample_model()`. It clears `FINANCE_OUTPUT`,
`FINANCE_VIEW`, `FINANCE_DAILY_PATTERN`, `FINANCE_DAILY_LOCK` and `FINANCE_SOURCE` so the settings
of whoever runs the tests do not leak in. `tests/test_sync.py` covers the store, the handoff (two
data dirs sharing one store) and the host gate; `tests/test_daily_notes.py` covers the daily-note
keys and `frontmatter.py`.
