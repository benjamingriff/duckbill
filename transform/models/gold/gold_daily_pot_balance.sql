-- End-of-day balance per open pot, reconstructed backwards from its latest
-- balance the same way gold_daily_balance does for accounts: balance(d) =
-- current balance - net of the pot's movements after d. Movements are every
-- row that changes the pot (silver's moved_pot_id): transfers seen from the
-- account's side, and the rest of the pot's own ledger: card payments made
-- from the pot, interest, and moves between pots. Before the pot ledger
-- history we hold starts (the sync only reaches back 90 days without a
-- `duckbill login --full`), card payments and interest are missing, so older
-- values of those pots read off.

with pots as (
    select
        pot_id,
        account_id,
        balance_pence,
        goal_pence,
        -- From the pot's creation, or from the start of the history we hold
        -- if that's later: before it, movements are missing, not zero. With
        -- no history at all, only today's balance is known.
        greatest(
            cast({{ to_local('created_at') }} as date),
            coalesce(
                (select min(transaction_date) from {{ ref('silver_transactions') }}),
                cast({{ to_local('now()') }} as date)
            )
        ) as created_on
    from {{ ref('silver_pots') }}
    where not is_deleted
),

movements as (
    select moved_pot_id as pot_id, transaction_date as day, pot_change_pence as net_pence
    from {{ ref('silver_transactions') }}
    where moved_pot_id is not null
),

daily as (
    select pot_id, day, sum(net_pence) as net_pence
    from movements
    group by 1, 2
),

spine as (
    select
        pot_id,
        cast(unnest(generate_series(
            cast(created_on as timestamp),
            cast(cast({{ to_local('now()') }} as date) as timestamp),
            interval 1 day
        )) as date) as day
    from pots
),

filled as (
    select s.pot_id, s.day, coalesce(d.net_pence, 0) as net_pence
    from spine as s
    left join daily as d using (pot_id, day)
)

select
    f.pot_id,
    p.account_id,
    f.day,
    p.balance_pence - coalesce(sum(f.net_pence) over after_day, 0) as balance_pence,
    p.goal_pence
from filled as f
join pots as p using (pot_id)
window after_day as (
    partition by f.pot_id order by f.day
    rows between 1 following and unbounded following
)
order by f.pot_id, f.day
