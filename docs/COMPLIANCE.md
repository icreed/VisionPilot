# Compliance and certification

**This document is not legal advice.** It is an engineering planning aid. Requirements vary by country, state and product details, and they change. Confirm each item with qualified counsel and an accredited test lab before launch.

Target customers are home users and small businesses. Enterprise requirements come later.

## Needed now vs later

| Area | Applies to | Now or later | Notes |
|---|---|---|---|
| FCC Part 15 (US) | Any product with a radio or digital logic sold in the US | Now, before selling hardware | Unintentional radiator testing (Subpart B). Using a pre-certified ESP32 module may avoid new intentional radiator testing if the module's grant conditions are followed (antenna, no modification). The finished product still needs Subpart B testing and a supplier declaration of conformity. |
| CE RED (EU) | Radio equipment (Wi-Fi, BLE) | Now, before selling in the EU | Radio Equipment Directive 2014/53/EU, including cybersecurity delegated acts (Articles 3.3 d, e, f), applicable to internet-connected radio equipment from August 2025. Needs technical file, DoC and, usually, test reports. |
| RoHS | Hardware | Now | Restricted substances in components and solder. Obtain declarations from suppliers. |
| WEEE | Hardware sold in the EU and some US states | Now for EU sales | Producer registration, take-back and the crossed-bin mark. |
| Battery rules | Only if the device contains a battery | Avoided by design (mains-adapter or low-voltage supply) | If added later: UN 38.3 transport, EU Battery Regulation, and marking. |
| UL / CE electrical safety for mains | Mains-switching hardware | **Avoided by design** | Our relay is dry contact and low voltage only. Mains loads use certified third-party plugs. We still need a safe low-voltage power supply (use a certified external adapter). |
| ESP32 module pre-certification | Hardware | Now | Use a module with FCC, IC, CE and other grants. Keep the grant's antenna and configuration conditions. Record the module's grant IDs in the technical file. |
| EU Cyber Resilience Act (CRA) | Products with digital elements sold in the EU | Prepare now, reporting duties from September 2026, main obligations from December 2027 | Secure by default, vulnerability handling, SBOM, security updates for the support period. Our signed OTA, SBOM and disclosure policy are designed with this in mind. |
| ETSI EN 303 645 | Consumer IoT baseline | Now, as design baseline | No universal default passwords, vulnerability disclosure, signed updates, secure storage, minimal data. Often used as evidence for RED and other schemes. |
| GDPR | Any processing of EU or UK residents' personal data, including video of people | Now | Lawful basis, privacy notice, data subject rights, DPA with customers, sub-processor list, breach notification within 72 hours, records of processing, DPIA for systematic monitoring. Export and deletion features exist for this. |
| CCPA / CPRA | California residents' data | Now when thresholds are met, plan from the start | Notice at collection, rights to know, delete, correct and opt out of sale or sharing. We do not sell data. |
| BIPA and biometrics | Illinois, Texas, Washington and similar | Now: do not do face recognition | Stance: no face recognition or biometric identifiers at launch. Person detection is not identification. Any future feature that creates biometric templates needs written consent flows, retention schedule and legal review first. |
| Recording consent and CCTV signage | Customers who record video or audio | Now, in product and docs | Laws differ by country and state. Audio recording often needs consent of all parties. Many places require signage and limit pointing cameras at neighbours or private areas. The product warns, provides privacy masking, and defaults audio off. The customer is responsible for lawful use, and the terms say so. |
| Phone or laptop used as a camera (`BROWSER_CAMERA`) | Anyone whose device camera or microphone feeds a source, and anyone in view | Now, before enabling `feature.browser_camera` | The person holding the device must know and agree that it streams and to what scope (who can view, how long it is kept). The app shows a persistent streaming banner with a Stop button for as long as the device publishes, and the browser shows its own camera indicator. Neither replaces consent. People in view are covered by the recording consent and signage row above. The audio track is not used. Recommend that customers get written consent from household members or staff who carry or are filmed by the device, and stop streaming on request. Counsel should confirm wording for each market. |
| ePrivacy, TCPA, 10DLC | SMS and voice messages | Now for SMS and voice | US A2P 10DLC brand and campaign registration, TCPA consent and opt-out handling (STOP), quiet hours. EU ePrivacy rules for electronic communications. Alerts to the account holder who asked for them are transactional, but keep consent records. |
| PCI DSS | Card payments | Now, scope minimized | All card data handled by a payment processor with hosted checkout. We never see card numbers, so we aim for SAQ A. Implementation: checkout and the customer portal are processor-hosted pages; the API only creates a session and redirects the browser to the returned URL. No card number, expiry, CVC or billing address is received, logged or stored (a test checks that no table has such a column). The webhook route accepts only signed events and keeps the event id, type, org id, outcome and a SHA-256 of the payload, not the payload. Serve the web app and API over TLS only, keep `BILLING_API_KEY` and `BILLING_WEBHOOK_SECRET` in a secret store, and never put a link to a payment page inside an iframe. SAQ A eligibility is the operator's to confirm with their processor. |
| Billing data | Paying customers | Now when `feature.billing` is on | Stored per org: plan key, subscription status, the processor's opaque customer and subscription ids, current period end, and webhook event metadata. These are personal data of the account holder only through the org link. Usage counters and model cost rows are operational data keyed by org, not by person. Delete them with the org; invoices and tax records held by the processor follow its retention and the customer's tax law. |
| Data processing agreements | Business customers | Now | Offer a standard DPA, a sub-processor list (cloud, email, SMS, payment, model providers) and standard contractual clauses for transfers. Payment sub-processor: the processor chosen through `BILLING_PROVIDER` (Stripe in the adapter shipped) receives the account holder's email and org id as checkout metadata. List it, its region and its DPA when `feature.billing` goes live. |
| Retention | All footage and logs | Now | Defaults are short and configurable per org and camera. The reaper enforces them. Legal-hold support exists for admins. Do not keep data longer than the stated period. |
| SOC 2 | Business and enterprise buyers | Later | Start collecting controls evidence early (access reviews, change management, logging). Audit when customers demand it. |
| ISO 27001 | Enterprise, international buyers | Later | After SOC 2 or alongside, if the market needs it. |
| HIPAA, GLBA and similar | Special sectors | Not targeted | Do not market for those uses until reviewed. |
| Alarm-monitoring licensing | Dispatching emergency services | Later, with the alarm integration | Rules differ by jurisdiction. Use a licensed monitoring partner and keep the platform as the sender of verified alerts. |

## Product behaviours that support compliance

- Per-org retention and deletion, tenant export, audit log of access.
- Privacy masking before storage and before model calls.
- Audio off by default.
- Browser camera sources show a persistent streaming indicator with a Stop button, require a secure context and a fresh single-use publish token for each session, and can be stopped from the cameras page.
- Admin access to footage only with logged impersonation.
- Model provider terms checked so customer data is not used for training.
- Vulnerability disclosure page and security contact.
- SBOM generated in CI for the platform and firmware.

## Data subject rights: export and deletion (GDPR and CCPA)

How the product answers a request. The organisation owner or an admin acts for the organisation; a request from a person filmed or notified by a customer goes to that customer, who is the controller. We are the processor for customer content and the controller for account and billing data.

| Right | GDPR | CCPA / CPRA | How it is met |
|---|---|---|---|
| Access and portability | Art. 15, 20 | Right to know | Tenant export (`feature.tenant_export`): a ZIP of events (JSON lines), configuration (organisation, users, cameras, zones, triggers, actions, devices, masks, API key and webhook metadata) and a media manifest with the media files up to a size cap. Link valid for minutes, package deleted after 7 days. The package is uploaded from a spooled file in chunks, not held in memory as one object. Scheduling deletion also needs an authenticator or recovery code when the owner has two-factor enrolled. |
| Erasure | Art. 17 | Right to delete | Tenant deletion (`feature.tenant_deletion`): owner confirms with slug and password, 14 day grace period (`DELETION_GRACE_DAYS`) in which it can be cancelled, then objects and rows are hard deleted, a receipt is emailed, and the audit log keeps one tombstone with an opaque org id. Individual user removal from the team list is separate. |
| Rectification | Art. 16 | Right to correct | Users edit their name and email in the account; org settings are editable by admins. |
| Restriction, objection | Art. 18, 21 | Opt out of sale or sharing | We do not sell or share data. Admins can pause a camera, disable a trigger or apply a privacy mask. |
| Retention limits | Art. 5(1)(e) | Retention notice | Per org and per camera retention bounded by plan (`feature.retention_settings`), enforced hourly for media and daily for events. |
| Legal hold | Art. 17(3)(e) | Exceptions | A platform admin can place a hold (reason recorded, audited). While active, neither retention nor deletion removes the organisation's data. Counsel decides when a hold applies and when to release it. |

What is deleted and what is not:

- Connector clips (`connector_clips`) are tenant data like event media: the export lists them in `clips_manifest.json` with their event link and includes the files within the media size budget, retention deletes them with the camera or org media retention (legal hold respected), and tenant deletion removes the objects before the rows and counts them in the receipt. ONVIF discovery results (`connector_discoveries`, addresses only) are in the config export, pruned after a day and removed on deletion.
- Deleted at the end of the grace period: every table row keyed by the organisation (users, cameras, triggers, events, media rows, devices, API keys, webhook endpoints and deliveries, usage, cost and plan state, masks, exports), the media objects and export packages, and every audit row of the organisation (they hold IP addresses and user agents).
- Kept: the deletion request row and its receipt (counts only, no personal data), and one audit tombstone (`tenant.deleted`, opaque org id, receipt id, no actor, IP or address).
- Not deleted by us: candidate frames under `_candidates/` that never became events (cleared by the one-day object lifecycle rule), backups and logs outside the database (age out on their own schedule, state this in the privacy notice), and invoices and tax records at the payment processor.
- Not yet covered: sub-processor copies (model providers, SMS, email logs) follow their own retention. List them in the sub-processor register below and confirm each deletes on its own schedule.

Response times: acknowledge a request within days and complete within one month (GDPR) or 45 days (CCPA). The export and deletion tools make this self-service for the organisation; counsel should confirm the handling of requests from people who are not account holders.

Feedback learning (`feature.feedback_thresholds`, `feature.fewshot_examples`): per-camera threshold offsets, their history and few-shot examples are derived data owned by the tenant. They are included in the export package (`cameraThresholds`, `cameraThresholdHistory`, `fewshotExamples`), removed by tenant deletion (all three tables carry `org_id`), and examples whose event was removed by retention are pruned daily. Examples are never read across organisations. They hold sanitised text and a frame key, no images and no identity data. A model suggestion still needs a person to confirm.

Privacy masking (`feature.privacy_masking`): ingest hides masked polygons before motion detection, storage and any model call. A masked camera records no clips. On-site connector cameras keep using the connector's own mask file.

## Draft legal documents

Drafts for counsel to review, not final text:

- [Data processing agreement draft](legal/DPA_DRAFT.md)
- [Sub-processor register draft](legal/SUBPROCESSORS_DRAFT.md)

## Account and two-factor data

Personal data held for accounts, with purpose and handling:

- Email address and name: identification and sign-in. Kept while the account exists. Invite rows keep the invitee address until the token is pruned (7 days after expiry).
- Password: bcrypt hash only.
- Two-factor: the TOTP secret is stored encrypted (AES-256-GCM, `CREDENTIAL_ENCRYPTION_KEY`) and never returned after enrolment. Recovery codes are stored as SHA-256 hashes. Both are deleted when 2FA is disabled and cascade-deleted with the user.
- Account tokens (invite, reset, verification): stored as hashes only, single use, pruned by a daily sweep a week after expiry. They contain no personal data beyond the invite address.
- Audit entries for invites, resets, verification and 2FA changes record the actor, target user id and IP. Invite audit entries include the invitee address. Tenant deletion must remove or tombstone these (see P5-22).
- Refresh tokens record IP and user agent, and are revoked on password reset and on disabling 2FA.
- Data subject export and deletion must include `users.email_verified_at`, `users.totp_enabled_at` and the invite rows for the org. The TOTP secret and recovery hashes are excluded from export (secrets) and deleted with the account.

## Product behaviours status (P5-30)

| Behaviour | State |
|---|---|
| Audio off by default | The product captures no audio: ingest maps video only (`-an`), the browser camera audio track is unused, `GET /api/compliance/status` reports `audioEnabled: false`. There is no audio setting to turn on. |
| Recording consent and signage warnings | Warning in the camera wizard and on Data and privacy (`feature.consent_notices`, default on) with suggested sign text; admins can record an acknowledgement (audit row `compliance.consent_acknowledged`). Wording needs counsel review per market. |
| No face recognition | Stated in the product (`faceRecognition: false`), on the public `/security` page and in this document. Nothing in the code extracts or stores face templates. |
| Vulnerability disclosure | Public page `/security` and `/.well-known/security.txt`. The mailbox, domain and expiry date in both are placeholders and must be replaced before launch. |
| DPA and sub-processor list | Drafts in `docs/legal/`. |
| Hardware checklist | Below. Items are tracked here and need an owner and counsel sign-off. |

## Before first hardware sale checklist

Status column: open until a named owner signs it off. Counsel review is required for the items marked (counsel).

1. Select a pre-certified ESP32 module and keep its grant documents.
2. Complete FCC Subpart B and CE RED testing for the finished product with an accredited lab.
3. RoHS declarations, WEEE registration, labelling and safety markings.
4. Low-voltage rating and installation warnings on the label and in the manual.
5. EN 303 645 gap review and a CRA readiness plan.
6. Terms, privacy notice, DPA, retention defaults and consent text reviewed by counsel.
7. Consent text for the person holding a phone used as a browser camera, and the in-app indicator wording, reviewed by counsel.
8. SMS and voice registration finished before enabling those channels in production.
9. Replace the placeholder contact, domain and expiry in `security.txt` and the `/security` page, and monitor the mailbox (counsel to confirm the safe harbour wording).
10. Review the DPA and sub-processor drafts, publish the final versions, and keep the register current (counsel).
11. Confirm the recording and signage notices and the privacy notice cover export, deletion, retention defaults and the audit and backup retention described above (counsel).
12. Decide the legal hold procedure: who may request one, who approves it, and how release is recorded (counsel).
13. Run the export and deletion flows end to end on staging with a real object store and Postgres (docs/VERIFICATION.md).

## Device signing keys and firmware releases

- Device signing keys (CRA, secure by default): Ed25519 seeds and pushed keys are stored AES-GCM encrypted on the device row, are excluded from tenant exports (the export drops columns marked `encrypted`), are wiped on revoke and are deleted with the device on tenant deletion. Firmware releases are platform data with no personal data and are not part of a tenant export. The signed manifest, anti-rollback counter and rollback-as-new-release rule support the security update obligations of the CRA; a vulnerability response process and an SBOM for the firmware are still to write.

Reviewed by counsel: not yet. Record the reviewer, date and open points here when done.

Natural-language drafts and embeddings (`feature.nl_triggers`, `feature.semantic_search`): drafts (`nlDrafts`) and embeddings (`eventEmbeddings`) are tenant data. Both are in the export package and are removed by tenant deletion (both tables carry `org_id`). Embeddings are removed with their event by the retention cascade, orphans are pruned daily, and an admin can wipe the index at any time. Embeddings come from sanitised text, not images. No biometric or identity data is embedded. A model's draft is never active until a person confirms it.

Evaluation sets and custom detectors (`feature.eval_harness`, `feature.custom_detectors`): sets, items, runs, detectors and their examples (`evalSets`, `evalItems`, `evalRuns`, `customDetectors`, `detectorExamples`) are tenant data. They are in the export package and are removed by tenant deletion (all five tables carry `org_id`). They hold sanitised text descriptions only, with no images, faces or biometric templates, and identity or biometric detectors are refused. Stored runs are deleted after `EVAL_RUN_RETENTION_DAYS` (default 180) by the daily few-shot prune, except for organisations under legal hold and runs that are the current evidence for a published detector. Sets, items and detectors are kept until an admin deletes them.

AI controls (`/api/admin/ai/orgs/*`): the per-org disable switch and spend cap are organization settings (`ai_disabled`, `ai_spend_cap_micros`), not personal data, and every change is audited with the actor and reason. Disabling AI stops new embeddings and model calls but does not delete derived data. Use the deletion flow or the search index wipe for that.

Incidents and alarm-monitoring forwarding (`feature.incidents`, `feature.alarm_monitoring`): incidents and their event links (`incidents`, `incidentEvents`), receivers (`monitoringIntegrations`) and forward records (`monitoringForwards`) are tenant data. They are in the export package and are removed by tenant deletion (all four tables carry `org_id`). The receiver signing secret is sealed, never returned after creation and excluded from the export. A summary is a model suggestion that a person accepts or rejects, and the deciding user is recorded. Closed incidents are pruned after `INCIDENT_RETENTION_DAYS` (730) and forward records after `ALARM_FORWARD_RETENTION_DAYS` (365), both skipped for organisations under legal hold. Deleting a receiver deletes its forward records. Forwards carry no media and no recipient data.

**Alarm-monitoring status.** VisionPilot is not a licensed monitoring center, does not verify alarms on a customer's behalf and does not dispatch emergency services. It forwards only an alert that a person at the customer already verified, after an explicit confirm, to a third party that holds the licence. **Legal review of this integration has not happened.** Open points for counsel: whether passing a customer-verified alert is a regulated activity in each target jurisdiction, false alarm and verified response rules (some jurisdictions require two-call verification or permits), liability and indemnity wording with the monitoring partner, retention of forward records, and customer-facing wording. Keep the feature off for any organisation until a contract with a licensed partner and that review are in place. Record the reviewer, date and conclusions under "Reviewed by counsel" above.
