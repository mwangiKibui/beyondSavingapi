import asyncio
import logging

import asyncpg

from app.services.row_kind import ALLOCATION_KIND_SQL, CASH_SUB_LEDGER_SQL, DEBT_ACCOUNT_TYPES_SQL

logger = logging.getLogger(__name__)
SCAN_INTERVAL_SECONDS = 60


async def evaluate_plan_alerts(pool: asyncpg.Pool) -> None:
    # A sweep groups newly reached levels into one inbox item per plan. The
    # level update and inbox insert commit together, including on worker retries.
    await pool.execute(f"""
        WITH current_day AS (
            SELECT (now() AT TIME ZONE 'Africa/Nairobi')::date AS today
        ), active AS (
            SELECT p.id, p.user_id, p.name, p.currency, p.alert_category_ids,
                   CASE WHEN p.alert_level_templates <> '{{}}'::jsonb THEN p.alert_level_templates -> 'app'
                   WHEN p.alert_templates ? 'app' THEN jsonb_build_object(
                       COALESCE(p.alert_threshold, GREATEST(50, LEAST(99, round(u.near_threshold * 100))))::text,
                       p.alert_templates ->> 'app', '100', p.alert_templates ->> 'app', '101', p.alert_templates ->> 'app'
                   ) END AS app_templates,
                   (p.starts_at AT TIME ZONE 'Africa/Nairobi')::date AS first_day,
                   ((p.ends_at - interval '1 microsecond') AT TIME ZONE 'Africa/Nairobi')::date AS last_day,
                   d.today
            FROM money_plans p JOIN users u ON u.id = p.user_id CROSS JOIN current_day d
            WHERE p.status <> 'archived' AND cardinality(p.alert_category_ids) > 0
              AND d.today BETWEEN (p.starts_at AT TIME ZONE 'Africa/Nairobi')::date
                AND ((p.ends_at - interval '1 microsecond') AT TIME ZONE 'Africa/Nairobi')::date
        ), planned AS (
            SELECT p.id, e.category_id, SUM(e.amount) AS cap
            FROM active p JOIN money_plan_entries e ON e.plan_id = p.id
            WHERE e.kind = 'expense' AND e.entry_type = 'general' AND e.category_id = ANY(p.alert_category_ids)
            GROUP BY p.id, e.category_id
            HAVING SUM(e.amount) > 0
        ), actual AS (
            SELECT p.id, a.category_id,
                   SUM(CASE {ALLOCATION_KIND_SQL}
                       WHEN 'spending' THEN a.amount WHEN 'refund' THEN -a.amount ELSE 0 END) AS spent
            FROM active p JOIN accounts acc ON acc.user_id = p.user_id
            JOIN transactions t ON t.account_id = acc.id
            JOIN allocations a ON a.transaction_id = t.id AND a.currency = p.currency
            LEFT JOIN categories c ON c.id = a.category_id
            LEFT JOIN sub_ledgers sl ON sl.id = t.sub_ledger_id
            WHERE t.txn_date BETWEEN p.first_day AND p.today
              AND a.category_id = ANY(p.alert_category_ids)
              AND acc.account_type NOT IN {DEBT_ACCOUNT_TYPES_SQL} AND {CASH_SUB_LEDGER_SQL}
            GROUP BY p.id, a.category_id
        ), crossed AS (
            SELECT p.id, p.user_id, COALESCE(p.name, 'your plan') AS plan_name, p.currency,
                   l.category_id::text AS scope_key, c.name AS label, chosen.template,
                   l.cap, a.spent, chosen.level
            FROM active p JOIN planned l ON l.id = p.id
            JOIN actual a ON a.id = p.id AND a.category_id = l.category_id
            JOIN categories c ON c.id = l.category_id
            JOIN LATERAL (
                SELECT key::smallint AS level, value AS template
                FROM jsonb_each_text(p.app_templates)
                WHERE CASE WHEN key = '101' THEN a.spent > l.cap
                           ELSE a.spent >= l.cap * key::numeric / 100 END
                ORDER BY level DESC LIMIT 1
            ) chosen ON TRUE
        ), recorded AS (
            INSERT INTO money_plan_alert_levels (plan_id, scope_key, level)
            SELECT id, scope_key, level FROM crossed ORDER BY id, scope_key
            ON CONFLICT (plan_id, scope_key) DO UPDATE SET level = EXCLUDED.level
            WHERE money_plan_alert_levels.level < EXCLUDED.level
            RETURNING plan_id, scope_key
        )
        , messages AS (
            SELECT c.*, CASE WHEN c.spent > c.cap THEN 101 WHEN c.spent = c.cap THEN 100 ELSE c.level END AS reached,
                   replace(replace(replace(replace(replace(c.template,
                       '{{plan}}', c.plan_name), '{{category}}', c.label),
                       '{{spent}}', trim(c.currency) || ' ' || to_char(c.spent, 'FM999,999,999,999,999,999,999,990.00')),
                       '{{cap}}', trim(c.currency) || ' ' || to_char(c.cap, 'FM999,999,999,999,999,999,999,990.00')),
                       '{{expenses}}', c.label || ': ' || trim(c.currency) || ' ' || round(c.spent, 2)::text
                           || ' of ' || round(c.cap, 2)::text) AS message
            FROM recorded r JOIN crossed c ON c.id = r.plan_id AND c.scope_key = r.scope_key
        )
        INSERT INTO notifications (user_id, money_plan_id, type, state, title, body)
        SELECT user_id, id, 'money_plan_alert',
               CASE MAX(reached) WHEN 101 THEN 'over' WHEN 100 THEN 'at' ELSE 'near' END,
               'Spending update for ' || plan_name,
               string_agg(message, E'\n\n' ORDER BY label)
        FROM messages GROUP BY user_id, id, plan_name
    """)


async def watch_plan_alerts(pool: asyncpg.Pool) -> None:
    while True:
        try:
            await evaluate_plan_alerts(pool)
        except Exception:
            logger.exception("Could not evaluate money plan alerts")
        await asyncio.sleep(SCAN_INTERVAL_SECONDS)
