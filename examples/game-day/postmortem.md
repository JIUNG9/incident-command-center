# Postmortem: checkout 5xx above 20% for 5m (payments-db failover)

> Blameless. Describe what the system and the process allowed, not who made a mistake. Names appear only as roles in the timeline.

- Incident: `gameday-0001`
- Service: checkout, severity critical
- Status: example filled from a game-day exercise; every time and number is illustrative

## Summary
The payments-db writer failed over. Checkout kept connecting to the old writer endpoint and returned 503 on `/pay` for 18 minutes. It recovered after the on-call engineer pointed checkout at the new writer.

## Impact
Customers could not pay for 18 minutes (12:40 to 12:58). The error rate peaked above 20% for 5 minutes or more, which is the alert threshold. Lost orders: not measured in this exercise.

## Timeline
- 12:40 · on-call engineer · took the incident, state `open` to `active`
- 12:41 · on-call engineer · confirmed checkout returns 503 and payments-db connections time out
- 12:44 · database engineer · reported that a failover had started and the writer endpoint was moving
- 12:52 · on-call engineer · pointed checkout at the new writer, error rate started to fall
- 12:58 · on-call engineer · set the state to `resolved`

## Root cause
- Checkout resolved the payments-db writer address once at startup and did not re-resolve it after the failover. Evidence: connections timed out until checkout was pointed at the new writer by hand.

## Contributing factors
- The alert fires after 5 minutes above the threshold, so the first 5 minutes had no page.
- The runbook linked from the alert has no step for a database failover.
- 8 minutes passed between the failover report (12:44) and the fix (12:52) because nobody owned the checkout side of the failover.

## What went well
- The alert opened one incident, and the repeated alert did not open a second one.
- The state machine refused an illegal move from `active` back to `open` and from `resolved` back to `active`, so the timeline stayed consistent.

## Action items
- [x] On-call engineer: point checkout at the new writer endpoint (done 12:52)
- [ ] Checkout owner: re-resolve the writer address on connection failure, due in 2 weeks
- [ ] Database owner: add a failover step to the payments-db runbook, due in 1 week
- [ ] Platform owner: ask the database team to announce failovers in the incident channel, due in 2 weeks

## Lessons
- A failover that the database side handles still needs a named owner on the client side.
- The drafter's candidate cause (70%) matched the final root cause, and the engineer still had to check it against the connection timeouts.
