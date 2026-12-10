"""Quarterly agent: categorise bank lines, total them in code, submit with a human gate.

The pipeline is driven by code, not by the model:

1. ``categoriser``   one model call labels every bank line using LABELLING.md.
2. ``totals``        year-to-date figures computed in integer pence (no model).
3. ``approval``      a PreToolUse hook that (a) refuses any prepare call whose
                     figures differ from step 2 and (b) asks the human before submit.
4. ``run``           the submission agent: Claude with only the mtd-mcp tools,
                     reporting "submitted" only on a verified read-back.

Sandbox only. Not tax advice.
"""
