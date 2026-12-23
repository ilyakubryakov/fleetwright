# Contributing

[Fleetwright](README.md) / [Documentation](docs/README.md) / Development

Keep tools portable across macOS and Linux, favor Python's standard library,
and include an offline regression test for behavior changes. Run
`python3 -m unittest discover tests` before submitting a change.

Document CLI changes in the relevant guide and keep the two instruction
templates in sync. Use synthetic fixtures only. Never include a real
transcript, vault export, credential, or host-specific configuration.
