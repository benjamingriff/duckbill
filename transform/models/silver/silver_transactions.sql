-- One row per transaction: the most recent observation, typed and flagged.
--
-- Transactions come from every ledger the sync reads: current accounts, the
-- Flex credit account, and each pot's own ledger (card payments made from the
-- pot, its interest, and its side of every transfer). Silver keeps every row
-- of every ledger; gold shows one row per movement of money.
--
-- "Spending" follows Monzo's own include_in_spending flag where present (it
-- already excludes salary, top-ups and transfers you've marked as excluded),
-- and never counts declines, moves between the account and its pots, pot
-- interest, or moves between two ledgers we hold (a Flex repayment). Refunds
-- count as negative spending. Without the flag, outgoing payments and money
-- back from a merchant (refunds) count; other incoming money, interest
-- included, is income.
--
-- Monzo describes a pot transfer by the pot's id, so rows that name a pot
-- take the pot's latest name from silver_pot_names instead, or "Unknown pot"
-- for a pot never seen in a pots fetch. Their payee is the pot itself.

with latest as (
    select *
    from {{ ref('silver_transaction_versions') }}
    qualify row_number() over (
        partition by transaction_id
        order by fetched_at desc, coalesce(updated_at, created_at) desc
    ) = 1
),

-- Each pot's ledger, as named by the account's side of a transfer, and the
-- account the pot belongs to.
pot_ledgers as (
    select
        pot_account_id         as account_id,
        any_value(pot_id)      as ledger_pot_id,
        any_value(account_id)  as home_account_id
    from {{ ref('silver_transaction_versions') }}
    -- The pot's own side of a transfer names its ledger too; only the
    -- account's side says whose pot it is.
    where pot_account_id is not null and pot_id is not null and account_id <> pot_account_id
    group by 1
),

flagged as (
    select
        l.*,
        {{ to_local('l.created_at') }}                       as created_at_local,
        l.decline_reason is not null                         as is_declined,
        -- Interest names its pot too, but isn't a transfer.
        coalesce(l.scheme = 'uk_retail_pot' or l.pot_id is not null, false)
            and l.scheme is distinct from 'pot-savings'      as is_pot_transfer,
        l.scheme is not distinct from 'pot-savings'          as is_interest,
        p.pot_name,
        coalesce(p.is_deleted, false)                        as pot_is_closed,
        pl.ledger_pot_id,
        coalesce(pl.home_account_id, l.account_id)           as home_account_id,
        -- Which side of a move between two ledgers gold shows: the current
        -- account's, then Flex's, then a pot's.
        case
            when pl.ledger_pot_id is not null then 3
            when a.account_type = 'uk_monzo_flex' then 2
            else 1
        end                                                  as ledger_rank,
        -- Both sides of the move are on ledgers we hold.
        l.ledger_insertion_id is not null
            and min(l.account_id) over same_move <> max(l.account_id) over same_move
                                                             as is_internal_transfer
    from latest as l
    left join {{ ref('silver_pot_names') }} as p on p.pot_id = l.pot_id
    left join pot_ledgers as pl on pl.account_id = l.account_id
    left join {{ ref('silver_accounts') }} as a on a.account_id = l.account_id
    window same_move as (partition by l.ledger_insertion_id)
),

legs as (
    select
        *,
        row_number() over (
            partition by case when is_internal_transfer then ledger_insertion_id else transaction_id end
            order by is_declined, ledger_rank, transaction_id
        ) = 1                                                as is_primary_leg,
        not is_declined
            and not is_pot_transfer
            and not is_interest
            and not is_internal_transfer
            and coalesce(
                include_in_spending,
                not is_load and (amount_pence < 0 or merchant_id is not null)
            )                                                as counts_as_spending
    from flagged
)

select
    transaction_id,
    account_id,
    created_at,
    created_at_local,
    cast(created_at_local as date)                           as transaction_date,
    cast(date_trunc('month', created_at_local) as date)      as transaction_month,
    settled_at,
    updated_at,
    amount_pence,
    currency,
    local_amount_minor,
    local_currency,
    description,
    monzo_category,
    scheme,
    merchant_id,
    merchant_group_id,
    merchant_name,
    merchant_emoji,
    merchant_logo,
    merchant_online,
    merchant_city,
    merchant_country,
    counterparty_name,
    notes,
    pot_id,
    pot_name,
    pot_is_closed,
    bills_pot_id,
    subscription_id,
    direct_debit_mandate_id,
    standing_order_series_id,
    trip_id,
    mcc,
    bill_splitting_id,
    tab_id,
    is_to_self,
    decline_reason,
    is_load,
    include_in_spending,
    is_declined,
    is_pot_transfer,
    is_interest,
    -- The pot whose own ledger this row is on; null for an account's rows.
    ledger_pot_id,
    -- The account this row's ledger belongs to: its own, or a pot's account.
    home_account_id,
    ledger_insertion_id,
    is_internal_transfer,
    -- One row per movement of money: false only for the second side of an
    -- internal transfer. Gold keeps the primary legs.
    is_primary_leg,
    settled_at is null and not is_declined                   as is_pending,
    coalesce(pot_id, merchant_group_id, merchant_id, counterparty_name, description)
                                                             as payee_key,
    case
        when is_pot_transfer or pot_id is not null
        then coalesce(nullif(pot_name, ''), 'Unknown pot')
        else coalesce(merchant_name, counterparty_name, description)
    end                                                      as payee_name,
    counts_as_spending,
    case when counts_as_spending then -amount_pence else 0 end as spend_pence,
    case
        when not is_declined and not is_pot_transfer and not is_load
            and not is_internal_transfer and not counts_as_spending and amount_pence > 0
        then amount_pence else 0
    end                                                      as income_pence,
    -- The pot this row moves money into or out of, and by how much: a
    -- transfer seen from the account's side, or anything on a pot's own
    -- ledger except its side of a transfer we already see from the account.
    case
        when is_declined then null
        when ledger_pot_id is null and is_pot_transfer then pot_id
        when ledger_pot_id is not null and not (is_pot_transfer and is_internal_transfer)
        then ledger_pot_id
    end                                                      as moved_pot_id,
    case
        when is_declined then 0
        when ledger_pot_id is null and is_pot_transfer then -amount_pence
        when ledger_pot_id is not null and not (is_pot_transfer and is_internal_transfer)
        then amount_pence
        else 0
    end                                                      as pot_change_pence,
    fetched_at                                               as last_seen_at,
    raw_json
from legs
