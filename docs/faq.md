# FAQ

[Fleetwright](../README.md) / [Documentation](README.md) / Setup

## Do I need Obsidian, Ollama or a separate database server?

No. Notes are
Markdown files, SQLite is built into Python, and embeddings are optional.

## Why did search show an older result?

The hourly sync may not have run,
or `--no-save` may have read the preceding checkpoint. Run `fleet-search index`
and retry. Set `--source` to avoid unrelated matches.

## Why does an endpoint list a model that fails to answer?

Model listing
only tests the catalog. It neither loads weights nor sends an inference
request.

## Does a quota adapter calculate billing from my ledger?

No. Subscription
limits and transcript token accounting are independent. Compare the ledger's
relative units within your own usage reports, not against an invoice.

## Can I copy the state directory between devices?

It is local state with
live SQLite databases and per-machine paths. Sync Markdown notes with your
preferred method. Create a fresh index and ledger on the other machine.

## What if the discovered document pairs differ in wording?

The checker
reports differing line counts as information and missing sections as
findings. Review the substance with the peer agent and reconcile decisions
in a common note.

## Can I run the tests without accounts?

Yes. The suite uses temporary
files, synthetic transcripts and fake CLI or embedding responses.

---

[Previous: macOS](macos.md) · [All guides](README.md) · [Next: Sessions](sessions.md)
