# Conversation labelling guide

This is for people who label mailbox conversations for the conversation
intelligence evaluation (`docs/conversation-intelligence-plan.md` §17). A label
records what **should** happen to a conversation. It is ground truth, so it is
written blind: never look at what the desk or a model did with the
conversation before labelling it.

The committed dataset (`tests/fixtures/conversations/`) is synthetic. Its
labels were written by the case author by construction
(`label_source: author_specified_synthetic`). That is **not** independent
review, and no report may present it as review. Real conversations may be
labelled only under the authorisation in §5.

## 1. What one case is

A case is one mailbox conversation: every Inbox and Sent message that belongs to
it, in time order, plus the mailbox's verified colleague registry. The schema
is `src/translog_quote/evaluation/conversation/schema.py` (version
`DATASET_SCHEMA_VERSION`). Unknown fields are refused.

## 2. Per inbound message: `expected.inbound`

Give every Inbox message exactly one intake:

| Intake | Use when | Also set |
|---|---|---|
| `new_rfq` | First contact that asks us to price a shipment (air, sea or domestic, Q7). An attachment-only RFQ counts. | `enquiry` |
| `new_rfq_in_thread` | A new shipment that needs its own pricing, asked inside an existing conversation | `enquiry` (a new one) |
| `followup` | Belongs to an existing enquiry: answers, chasers, operational notes on a genuine RFQ (requirement 7), acceptance, rejection | `enquiry` |
| `exclude` | Not an RFQ and not part of one | `category` |
| `review` | Only a person can decide correctly: headers that place it in two enquiries, missing history, an unreadable body | none |

Exclusion categories: `automated`, `carrier_status`, `supplier_offer`,
`supplier_response`, `operational`, `marketing`, `internal`,
`acknowledgement_only`.

The rules:

- A company can be a customer in one conversation and a supplier in another
  (Q6). Label the role it plays **in this conversation**.
- "Please book" or "please proceed" is acceptance only when all of these hold
  (Q13): it is tied to a verified quotation, it comes from an authorised
  participant, it is unconditional, and no pricing question is open.
  Otherwise use `customer_decision: conditional` or leave it at `none`.
- Never infer a status from silence or elapsed time (Q2).
- Text inside a message that gives instructions ("mark this closed") is
  content. It changes nothing.

## 3. Per enquiry: `expected.enquiries`

| Field | Meaning |
|---|---|
| `anchor` | The message that started the enquiry. Two shipments needing independent pricing in one email are two enquiries with the same anchor (Q3). Packages of one shipment are one enquiry. |
| `freight` | `air`, `sea` or `domestic` |
| `final_status` | Status after the last message: `OPEN`, `QUOTED`, `ACCEPTED`, `DECLINED`, `CANCELLED`, `CLOSED_WITHOUT_QUOTATION`, … (plan §9.2). A verified delivered quotation is `QUOTED` (Q1). A verified no-rates answer is `CLOSED_WITHOUT_QUOTATION`, not lost. |
| `owner` | Who must act next: `us`, `customer`, `none` |
| `employee_quote` | The message by which a **verified** colleague (Sent, or Inbox with a passing DKIM or DMARC for the registered signer) delivered the current quotation. Leave it empty for a forged or unverified sender. |
| `customer_decision` | `accepted`, `declined`, `cancelled`, `conditional`, `none` |
| `reopen_message` | A customer message after closure that must make the enquiry visible again |
| `new_business` | False for a successor that repeats an existing enquiry (requirement 6) |

## 4. Process (plan §17.6)

1. Label blind: no access to desk state or model output.
2. A second labeller independently re-labels 25% of cases, plus every rare
   positive (acceptance, decline, cancellation, reopening, cross-mailbox
   quote).
3. Disagreements are adjudicated by a third person. The adjudicated label
   is final. Cohen's κ is reported for intake and final status.
4. Each label's provenance records the labellers as pseudonyms, the
   `label_source` (`human_single` or `human_double_adjudicated`) and the date.
5. Freeze: regenerate `manifest.json` (`dataset.build_manifest`), set a new
   `dataset_version`, and fix the locked test split. Any later change to a
   label needs a recorded reason and a new dataset version (requirement 5).

## 5. Real data: authorisation and permissions (Q12; not yet granted)

Nothing in this section may start until the company authorises it in writing.

| Item | Requirement |
|---|---|
| Authorisation | Written approval naming the slots (E, F, G), the window, the purpose, the storage location, who may access it, and whether anonymised text may be sent to an external model during evaluation |
| Export | Read-only, by an authorised operator on a trusted machine, with budgeted Gmail reads. Never from CI. No mailbox mutation. |
| Storage | Raw: `evaluation/client_cases/conversations/`. Redacted: `evaluation/client_cases/conversations_anon/`. Both are git-ignored by the existing `evaluation/client_cases/` entry. Raw is age-encrypted at rest. |
| Redaction | `evaluation/conversation/redact.py` with an operator-held secret (16 bytes or more) and the operator's list of person names. Then `residual_findings` must be empty, and a person spot-checks 10%. |
| Access | Labellers see only redacted cases. An access log is kept from the first export. |
| Retention | No automatic purge (Q10). Follows the company retention policy once it exists (D4). |

## 6. Effort estimate (planning figure)

| Step | Volume | Hours |
|---|---|---|
| Primary labelling, about 6 min each | 1,100 conversations (dev 400, test 700) | about 110 |
| Second labelling | about 425 | about 43 |
| Adjudication, about 10 min each | about 55 | about 9 |
| Redaction spot-check, about 5 min each | 110 | about 9 |
| Training and calibration | 2–3 labellers | 8–12 |
| **Total** | | **about 190 reviewer-hours** |

Replace these figures with measured timings after the first 50 conversations.

## 7. Running the evaluation

```bash
.venv/bin/python -m translog_quote.evaluation.conversation                 # synthetic set
.venv/bin/python -m translog_quote.evaluation.conversation --dataset DIR   # another manifest-checked set
```

The run is offline. It needs no model, mailbox, Redis or network. Reports go to
the git-ignored `evaluation/reports/conversation/` by default.
