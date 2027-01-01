# Stripe billing alerts in Slack

Obstracts shipped this pattern in December 2026. Use it as a starting point for other products and verify each product's Stripe account, team model, Slack channel, and deployment topology. [Obstracts implementation](https://github.com/muchdogesec/obstracts_web_be/pull/1129) · [Backend-only deployment](https://github.com/muchdogesec/obstracts_web_deploy/pull/318)

## Alert content and event handling

- Match Stripe's customer ID to one product team before sending. Show the team name, team owner's user email, billing contact, product plan and recurring rate, and trial status and end date when available.
- Use the Stripe invoice's `amount_paid` and currency for actual payment. Show the recurring rate separately. Use a **Subscription renewal paid** alert for recurring charges and verify a renewal where the invoice amount differs from the plan rate.
- Sales receives only trial starts, actual trial ends, paid plan starts, paid plan renewals and effective downgrades from paid to Free. Use “Paid plan downgraded to Free” when cancellation takes effect. A trial that converts directly to an active paid plan produces one combined alert. Classify a renewal by the recurring plan price, even when a discount reduces the invoice to zero.
- Send verified Free plan renewals only to the product’s upsell channel. Never fall back to sales when upsell delivery fails. Keep new Free subscriptions, upcoming trial reminders, scheduled cancellations, payment failures, ordinary plan edits and unclassified invoices out of both channels.
- Use the existing signed Stripe webhook. Review the actual event list and API version. Preserve the trial boundary when queueing invoices so a later update cannot reclassify a conversion as a renewal.
- Queue alerts durably, deduplicate Stripe events, retry delivery with backoff, and keep credentials and customer payloads out of logs. Incoming Slack webhooks can repeat a post after an ambiguous timeout.

## Rollout and cutover

1. Verify the AI Codex browser profile and the signed-in Slack and Stripe accounts. Use separate webhooks scoped to the product’s sales and upsell channels. Store its credential in the production vault and inject it through the approved deployment environment.
2. Verify the signed webhook, team matching, failed signature handling and alert content. Verify the five sales events and a Free renewal in isolated tests. Check that the conversion invoice does not repeat the subscription alert. Verify that a Free renewal goes only to upsell, a fully discounted paid renewal goes only to sales, and an unverified Free invoice goes to neither channel.
3. Release the tested backend image and apply its migration. Check that the web backend, worker, and scheduler loaded the webhook. Prefer a backend-only deployment where the topology supports it so Core jobs can continue. Verify the previous release can be restored if the backend fails readiness.
4. Confirm the product's production Stripe destination remains active and receives the required billing events. After the replacement passes verification, disable only the old Stripe-to-Slack destination and its matching Slack legacy configuration. Record both disabled states and leave rollback available by re-enabling the matched configuration and destination.
