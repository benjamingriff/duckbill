-- Open pots as they stand now, with their goal where one is set. Savings pots
-- (Monzo's interest-paying ones) have a type other than default. The bills pot
-- is the one bills have been paid from. History is in gold_daily_pot_balance.

select
    pot_id,
    account_id,
    pot_name,
    pot_type,
    coalesce(pot_type, 'default') <> 'default' as is_savings,
    pot_id in (
        select bills_pot_id from {{ ref('silver_transactions') }} where bills_pot_id is not null
    )                                          as is_bills_pot,
    balance_pence,
    goal_pence
from {{ ref('silver_pots') }}
where not is_deleted
order by balance_pence desc
