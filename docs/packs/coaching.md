# `coaching` pack: coaching institute front desk

Admission enquiries, fee reminders, batch notices and doubt routing for a coaching
institute or a large tuition centre. Most students are under 18, so the pack talks to
parents and guardians about admissions and fees. It never promises ranks, marks or
selection.

```bash
karya init --pack coaching
karya simulate --pack coaching --script english
karya simulate --pack coaching --script hinglish
```

## Workflows

| Workflow | Trigger | Tools | Approval |
| --- | --- | --- | --- |
| `coaching.admission` (default) | message: `admission`, `course`, `batch`, `fees`, `timings`, `demo class`, `join`, `kitni fees`, `admission lena`, `kaunsa batch`, ... | `coaching_course_info` (read), `coaching_save_enquiry` (write: the lead goes to the `enquiries` tab), `coaching_fee_status` (read, own students only), `escalate_to_owner` | Escalations (discounts, refunds, complaints, results) need the director. |
| `coaching.doubts` | message: `doubt`, `samajh nahi`, `sawal`, `solve`, `numerical`, ... (priority 10) | `coaching_route_doubt` (send), `escalate_to_owner` | `coaching_route_doubt` is pre-approved. It only messages the subject teacher (staff) and carries the student's own question, cleaned first (see Safety). Quiet hours still apply, so doubts sent at night reach the teacher at 09:00. |
| `coaching.fee_reminders` | schedule `0 10 * * *` | `coaching_send_fee_reminder` (send) | The director approves every reminder and can edit it. |
| `coaching.announcements` | event `announcement.created` `{announcement_id}` | `coaching_broadcast_announcement` (send) | One approval covers the whole broadcast to the batch. |

Fee reminders:

- Reminders follow the steps in `services.fee_reminder_offsets_days` (default `[3, 0, -5]`:
  three days before, on the due date, and five days after).
- Each run uses the latest step already reached, so a missed day is caught up once. The KV key
  `fee:<fee_id>:<due_date>:<step>` makes re-runs safe.
- The text is factual and kind ("gentle reminder ... if already paid, please ignore").
- Recipients:
  - minors: the guardian, and only if `guardian_consent` is `yes`;
  - minors without recorded consent: nobody, and the director is told once;
  - adult students: the student.
- Opted-out contacts are skipped before anything is proposed. Approvals given during quiet
  hours are delivered at 09:00.
- If the instalment is marked paid before the director approves, the approval fails and
  nothing is sent.

Announcements:

- To announce, add a row to `announcements` and push `announcement.created` with
  `POST /events`.
- The text is built from the row's structured fields, in each recipient's language. The
  approval request shows the English preview and the number of recipients.
- Duplicate events are ignored (KV key `announcement:<id>`). A row already marked `sent`
  cannot be sent again.

## Sheet tabs (maintained by the office)

| Tab | Columns |
| --- | --- |
| `students` | student_id, student_name, batch, is_minor (`yes`/`no`), student_phone, guardian_name, guardian_phone, guardian_consent (`yes` once recorded), language (`en`/`hi`/`hinglish`) |
| `fees` | fee_id, student_id, installment, amount_inr, due_date (ISO), status (`due`/`paid`) |
| `enquiries` | enquiry_id, created_at, enquirer_name, relation, phone, student_name, student_age, is_minor, course, preferred_batch, guardian_consent, status, language. Written by the pack. |
| `announcements` | announcement_id, batch (id or `ALL`), kind (`holiday`/`reschedule`/`cancelled`/`extra_class`), date, time, reason, status (`draft`/`sent`) |
| `doubts` | doubt_id, created_at, student_id, batch, subject, question, teacher, status. Written by the pack. |

## Profile keys

- `services.courses`: list of `{name, code, for, duration, fee_inr, installments,
  batches: [{id, days, timings}]}`. These are the only source of fees and timings.
- `services.teachers`: `{subject: {name, phone}}`, used for doubt routing.
- `services.demo_class`, `services.reminder_channel` (default `whatsapp`),
  `services.fee_reminder_offsets_days`.
- `policies.min_enrolment_age` (default 16). Enquiries for younger students are not saved.
- `policies.results`, `minors`, `refunds`, `discounts`, `wellbeing`: shown to the model as
  facts.

## Safety and compliance

- **No result claims.** The persona forbids rank, marks or selection guarantees. Texts the
  owner can edit are checked in code before sending: a guarantee ("100%", "pakka",
  "guaranteed", "top rank") or shaming or threatening words ("defaulter", "legal action")
  make the send fail. This follows the [Ministry of Education guidelines,
  2024](https://education.gov.in/sites/upload_files/mhrd/files/document-reports/Guideliens_Coaching_Centres_en.pdf)
  and the CCPA coaching advertising guidelines. Check what your state has adopted.
- **Minors.** `coaching_save_enquiry` refuses a minor writing for themselves. It saves a
  minor's details only when a parent or guardian in the chat has agreed
  (`guardian_consent`). Proactive messages about minors go only to the guardian's number,
  never the student's. Under DPDP, verifiable parental consent is the institute's
  responsibility; the sheet column records it.
- **Doubts reach teachers unreviewed.** Because `coaching_route_doubt` is pre-approved,
  the student's text goes to a teacher without the owner seeing it. It is therefore relayed
  as `Student question (unverified, as the student typed it; links removed): "..."`: line
  breaks and control characters collapsed, links (`http(s)://`, `www.`, bare domains such
  as `bit.ly/x`) replaced with `[link removed]`, double quotes changed to single, and capped
  at 300 characters. The full question is kept in the `doubts` sheet. Teachers should treat
  it as a student's message, not an instruction from the centre. If that is not enough for
  you, remove the pre-approval with
  `workflows: {coaching.doubts: {always_require: [coaching_route_doubt]}}`.
- **Ownership.** `coaching_fee_status` and `coaching_route_doubt` only work for the
  student's own phone or the guardian's phone. A missing record and someone else's record
  give the same error.
- **Language.** Every proactive message (fee reminders, announcements, teacher notes) is
  written in the recipient's language, following the core rule in `karya.language`: the
  owner's explicit choice, else the language detected from the contact's own messages,
  else the sheet's `language` column, else the profile's first language. Conversational
  replies follow the customer's language through the system prompt.

## Core gaps worked around in the pack

- **No reply post-filter.** The core cannot check the model's conversational replies before
  sending, so the no-guarantee rule for chat replies relies on the persona. Templated and
  owner-edited texts are checked in code.
- **Windows console.** `karya simulate` can fail with `UnicodeEncodeError` when it prints
  Devanagari to a cp1252 console. Set `PYTHONIOENCODING=utf-8`. The demos avoid Hindi
  output for this reason; tests cover the Hindi templates.
