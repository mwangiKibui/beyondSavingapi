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
            SELECT p.id, p.user_id, p.name, p.currency, p.category_alerts, p.overall_alerts,
                   COALESCE(p.alert_threshold / 100.0, u.near_threshold) AS threshold,
                   (p.starts_at AT TIME ZONE 'Africa/Nairobi')::date AS first_day,
                   ((p.ends_at - interval '1 microsecond') AT TIME ZONE 'Africa/Nairobi')::date AS last_day,
                   d.today
            FROM money_plans p JOIN users u ON u.id = p.user_id CROSS JOIN current_day d
            WHERE p.status <> 'archived' AND (p.category_alerts OR p.overall_alerts)
              AND d.today BETWEEN (p.starts_at AT TIME ZONE 'Africa/Nairobi')::date
                AND ((p.ends_at - interval '1 microsecond') AT TIME ZONE 'Africa/Nairobi')::date
        ), planned AS (
            SELECT p.id, e.category_id, SUM(e.amount) AS cap
            FROM active p JOIN money_plan_entries e ON e.plan_id = p.id
            WHERE e.kind = 'expense' AND e.entry_type = 'general'
            GROUP BY p.id, GROUPING SETS ((e.category_id), ())
            HAVING (e.category_id IS NOT NULL OR GROUPING(e.category_id) = 1) AND SUM(e.amount) > 0
        ), actual AS (
            SELECT p.id, a.category_id, GROUPING(a.category_id) AS overall,
                   SUM(CASE {ALLOCATION_KIND_SQL}
                       WHEN 'spending' THEN a.amount WHEN 'refund' THEN -a.amount ELSE 0 END) AS spent
            FROM active p JOIN accounts acc ON acc.user_id = p.user_id
            JOIN transactions t ON t.account_id = acc.id
            JOIN allocations a ON a.transaction_id = t.id AND a.currency = p.currency
            LEFT JOIN categories c ON c.id = a.category_id
            LEFT JOIN sub_ledgers sl ON sl.id = t.sub_ledger_id
            WHERE t.txn_date BETWEEN p.first_day AND p.today
              AND acc.account_type NOT IN {DEBT_ACCOUNT_TYPES_SQL} AND {CASH_SUB_LEDGER_SQL}
            GROUP BY p.id, GROUPING SETS ((a.category_id), ())
        ), crossed AS (
            SELECT p.id, p.user_id, COALESCE(p.name, 'your plan') AS plan_name, p.currency,
                   COALESCE(l.category_id::text, 'overall') AS scope_key,
                   COALESCE(c.name, 'Overall expenses') AS label,
                   l.cap, a.spent,
                   CASE WHEN a.spent > l.cap THEN 3 WHEN a.spent = l.cap THEN 2 ELSE 1 END AS level
            FROM active p JOIN planned l ON l.id = p.id
            JOIN actual a ON a.id = p.id AND (
                (l.category_id IS NULL AND a.overall = 1 AND p.overall_alerts)
                OR (l.category_id = a.category_id AND a.overall = 0 AND p.category_alerts)
            )
            LEFT JOIN categories c ON c.id = l.category_id
            WHERE a.spent >= l.cap * p.threshold
        ), recorded AS (
            INSERT INTO money_plan_alert_levels (plan_id, scope_key, level)
            SELECT id, scope_key, level FROM crossed ORDER BY id, scope_key
            ON CONFLICT (plan_id, scope_key) DO UPDATE SET level = EXCLUDED.level
            WHERE money_plan_alert_levels.level < EXCLUDED.level
            RETURNING plan_id, scope_key
        )
        INSERT INTO notifications (user_id, money_plan_id, type, state, title, body)
        SELECT c.user_id, c.id, 'money_plan_alert',
               CASE MAX(c.level) WHEN 3 THEN 'over' WHEN 2 THEN 'at' ELSE 'near' END,
               'Spending update for ' || c.plan_name,
               string_agg(c.label || ': ' || trim(c.currency) || ' ' || round(c.spent, 2)::text
                   || ' of ' || round(c.cap, 2)::text, ' · ' ORDER BY c.label)
        FROM recorded r JOIN crossed c ON c.id = r.plan_id AND c.scope_key = r.scope_key
        GROUP BY c.user_id, c.id, c.plan_name
    """)


async def watch_plan_alerts(pool: asyncpg.Pool) -> None:
    while True:
        try:
            await evaluate_plan_alerts(pool)
        except Exception:
            logger.exception("Could not evaluate money plan alerts")
        await asyncio.sleep(SCAN_INTERVAL_SECONDS)
