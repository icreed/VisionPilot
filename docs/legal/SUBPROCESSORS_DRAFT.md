# Sub-processor register (draft)

**Draft for counsel.** Fill the bracketed fields from the real contracts before publishing. Only list what is in use; each row is switched on by configuration, so a deployment that does not use a service does not send it data.

| Sub-processor | Purpose | Data sent | Region | Enabled by | Transfer mechanism | DPA |
|---|---|---|---|---|---|---|
| [Cloud host] | Application hosting, database | All customer data | [region] | Always | [SCCs or adequacy] | [link] |
| [Object storage, for example Cloudflare R2 or S3] | Frames, clips, export packages | Images and video, export ZIPs | [region] | Always (`S3_*`) | [SCCs or adequacy] | [link] |
| [Vision-language model provider] | Image analysis of candidate frames | Masked frames and the trigger prompt | [region] | `model_bindings` | [SCCs or adequacy] | [link]. Confirm no training on customer data and the retention period. |
| [Email provider or SMTP relay] | Account email, alerts, deletion receipts | Recipient address, message text, clip links | [region] | `EMAIL_BACKEND` | [SCCs or adequacy] | [link] |
| [SMS and voice provider] | SMS and voice alerts | Recipient phone number, short alert text | [region] | `feature.voice`, SMS actions | [SCCs or adequacy] | [link] |
| [Push service (web push gateways, FCM)] | Browser and mobile push | Push token, short alert text | [region] | `feature.push` | [SCCs or adequacy] | [link] |
| [Payment processor, for example Stripe] | Subscriptions | Account holder email, org id (as checkout metadata) | [region] | `feature.billing`, `BILLING_PROVIDER` | [SCCs or adequacy] | [link]. Card data is entered only on the processor's pages. |
| [Error and metrics monitoring, if used] | Operations | Request metadata, no media | [region] | [when added] | [SCCs or adequacy] | [link] |

Customer-supplied endpoints (webhook URLs, Home Assistant, Shelly) are the customer's own systems and not sub-processors.

Change process: announce additions [30] days ahead by email to the account owner and on the status page; keep the previous version of this list for [12] months.
