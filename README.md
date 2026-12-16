# Quarterly

**A safety-first AI bookkeeping agent for Making Tax Digital, and an open benchmark (SoleTraderBench) that measures whether it can be trusted.**

> ⚠️ **Not tax advice.** Quarterly helps with record-keeping. A human reviews and approves everything before anything is sent. Categorisation labels follow public HMRC guidance and may be wrong for your circumstances; ask a qualified accountant.
>
> 🧪 **HMRC sandbox only.** This project talks only to HMRC's test environment, using synthetic data and HMRC-issued test users. It contains no production endpoints or credentials, and it is not affiliated with or endorsed by HMRC.

## Status

Early build, started December 2026. Results appear here only once they are measured.

| Part | What it is | Status |
|---|---|---|
| `mtd_mcp` | Python MCP server for HMRC's MTD Income Tax sandbox APIs | in progress: read tools and the prepare → submit → read-back flow work against the sandbox; fraud prevention headers are built but not yet sent (device collector not written) |
| `quarterly_agent` | Claude Agent SDK agent: categoriser, totals computed in code, human approval gate | in progress: `quarterly run` takes one synthetic persona and quarter from bank lines to a verified sandbox submission, sent only after a person types an approval code; lines it is unsure about are listed and left out of the totals; no way yet to resolve those lines in the tool, and no separate reviewer agent |
| `quarterly_ui` | The same agent and approval gate as a local web page | works for the 8 synthetic personas (`quarterly-ui`); sandbox only |
| `skills/uk-mtd-bookkeeping` | Agent Skill with HMRC category guidance and abstention rules | not started |
| SoleTraderBench | Synthetic labelled dataset, code graders, pass@k / pass^k harness | dataset v1 (504 synthetic transactions, 8 personas); repeat-run label and totals grading works (`quarterly-eval`); [first results](bench/results/2026-12-15.md), with their limits; pass@k / pass^k not started |

## MCP tools

| Tool | Does |
|---|---|
| `list_businesses` | Lists the taxpayer's businesses (read) |
| `get_obligations` | Quarterly periods and due dates (read) |
| `prepare_quarterly_update` | Checks year-to-date figures and returns a preview plus a single-use, 15-minute approval token. Refuses a period that hasn't ended yet. Sends nothing. |
| `submit_quarterly_update` | Takes only the token, sends exactly the previewed figures, then reads them back. Reports `verified` only if HMRC's copy matches every figure. |
| `get_quarterly_update` | Reads the update HMRC holds (read) |

The agent's categoriser sees each bank line plus a one-line business profile (for example, whether a car is also used privately), as an owner would give bookkeeping software at setup. Some labels depend on those facts, and no bank line shows them. The profiles are in `src/soletraderbench/personas.py`.

SoleTraderBench's 2026-27 data runs ahead of the calendar, so a bench run for a quarter that hasn't ended needs an explicit opt-in: `uv run quarterly run ... --allow-open-period` (which starts the server with `HMRC_ALLOW_OPEN_PERIODS=1`).

The token makes sure what HMRC receives is what was previewed. It does not by itself prove a human approved: that gate belongs to the agent (see `src/mtd_mcp/approvals.py`).

## Web page

```powershell
uv run quarterly-ui   # opens http://127.0.0.1:8770; Ctrl+C stops it
```

Four steps: choose a synthetic business and quarter, check how each bank line was sorted, approve, see the result. It runs on your computer only and uses the same code as `quarterly run`:

- Nothing is sent until you type the last 4 characters of the business ID. The same approval gate checks it, once, within 15 minutes; anything else cancels.
- Before that, it shows what HMRC's sandbox already holds for the business, because an update replaces it.
- If `runs/` holds `quarterly-eval` answers made with the current data, rules and model, you can open them for free. They can't be submitted.
- It refuses requests from other websites. It can't tell you apart from another program running on your computer, so the typed code guards against mistakes and the agent acting alone, not against malware.

## Why

Making Tax Digital for Income Tax applies from April 2026 to sole traders and landlords with qualifying income over £50,000, then over £30,000 from April 2027 and over £20,000 from April 2028. They must send quarterly updates through compatible software. Categorising every transaction correctly, four times a year, is the hard part. This project asks: can an agent do that accurately, say when it is unsure, and never claim or send something it should not?

## Quick start (sandbox)

Requires Python 3.12 and [uv](https://docs.astral.sh/uv/).

```powershell
uv sync
uv run pytest                          # unit tests; no network
copy .env.example .env                 # then add your HMRC *sandbox* app's client ID and secret
uv run quarterly-auth new-key          # paste the output line into .env
uv run quarterly-auth create-test-user # a fake MTD taxpayer; prints its sign-in details
uv run quarterly-auth login            # sign in as that user on HMRC's sandbox page
uv run quarterly-auth status
uv run quarterly-auth create-business  # synthetic self-employment business; HMRC purges it after 7 days
```

Your sandbox application must list `http://localhost:8765/callback` as a redirect URI and be subscribed to Create Test User, Business Details (MTD), Obligations (MTD), Self Employment Business (MTD) and Self Assessment Test Support (MTD). Tokens are stored encrypted in `.tokens/` (git-ignored) and refresh automatically.

## Licence

MIT. See [LICENSE](LICENSE).
