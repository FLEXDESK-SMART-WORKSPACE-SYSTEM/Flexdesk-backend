# FLEXDESK evaluation dataset

`build_dataset.py` creates a reproducible temporal holdout artifact from confirmed
booking records. It does **not** create or invent participant records. The exporter
requires PostgreSQL, a private pseudonymization key, an explicit source-data
authorization confirmation, and an explicit time split.

## Data requirements and safeguards

- Use only real confirmed bookings that the organization has authorized for
  evaluation. The command-line confirmation is an intentional gate, not a substitute
  for privacy/legal review, participant notice/consent where required, or an approved
  retention policy.
- Never point the exporter at synthetic seed history and call the result a real
  evaluation dataset. Synthetic records are not automatically identifiable from the
  schema, so provenance must be verified by the operator.
- `user_id` and `workspace_id` are HMAC-pseudonymized. Set a private
  `FLEXDESK_EVAL_PSEUDONYM_KEY` of at least 32 characters and keep it outside the
  exported artifact. Do not commit the key or generated datasets.
- The output includes dates, workspace type, and pseudonymous event histories.
  Treat the artifact as sensitive, restrict access, and delete it according to the
  approved data-governance plan.
- One recommendation case per user uses the first booking on/after the cutoff as
  its holdout; earlier confirmed bookings form its history. Daily workspace-type
  counts are split by the same cutoff for demand evaluation, with zero-booking
  calendar dates included for every current workspace type. Canceled bookings are
  excluded.
- The default readiness guard is 30 eligible users and 28 holdout dates. These are
  conservative project protocol thresholds, not a universal statistical guarantee.
  A ready artifact still does not establish accuracy until the evaluation protocol,
  baseline, metrics, and acceptance criteria are reviewed.

## Run

From `Flexdesk-backend`, configure an authorized PostgreSQL `DATABASE_URL` and a
private `FLEXDESK_EVAL_PSEUDONYM_KEY`, select dates, then confirm the source data:

```powershell
$env:FLEXDESK_EVAL_PSEUDONYM_KEY = Read-Host "Evaluation pseudonym key"
.\.venv\Scripts\python.exe .\evaluation\build_dataset.py `
  --start 2025-01-01 `
  --cutoff 2025-10-01 `
  --end 2025-12-01 `
  --confirm-authorized-real-data
```

The script writes a JSON artifact under `evaluation\datasets` by default, prints a
SHA-256 digest and coverage summary, and exits with status 2 when the dataset does
not meet the configured readiness thresholds. Inspect the artifact's `warnings`
and `coverage` before evaluation. No dataset is included in source control.

The unit tests use tiny constructed fixtures only to verify splitting and
pseudonymization; those fixtures are not a research or production dataset.
