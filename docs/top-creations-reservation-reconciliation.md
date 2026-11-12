# Top creations: reconcile an uncertain Discord delivery

The reservation table prevents a retry from sending a duplicate when Discord's
response or a database write is lost. A `reserved` row is not evidence that a
message was delivered or that it was not. Do not automatically release it.
An unresolved key is logged as an error and recorded in run metadata under
`unresolved_reservation_keys`; the run result also reports its count and keys.
Other candidates continue, and a subsequent scan can encounter the key again.

1. Stop all top-creations publishers, including older deployed versions, while
   investigating and changing the ledger. Identify the environment and
   `duplicate_key` from the error or run metadata. Query
   `live_top_creation_reservations` for that exact pair; retain its run ID,
   channel ID, creation time, and any recorded `discord_message_ids`.
2. Check `live_top_creation_posts` for the same environment and key. A `posted`
   row with valid Discord IDs normally makes a retry skip the candidate. Verify
   those IDs in the destination channel; a stale reservation can remain as an
   audit record. Do not delete or overwrite a posted row to force a retry.
3. Inspect the destination channel around the reservation time, including each
   recorded message ID and any following chunks. Compare the source message
   permalink and media/content against the candidate. An ID may be absent from
   the reservation even if Discord accepted the send before a timeout. Check
   whether all chunks arrived; do not infer absence solely from missing IDs.
4. If delivery is complete but no posted row exists, reconstruct and verify the
   corresponding `live_top_creation_posts` record with the actual ordered
   Discord IDs, source fields, environment and run ID, using an authorized
   database operator. Preserve the reservation. If delivery is partial or its
   outcome cannot be established, leave the reservation in place and resolve
   manually; do not resend automatically.
5. Release a reservation only after an operator has positively established that
   no chunk was delivered. Record the evidence and exact key, then delete only
   that reservation and allow a future sweep to retry. If the source is no
   longer in the scan window, arrange an explicit reviewed replay. Restart the
   publisher and check the next run and Discord for a single delivery.

Apply `scripts/sql/20261113_top_creation_reservations.sql` before deploying the
reservation-aware publisher. Verify the unique key, RLS, service-role access,
and denied anon/authenticated access; stop old publishers before cutover.
