# Data processing agreement (draft)

**Draft for counsel. Not legal advice and not an offer.** Square brackets are open points.

Parties: the customer (controller) and [VisionPilot operating entity] (processor).

## 1. Subject matter and duration

The processor provides camera monitoring, alerting and device control as described in the order. Processing lasts for the term of the order plus the deletion period in section 9.

## 2. Nature, purpose and data

- Nature: storage, analysis of video frames by computer vision and language models, notification delivery.
- Purpose: detecting the events the customer configures and telling the customer's chosen recipients.
- Personal data: images of people and vehicles captured by the customer's cameras, event summaries, account details of the customer's users (name, email, phone), device and access logs.
- Special categories: none intended. The service does not perform face recognition or create biometric identifiers, and does not record audio.
- Data subjects: the customer's staff, household members, visitors and passers-by in camera view.

## 3. Processor obligations

1. Process only on documented instructions of the customer, including the product settings the customer chooses (retention, masks, triggers).
2. Ensure persons authorised to process are bound by confidentiality.
3. Apply the measures in the security annex (docs/SECURITY.md): tenant isolation, encryption at rest for camera credentials, TLS in transit, hashed API keys and passwords, audit logging, access limited to staff with a need.
4. Assist the customer with data subject requests using the export, deletion and retention tools, and with DPIAs.
5. Notify the customer of a personal data breach without undue delay and within [48] hours of becoming aware.
6. Allow audits on reasonable notice, normally satisfied by [SOC 2 report or questionnaire] once available.

## 4. Sub-processors

The customer gives general authorisation for the sub-processors in the register (SUBPROCESSORS_DRAFT.md). The processor gives [30] days notice of additions and the customer may object on reasonable data protection grounds.

## 5. International transfers

Where personal data is transferred outside the EEA or UK to a country without an adequacy decision, the parties rely on the standard contractual clauses [module 2 or 3] and the transfer impact assessment [to be completed].

## 6. Customer responsibilities

The customer is responsible for a lawful basis, for posting signage and obtaining consent where required, for not pointing cameras at areas where recording is unlawful (masks are provided), and for the accuracy of the recipients it configures.

## 7. Retention

Footage and event data are kept for the periods the customer sets within its plan limits, then deleted by automated jobs. A legal hold requested by the customer or required by law suspends deletion for the held organisation.

## 8. Data subject requests

The processor forwards requests it receives to the customer and does not respond itself unless instructed.

## 9. Return and deletion

On request the customer can export its data (ZIP, section 4 of COMPLIANCE.md). On termination or on a deletion request the processor deletes the organisation's data after a grace period of [14] days, issues a deletion receipt, and keeps only an audit tombstone with no personal data. Backups age out within [35] days.

## 10. Liability and governing law

[To be agreed.]
