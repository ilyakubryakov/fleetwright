# Gated scheduled tasks

Let a cheap program decide if a model needs to run. The gate reads an input
feed and cursor and emits only the new items. An orchestrator runs the task
when there are items, then advances the cursor only once the output has
succeeded. A retry may see the same inputs, so use idempotent output where
possible.

```mermaid
flowchart TD
    T[Timer] -->|runs deterministic check| G[Gate]
    S[(Cursor)] -->|last successfully handled ID| G
    F[Input feed] -->|IDs and minimal metadata| G
    G -->|nothing new| Z[Exit without model]
    G -->|batch and proposed cursor| M[Model task]
    M -->|error or interrupted| K[Leave cursor unchanged]
    M -->|confirmed success| C[Commit exact batch]
    C -->|compare and advance| S
```

For mail triage, a gate could use IMAP UID and UIDVALIDITY plus a few
headers. Skip old messages cheaply and do not send bodies or credentials
as gate output. Treat header text as untrusted input. Use a per-mailbox
cursor, and detect an epoch change before reusing a UID.

Try the [generic gate](../examples/gate.py) with a JSONL feed of objects with
increasing positive integer IDs:

```sh
printf '%s\n' '{"id":1,"summary":"A new item"}' > feed.jsonl
python3 examples/gate.py gate feed.jsonl cursor.json > batch.json
# Process the batch only when gate exits 0. Exit 1 means no work.
# On success, and using the very same batch:
python3 examples/gate.py commit feed.jsonl cursor.json < batch.json
```

An error exits 2. Run only one downstream processor per feed if duplicate
side effects would matter. The commit lock prevents a stale batch from
moving the cursor, but does not prevent two workers from processing it.
This is a pattern and example, not another installed schedule.
