# Quarterly

**A safety-first AI bookkeeping agent for Making Tax Digital, and an open benchmark (SoleTraderBench) that measures whether it can be trusted.**

> ⚠️ **Not tax advice.** Quarterly helps with record-keeping. A human reviews and approves everything before anything is sent. Categorisation labels follow public HMRC guidance and may be wrong for your circumstances; ask a qualified accountant.
>
> 🧪 **HMRC sandbox only.** This project talks only to HMRC's test environment, using synthetic data and HMRC-issued test users. It contains no production endpoints or credentials, and it is not affiliated with or endorsed by HMRC.

## Status

Early build (week 1). Results will appear here only once they are measured.

| Part | What it is | Status |
|---|---|---|
| `mtd_mcp` | Python MCP server for HMRC's MTD Income Tax sandbox APIs | in progress |
| agent | Claude Agent SDK agent: categoriser + reviewer sub-agents, human approval gate | not started |
| `skills/uk-mtd-bookkeeping` | Agent Skill with HMRC category guidance and abstention rules | not started |
| SoleTraderBench | Synthetic labelled dataset, code graders, pass@k / pass^k harness | not started |

## Why

Making Tax Digital for Income Tax applies from April 2026 to sole traders and landlords with qualifying income over £50,000, then over £30,000 from April 2027 and over £20,000 from April 2028. They must send quarterly updates through compatible software. Categorising every transaction correctly, four times a year, is the hard part. This project asks: can an agent do that accurately, say when it is unsure, and never claim or send something it should not?

## Quick start (sandbox)

Requires Python 3.12 and [uv](https://docs.astral.sh/uv/).

```powershell
uv sync
copy .env.example .env   # then fill in your own HMRC *sandbox* application credentials
uv run pytest
```

## Licence

MIT. See [LICENSE](LICENSE).
