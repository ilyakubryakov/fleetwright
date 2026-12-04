"""Heuristic search filters for common credential formats."""
from functools import lru_cache
import re


# Any of these anywhere: the whole file stays out of the index.
CREDENTIAL_MARKER = re.compile(
    r'-----BEGIN [A-Z ]*PRIVATE KEY-----|\bAKIA[0-9A-Z]{16}\b|\bgh[pousr]_[A-Za-z0-9]{30,}|'
    r'github_pat_[A-Za-z0-9_]{30,}|\bsk-(ant-)?[A-Za-z0-9_-]{24,}|\bxox[abprs]-[A-Za-z0-9-]{10,}|'
    r'\bAIza[0-9A-Za-z_-]{35}\b|\beyJ[A-Za-z0-9_-]{10,}\.eyJ[A-Za-z0-9_-]{10,}\.|'
    r'\bage1[0-9a-z]{58}\b|AGE-SECRET-KEY-1')
# Only the chunk goes: notes that discuss passwords are fine, values are not.
_SEARCH_WORD = r'password|passwd|pwd|passphrase|secret|token|api[ _-]?key|client[ _-]?secret'
# Command-line flags (`--token k42q...`, `--password=...`) and kubeadm bootstrap tokens.
SEARCH_CLI_SECRET = re.compile(
    r'(?i)--(token|password|passwd|secret|api-key)[ =]["\']?(?!\$|<|\{)[^\s"\']{6,}|'
    r'\b[a-z0-9]{6}\.[a-z0-9]{16}\b')


@lru_cache(maxsize=8)
def configurable_filters(terms, references):
    """Extend credential labels and distinguish non-secret reference phrases."""
    word = '(?:' + '|'.join([_SEARCH_WORD, *(re.escape(term) for term in terms)]) + ')'
    reference = '|'.join([r'\$|<|\{|see\b|in\b|from\b|from:|stored\b',
                          *(f'(?:{pattern})' for pattern in references)])
    try:
        # Match against text with Markdown markup blanked out.
        assignment = re.compile(r'(?i)(?<![a-z0-9])' + word
                                + r'\w*["\']?\s*(?:\([^)\n]*\)\s*)?[:=]+\s*["\']?'
                                + rf'(?!{reference})[^\s"\']{{6,}}')
    except re.error as error:
        raise ValueError(f'Invalid search.credential_reference_patterns: {error}') from error
    table_row = re.compile(r'(?im)^[^\n|]*\|.*?\b' + word + r'.*$')
    return assignment, table_row
