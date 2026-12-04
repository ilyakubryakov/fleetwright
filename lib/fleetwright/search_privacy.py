"""Heuristic search filters for common credential formats."""
import re


# Any of these anywhere: the whole file stays out of the index.
CREDENTIAL_MARKER = re.compile(
    r'-----BEGIN [A-Z ]*PRIVATE KEY-----|\bAKIA[0-9A-Z]{16}\b|\bgh[pousr]_[A-Za-z0-9]{30,}|'
    r'github_pat_[A-Za-z0-9_]{30,}|\bsk-(ant-)?[A-Za-z0-9_-]{24,}|\bxox[abprs]-[A-Za-z0-9-]{10,}|'
    r'\bAIza[0-9A-Za-z_-]{35}\b|\beyJ[A-Za-z0-9_-]{10,}\.eyJ[A-Za-z0-9_-]{10,}\.|'
    r'\bage1[0-9a-z]{58}\b|AGE-SECRET-KEY-1')
# Only the chunk goes: notes that discuss passwords are fine, values are not.
_SEARCH_WORD = (r'(password|passwd|pwd|passphrase|secret|token|api[ _-]?key|client[ _-]?secret)')
# Checked on text with Markdown markup (**, `, #, >) blanked out, so headings,
# bold labels and code spans read as plain "Password: value".
SEARCH_ASSIGNMENT = re.compile(
    r'(?i)(?<![a-z0-9])' + _SEARCH_WORD + r'\w*["\']?\s*(?:\([^)\n]*\)\s*)?[:=]+\s*["\']?'
    r'(?!\$|<|\{|see\b|in\b|from\b|from:|stored\b)[^\s"\']{6,}')
# Command-line flags (`--token k42q...`, `--password=...`) and kubeadm bootstrap tokens.
SEARCH_CLI_SECRET = re.compile(
    r'(?i)--(token|password|passwd|secret|api-key)[ =]["\']?(?!\$|<|\{)[^\s"\']{6,}|'
    r'\b[a-z0-9]{6}\.[a-z0-9]{16}\b')
# Linear: up to the first '|' without backtracking (two greedy .* around '|' went cubic
# on a long line of pipes, 2026-11-30 review). Same lines match as before.
SEARCH_TABLE_ROW = re.compile(r'(?im)^[^\n|]*\|.*?\b' + _SEARCH_WORD + r'.*$')
