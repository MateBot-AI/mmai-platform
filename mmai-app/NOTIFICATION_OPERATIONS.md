# Notification delivery controls

This increment implements fixed HomeBot submission copies and consumption of the existing internal attention outbox. It adds no customer match messages, new alert event kinds or public-release authority.

## Configuration

- Mail and alerts remain off by default. Existing sender configuration, TEST-recipient restrictions and Microsoft 365 authorisation still apply; do not enable real sending until separately authorised.
- `MMAI_NOTIFICATIONS=1` enables independent dispatch when a queue's existing mail/alert mode is enabled. If omitted, it inherits `MMAI_SCHEDULER` (default `1`); therefore explicitly set notifications to `1` if matching scheduling is disabled but authorised notifications should run.
- Restart the process after configuration changes. One worker per enabled queue checks once per second, consuming at most 25 due rows per pass. A slow queue does not block other notification queues or the matching loop. This is not a guaranteed one-second inbox-delivery SLA.
- Immediate customer-receipt kicks remain as well as periodic retry/restart recovery. Atomic claims prevent two consumers from sending the same queued row concurrently.
- Enabling delivery never releases held historical rows. A missing original HomeBot answer snapshot is held rather than reconstructed from staff-edited answers.

## Delivery states and review

- `queued` means waiting; `dryrun` means no message was sent. `sent` means provider acceptance, not receipt in an inbox.
- A process interruption during sending, a Microsoft Graph response with unknown acceptance (`GraphAmbiguous`), or a failure to save acknowledgement after provider acceptance leaves `sending` for investigation. All three queues use this conservative Graph policy. Do not reset it blindly to queued: check provider records first.
- Definite transient rejections retain bounded retries. SMTP/OS failures retain the existing retry semantics; not every SMTP disconnect reveals whether a provider accepted a message. Exactly-once delivery is not guaranteed.
- HomeBot operations: `python -m server.homebot_receipts status` shows counts and IDs requiring review without customer addresses or answer bodies. MateBot exposes receipt status on the staff record; internal alerts retain `python -m server.alerts status`.
- Deletion, TEST clearing and retention purge remove HomeBot snapshots with their enquiry. A deletion after the final pre-send existence check cannot recall an already in-flight message.

## HubSpot contact sync (Google Ads tracking)

Off by default. When switched on, an enquiry that arrived from a Google ad is written to the HubSpot contact with the same email, so the Google Ads manager can see which click, campaign, ad group and keyword produced it. It sends no message to the customer, changes nothing a customer sees and never touches a lifecycle property. The code is `server/hubspot.py`; it is a fourth notification queue (`hubspot_sync`) run by the same worker, with the same outbox conventions as the email queues.

### Rules (the Google Ads manager's; enforced in code and covered by `tests/test_hubspot_sync.py`)

- Four contact properties, by their internal names: the click id (`gclid`) goes to `hs_google_click_id`, `utm_keyword` to `search_term`, `utm_campaign` to `campaign` and `utm_ad_group` to `ad_group`. `gbraid` and `wbraid` are not sent. A contact that has to be created also gets `email` and, when present, `firstname`, `lastname` and `phone`. Nothing else can leave the application: the request body is checked against an allow-list before it is built.
- Each value is sent exactly as stored: no case change and no trimming here (`server/tracking.py` already cleaned it when the enquiry was saved).
- A property is sent only when it has a value. An empty or null value is never sent, so a value already in HubSpot is never cleared.
- The contact is found by its email (lower-cased), so an existing contact is updated and never duplicated. If more than one contact has the email, the first one HubSpot returns is updated and the sync row's note says so.
- `lifecyclestage` and any lifecycle or lead-status property are never sent. ALM's HubSpot workflows set those, and Google Ads counts those changes.
- Only an enquiry with a valid email and at least one of `gclid`, `utm_campaign`, `utm_ad_group` or `utm_keyword` is queued, on MateBot or HomeBot. An enquiry without ad tracking is never sent, because that would start ALM's workflows for every enquiry. TEST enquiries are not queued at all unless `MMAI_HUBSPOT_SYNC_TEST=1`.

### Configuration

- `MMAI_HUBSPOT=1` turns it on (default `0`; while it is `0` the application makes no HubSpot call at all). `HUBSPOT_ACCESS_TOKEN` is a secret entered in the host's settings: it is read when a request is made and is never written to the repository, a log, an error message or the database. `MMAI_HUBSPOT_SYNC_TEST` (default `0`) is for the controlled live test below. All three are declared in `.do/app.yaml`, the token without a value.
- Create a HubSpot private app with exactly two scopes: `crm.objects.contacts.read` (find the contact by email) and `crm.objects.contacts.write` (update or create it). Give it no other scope.
- The worker also needs notifications running (`MMAI_NOTIFICATIONS=1`, or `MMAI_SCHEDULER` left on). Restart the process after changing configuration. With the switch on and no usable token nothing is sent and rows wait as `queued`; `python -m server.hubspot status` names the problem.
- Enabling never back-fills. An enquiry saved while the switch was off is recorded as `held` and is not sent later, so switching HubSpot on cannot send old enquiries to it. Do not re-queue held rows unless the Google Ads manager asks for those contacts.
- Do not enable it, or enter the token, until separately authorised. The public Privacy Policy now mentions HubSpot and Google Ads (wording approved by the client on 2 December 2026); that wording must be deployed before enabling.

### Requests (HTTPS to `api.hubapi.com` only; redirects are refused)

- Search: `POST /crm/v3/objects/contacts/search`, body keys `filterGroups` (one filter: `email` `EQ` the lower-cased address), `properties` (`["email"]`) and `limit` (`2`).
- Contact found: `PATCH /crm/v3/objects/contacts/{id}`, body key `properties` holding only the non-empty tracking properties.
- Contact not found: `POST /crm/v3/objects/contacts`, body key `properties` holding `email`, `firstname`, `lastname` and `phone` when present, and the non-empty tracking properties. A 409 (the contact appeared meanwhile) is answered by searching again and updating that contact.

### States, retries and review

- `queued` is waiting; `sending` is claimed by the worker; `sent` means HubSpot accepted it (the contact id and `created` or `updated` are recorded); `failed` needs a person; `held` was deliberately not sent (switch off, or TEST data while the test switch is off); `skipped` had nothing left to send (the enquiry was deleted, or no longer has ad tracking or a valid email).
- A 429, a 5xx, a network failure or a timeout is retried after 1, 5, 15, 60 and 240 minutes (a sensible `Retry-After` is honoured), at most five attempts, then `failed`. Any other 4xx fails at once and records the status code with HubSpot's short error category, never a response body. A 401 or 403 (a token or scope problem) also pauses the HubSpot worker for 15 minutes, so one bad token cannot fail the whole queue.
- A retry is safe even after a timeout that came after a create was sent. Every attempt starts with the email search, so it finds a contact the earlier attempt created and only updates it, and HubSpot itself refuses a second contact with the same email. This is why, unlike a customer email, an attempt whose outcome is unknown is retried and not parked in `sending`. A row left in `sending` by a restart is re-queued after ten minutes for the same reason. Residual limit: HubSpot's search index can lag a few seconds behind a create, which surfaces as the 409 path above and is retried.
- Values are read from the enquiry when the sync runs, not when it was saved, so a staff correction made before then is what HubSpot receives.
- `python -m server.hubspot status` prints counts and the ids needing review, without emails, names, phone numbers, tracking values or the token. The staff record of an ad-tracked enquiry shows its sync state on the Google Ads tracking card.
- Deletion, TEST clearing and retention purge remove the sync row with the enquiry. A deletion after a request has been sent cannot recall what HubSpot already holds: remove the HubSpot contact there if it must go.

### Controlled live test (once, after authorisation)

1. Tell the Google Ads manager (Matt) before it runs, because it creates or updates a HubSpot contact. Use a throwaway address that ALM controls and a made-up click id, never a customer's details.
2. Run it while the site is in private testing (`MMAI_PILOT_GATE=1`), so the enquiry is a TEST enquiry that can be cleared afterwards. Set `MMAI_HUBSPOT=1` and `MMAI_HUBSPOT_SYNC_TEST=1`, enter the token and restart. While the test switch is on, any TEST enquiry with ad tracking and an email is sent, so keep the window short.
3. Open the public form with a made-up click id and campaign names in the address (for example `?gclid=TEST-click-id&utm_campaign=test-campaign&utm_ad_group=test-group&utm_keyword=test%20keyword`), submit one enquiry with the throwaway address, and watch `python -m server.hubspot status` or the staff record until it shows `sent`.
4. In HubSpot check the contact: the four properties hold the values exactly as sent, no lifecycle stage or lead status changed, and there is one contact for the address. Submit again with the same address and a different click id and check the same contact was updated and not duplicated.
5. Set `MMAI_HUBSPOT_SYNC_TEST` back to `0` and restart, delete the throwaway contact in HubSpot, and clear the TEST enquiries. If anything looks wrong, set `MMAI_HUBSPOT=0` and restart: no further call is made.

## Verification boundary

All development tests use synthetic records and blocked/captured transports. Live Microsoft 365 acceptance and inbox receipt, authorised operational recovery, and production release remain separate gates. The HubSpot tests mock the HTTP layer and block every network connection; the controlled live test above is likewise a separate gate.
