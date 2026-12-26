# Stripe billing alerts in Slack

Obstracts shipped this pattern in December 2026. Use it as a starting point for other products and verify each product's Stripe account, team model, Slack channel, and deployment topology. [Obstracts implementation](https://github.com/muchdogesec/obstracts_web_be/pull/1129) · [Backend-only deployment](https://github.com/muchdogesec/obstracts_web_deploy/pull/318)

## Alert content and event handling

- Match Stripe's customer ID to one product team before sending. Show the team name, team owner's user email, billing contact, product plan and recurring rate, and trial status and end date when available.
- Use the Stripe invoice's `amount_paid` and currency for actual payment. Show the recurring rate separately. Use a **Subscription renewal paid** alert for recurring charges and verify a renewal where the invoice amount differs from the plan rate.
- Cover subscription starts, plan changes, scheduled and effective cancellation, upcoming trial endings, paid conversions, failed trial conversions, and failed renewals. Handle trial expiry without a payment method where the product's Stripe settings permit it. Preserve the known trial boundary when queueing invoice events so a later subscription update cannot reclassify an earlier invoice.
- Use the existing signed Stripe webhook. Review the actual event list and API version. Obstracts handles `customer.subscription.created`, `updated`, `deleted`, `paused`, and `trial_will_end`, plus `invoice.paid` and `invoice.payment_failed`.
- Queue alerts durably, deduplicate Stripe events, retry delivery with backoff, and keep credentials and customer payloads out of logs. Incoming Slack webhooks can repeat a post after an ambiguous timeout.

## Rollout and cutover

1. Verify the AI Codex browser profile and the signed-in Slack and Stripe accounts. Use a webhook scoped to the product's sales channel. Store its credential in the production vault and inject it through the approved deployment environment.
2. Verify the signed webhook, team matching, failed signature handling, and message contents in isolated tests. Send clearly labelled synthetic trial-ending, failed-conversion, and paid-renewal alerts to the real Slack channel. Verify both email fields, the end date, the failed amount and balance, and the actual renewal payment.
3. Release the tested backend image and apply its migration. Check that the web backend, worker, and scheduler loaded the webhook. Prefer a backend-only deployment where the topology supports it so Core jobs can continue. Verify the previous release can be restored if the backend fails readiness.
4. Confirm the product's production Stripe destination remains active and receives the required billing events. After the replacement passes verification, disable only the old Stripe-to-Slack destination and its matching Slack legacy configuration. Record both disabled states and leave rollback available by re-enabling the matched configuration and destination.
