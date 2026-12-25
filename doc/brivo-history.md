# Brivo history in CarScan

**Planning only.** The current release reads plates and refreshes the current
roster. This proposal adds a long-lived DynamoDB archive and a vehicle History
view to the same application. No archive table or importer ships in this release.

## What a driver lookup means

After a scan or manual lookup, open History for a plate and optional issuing
state. Default to the last 30 days and offer the last six calendar months.
Show newest first, with local date and time, organization, site, entrance,
credential holder, outcome and source. Default to granted entrances. Offer
denied attempts separately. Keep this separate from a user's scan history.

An access grant proves use of a credential. Label the row **Associated access**
unless a sensor identified the vehicle. Show direct observations separately
and distinguish a parking gate from a building entrance. Never count a denial
as an entrance. If several plates share a user, show the ambiguity. If the
state is unknown, show separate candidates for duplicate plate numbers.

## One table and three query indexes

Use an on-demand DynamoDB table in the CarScan stack. Scope every identity
by stable Brivo account ID and retain CALA or BasisTech as a display label.
Use a unique base key for each source event, `ORG#account#EVENT#eventId`
with sort key `SOURCE`. Store source time, ingestion time, typed event data,
source identifiers, and the original payload. Keep immutable versions of
users, devices, credentials, sites, groups and other available record types
under their own organization, type and source ID. Preserve deletions as
tombstones. Inventory accessible feeds and document any gaps per account.

Use exactly three sparse global secondary indexes. All share a sortable key
starting with a fixed-width UTC timestamp, followed by event ID and a unique
link ID for ties. Project only the fields needed to render and retrieve a row.

| Index | Partition key | What it answers |
| --- | --- | --- |
| Time | `ORG#account#MONTH#YYYY-MM` | What happened during a period? |
| User | `ORG#account#USER#userId` | Which events belong to this credential holder? |
| License plate | `ORG#account#PLATE#normalizedNumber` | Which events are associated with this plate? |

The source event participates in Time and, when identified, User. Write a
separate link item under the event for each applicable plate and state.
Only link items participate in License plate. This supports several vehicles
per user without duplicating events in the other indexes. Uppercase numbers,
remove spaces and hyphens, preserve leading zeros, and retain the original
number and state. Check state when returning results. Keep direct sensor
evidence distinct from inferred links and deduplicate by account and event ID.

Use bounded DynamoDB Query operations. Intersect the half-open UTC time range
with each relevant month for Time. Merge newest-first across authorized
organizations, retaining a cursor per stream and any unread rows. Recheck
authorization on every page. Expect brief index lag after sync. Fetch source
details by base key only when authorized. No table scans for interactive use.

## Historical accuracy and ingestion

1. Confirm account IDs, API scopes, retention windows, time zones and entrance
   device IDs. Record whether CALA and BasisTech share an account. Keep
   separate cursors for each account and feed even if credentials are shared.
2. Begin incremental capture and backfill the oldest available records first.
   Partition work into bounded windows that fit Lambda time limits. Pace API
   calls across the roster and archive jobs sharing each API key. Brivo
   reported a calls-per-second violation during roster testing. Verify the
   plan's actual rate and daily quota before backfill. Reserve capacity for
   ongoing sync and avoid parallel bursts. Honor Retry-After and back off
   with jitter on confirmed throttling. Investigate other 403s as possible
   authorization failures. A failed page must never advance the checkpoint.
3. Use stable source IDs and conditional writes. Make link generation
   repeatable and repair missing links on replay. Advance a checkpoint only
   after every page, source record and link in the window is durable. Overlap
   recent windows for late arrivals. Report gaps, counts, last success and lag.
4. Version plate assignments and credential ownership by effective interval.
   Resolve associations at event time. A current roster alone cannot establish
   historical ownership. Leave earlier periods unknown without dated evidence.
   Rebuild affected links after corrections and retain the prior evidence.
5. Keep archive records without TTL. Enable point-in-time recovery, test
   restores and track storage, backup and index write costs. Measure actual
   event volume and link fan-out before sizing the backfill.

## Access and rollout

Require the existing BasisTech login plus explicit server-side organization
and history permissions. Confirm who may search across both organizations
before exposing the tab. Audit searches and restrict raw payloads. Exclude
secrets and credential material from the searchable projections and logs.
Confirm the long-term retention policy with both organizations.

Test with DynamoDB Local through Make. Cover pagination, month boundaries,
daylight saving changes, reassignment, unknown states, multiple vehicles,
duplicate delivery, interrupted backfills and cross-organization denial.
Pilot a small time window per account. Compare event counts and sampled
histories with Brivo before extending the backfill. Verify that history
remains searchable during a Brivo outage and displays the last sync time.
