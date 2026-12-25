-- Replaces, never adds (+=): loading the same week again leaves the same values.
insert into reporting.weekly_office_program_performance
  (office, programme_id, week_start, total_material_cost, kits_delivered_count,
   shortage_events_count, cost_variance_events_count, currency)
values (:office, :programme_id, :week_start, :total_material_cost, :kits_delivered_count,
        :shortage_events_count, :cost_variance_events_count, :currency)
on conflict (office, programme_id, week_start) do update set
  total_material_cost        = excluded.total_material_cost,
  kits_delivered_count       = excluded.kits_delivered_count,
  shortage_events_count      = excluded.shortage_events_count,
  cost_variance_events_count = excluded.cost_variance_events_count,
  currency                   = excluded.currency,
  computed_at                = now();
