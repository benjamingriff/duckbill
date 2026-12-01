{{ config(severity='warn') }}

-- The pot version of assert_history_starts_from_zero: with the pot's whole
-- ledger held, its reconstructed balance before its first day is zero. A
-- non-zero value means pot history is missing, usually card payments or
-- interest from before the sync first read the pot's ledger (fix with
-- `duckbill login --full`), or a pot ledger the sync hasn't found yet.

with first_day as (
    select pot_id, min(day) as day
    from {{ ref('gold_daily_pot_balance') }}
    group by 1
),

moves as (
    select moved_pot_id as pot_id, transaction_date as day, sum(pot_change_pence) as net_pence
    from {{ ref('silver_transactions') }}
    where moved_pot_id is not null
    group by 1, 2
)

select
    b.pot_id,
    b.balance_pence - coalesce(m.net_pence, 0) as opening_balance_pence
from {{ ref('gold_daily_pot_balance') }} as b
join first_day using (pot_id, day)
left join moves as m using (pot_id, day)
where b.balance_pence - coalesce(m.net_pence, 0) != 0
