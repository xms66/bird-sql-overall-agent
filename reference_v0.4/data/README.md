# External data for reference_v0.4

Do not commit BIRD databases, test data, or private evaluation outputs.

Expected files when using the default paths:

```text
data/
  dev.json
  dev_20251106.json
  baseline_per_question.jsonl
  mschema/
    <db_id>.txt
  databases/
    <db_id>/
      <db_id>.sqlite
```

Notes:

- `dev.json`: BIRD Dev questions with `question_id`, `db_id`, `question`,
  `evidence`, `SQL`, and `difficulty`.
- `dev_20251106.json`: cleaned/reference Dev question list used for a second
  scoring view.
- `baseline_per_question.jsonl`: per-question results from the baseline run,
  used to select `correct == 0 and gold_status == "ok"` questions.
- `mschema/<db_id>.txt`: precomputed M-Schema text for each database.
- `databases/<db_id>/<db_id>.sqlite`: read-only SQLite databases.

The batch driver opens databases in read-only mode. Gold SQL is never exposed
to inference or judging.
