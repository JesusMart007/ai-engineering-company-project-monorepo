-- Read only. Amounts stay as text: a `::numeric` cast would let one malformed event abort the whole run,
-- while the validation step can reject and count it.
select id, event_id, timestamp, event_type,
       tags->>'office'       as office,
       tags->>'programme_id' as programme_id,
       tags->>'currency'     as currency,
       tags->>'quantity'     as quantity,
       tags->>'unit_cost'    as unit_cost,
       tags->>'total_cost'   as total_cost
from telemetry_events
where event_type = any(:event_types)
  and timestamp >= :first_moment and timestamp < :last_moment
  and date_trunc('week', timestamp at time zone 'UTC')::date = any(:weeks)
  and id <= :snapshot_max_id
order by id;
