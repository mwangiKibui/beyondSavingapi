import asyncio
import logging
from uuid import UUID

import asyncpg

from app.services.money_plan_status import NAIROBI_TODAY, plan_end_day, plan_start_day, plan_status
from app.services.row_kind import ALLOCATION_KIND_SQL, CASH_SUB_LEDGER_SQL, DEBT_ACCOUNT_TYPES_SQL

logger = logging.getLogger(__name__)
SCAN_INTERVAL_SECONDS = 60


async def evaluate_plan_alerts(pool: asyncpg.Pool, *, user_id: UUID | None = None) -> None:
    async with pool.acquire() as conn, conn.transaction():
        # Manual writes and the scheduled sweep share the threshold history.
        await conn.execute("SELECT pg_advisory_xact_lock(246359)")
        await _evaluate_plan_alerts(conn, user_id=user_id)


async def _evaluate_plan_alerts(conn: asyncpg.Connection, *, user_id: UUID | None) -> None:
    # Threshold and pace notices are grouped by plan. Both record their sent
    # state in the same transaction as the inbox insert.
    await conn.execute(f"""
        WITH current_day AS (
            SELECT {NAIROBI_TODAY} AS today
        ), active AS (
            SELECT p.id, p.user_id, p.name, p.currency, p.alert_category_ids,
                   CASE WHEN p.alert_level_templates <> '{{}}'::jsonb THEN p.alert_level_templates
                        ELSE (SELECT jsonb_object_agg(channel, jsonb_build_object(
                            COALESCE(p.alert_threshold, GREATEST(50, LEAST(99, round(u.near_threshold * 100))))::text,
                            template, '100', template, '101', template))
                            FROM jsonb_each_text(p.alert_templates) AS legacy(channel, template))
                   END AS templates,
                   LEAST({plan_start_day("p.")}, (p.started_at AT TIME ZONE 'Africa/Nairobi')::date) AS first_day,
                   {plan_end_day("p.")} AS last_day, d.today
            FROM money_plans p JOIN users u ON u.id = p.user_id CROSS JOIN current_day d
            WHERE {plan_status("p.")} = 'active' AND cardinality(p.alert_category_ids) > 0
              AND ($1::uuid IS NULL OR p.user_id = $1)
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
            LEFT JOIN statement_imports si ON si.id = t.import_id
            LEFT JOIN sub_ledgers sl ON sl.id = t.sub_ledger_id
            WHERE t.txn_date BETWEEN p.first_day AND p.today
              AND (si.id IS NULL OR si.reviewed_at IS NOT NULL)
              AND a.category_id = ANY(p.alert_category_ids)
              AND acc.account_type NOT IN {DEBT_ACCOUNT_TYPES_SQL} AND {CASH_SUB_LEDGER_SQL}
            GROUP BY p.id, a.category_id
        ), observed AS (
            SELECT p.id, p.user_id, COALESCE(p.name, 'your plan') AS plan_name, p.currency,
                   l.category_id, channel.scope_key, channel.name AS channel, c.name AS label, chosen.template,
                   p.first_day, p.last_day, p.today,
                   l.cap, COALESCE(a.spent, 0) AS spent, chosen.level,
                   previous.level AS previous_level, COALESCE(previous.over_cap, false) AS was_over_cap
            FROM active p JOIN planned l ON l.id = p.id
            LEFT JOIN actual a ON a.id = p.id AND a.category_id = l.category_id
            JOIN categories c ON c.id = l.category_id
            CROSS JOIN LATERAL (
                SELECT key AS name, value AS levels,
                       CASE WHEN key = 'app' THEN l.category_id::text
                            ELSE key || ':' || l.category_id::text END AS scope_key
                FROM jsonb_each(p.templates) WHERE key IN ('app', 'email', 'sms')
            ) channel
            LEFT JOIN money_plan_alert_levels previous ON previous.plan_id = p.id AND previous.scope_key = channel.scope_key
            LEFT JOIN LATERAL (
                SELECT key::smallint AS level, value AS template
                FROM jsonb_each_text(channel.levels)
                WHERE CASE WHEN key = '101' THEN COALESCE(a.spent, 0) > l.cap
                           ELSE COALESCE(a.spent, 0) >= l.cap * key::numeric / 100 END
                ORDER BY level DESC LIMIT 1
            ) chosen ON TRUE

        ), recorded AS (
            INSERT INTO money_plan_alert_levels (plan_id, scope_key, level, over_cap)
            SELECT id, scope_key, GREATEST(level, previous_level), spent > cap FROM observed
            WHERE level IS NOT NULL OR previous_level IS NOT NULL
            ORDER BY id, scope_key
            ON CONFLICT (plan_id, scope_key) DO UPDATE SET level = EXCLUDED.level, over_cap = EXCLUDED.over_cap
            WHERE money_plan_alert_levels.level < EXCLUDED.level
               OR money_plan_alert_levels.over_cap IS DISTINCT FROM EXCLUDED.over_cap
            RETURNING plan_id, scope_key
        )
        , messages AS (
            SELECT c.*, CASE WHEN c.spent > c.cap THEN 101 WHEN c.spent = c.cap THEN 100 ELSE c.level END AS reached,
                   CASE WHEN c.was_over_cap AND c.spent <= c.cap
                       THEN c.label || ' is back within plan at ' || trim(c.currency) || ' ' || round(c.spent, 2)::text
                       ELSE replace(replace(replace(replace(replace(c.template,
                       '{{plan}}', c.plan_name), '{{category}}', c.label),
                       '{{spent}}', trim(c.currency) || ' ' || to_char(c.spent, 'FM999,999,999,999,999,999,999,990.00')),
                       '{{cap}}', trim(c.currency) || ' ' || to_char(c.cap, 'FM999,999,999,999,999,999,999,990.00')),
                       '{{expenses}}', c.label || ': ' || trim(c.currency) || ' ' || round(c.spent, 2)::text
                           || ' of ' || round(c.cap, 2)::text) END AS message
            FROM recorded r JOIN observed c ON c.id = r.plan_id AND c.scope_key = r.scope_key
            WHERE c.was_over_cap AND c.spent <= c.cap OR c.level > COALESCE(c.previous_level, 0)
        )
        , pace_projection AS (
            SELECT o.*,
                   div(cap * (today - first_day + 1), NULLIF(spent, 0)) +
                   (mod(cap * (today - first_day + 1), NULLIF(spent, 0)) > 0)::integer AS days_to_cap
            FROM observed o
            WHERE channel = 'app' AND today > first_day AND today < last_day
              AND spent > 0 AND spent < cap AND level IS NULL AND previous_level IS NULL
        ), pace_candidates AS (
            SELECT p.*, first_day + LEAST(days_to_cap, last_day - first_day + 1)::integer - 1 AS projected_day
            FROM pace_projection p
            WHERE days_to_cap < last_day - first_day + 1
        ), recorded_pace AS (
            INSERT INTO money_plan_pace_alerts (plan_id, category_id)
            SELECT id, category_id FROM pace_candidates ORDER BY id, category_id
            ON CONFLICT DO NOTHING
            RETURNING plan_id, category_id
        )
        , channel_messages AS (
            SELECT user_id, id, plan_name, channel, string_agg(message, E'\n\n' ORDER BY label) AS body,
                   MAX(reached) FILTER (WHERE NOT was_over_cap OR spent > cap) AS reached
            FROM messages GROUP BY user_id, id, plan_name, channel
        ), inbox AS (
            INSERT INTO notifications (user_id, money_plan_id, type, state, title, body)
            SELECT user_id, id, 'money_plan_alert',
                   CASE MAX(reached) WHEN 101 THEN 'over' WHEN 100 THEN 'at'
                        ELSE CASE WHEN MAX(reached) IS NOT NULL THEN 'near' END END,
                   'Spending update for ' || plan_name,
                   (array_agg(body ORDER BY CASE channel WHEN 'app' THEN 1 WHEN 'email' THEN 2 ELSE 3 END))[1]
            FROM channel_messages GROUP BY user_id, id, plan_name
            RETURNING id, user_id, money_plan_id
        ), queued AS (
            INSERT INTO message_deliveries (notification_id, user_id, channel, body)
            SELECT n.id, n.user_id, m.channel, m.body
            FROM inbox n JOIN channel_messages m ON m.id = n.money_plan_id
            WHERE m.channel IN ('email', 'sms')
            ON CONFLICT (notification_id, channel) DO NOTHING
        )
        INSERT INTO notifications (user_id, money_plan_id, type, state, title, body)
        SELECT p.user_id, p.id, 'money_plan_alert', NULL,
               'Spending pace for ' || p.plan_name,
               string_agg(
                   p.label || ' could reach its spending limit by ' || to_char(p.projected_day, 'FMDD Mon YYYY') ||
                   ' at the current pace. The plan ends on ' || to_char(p.last_day, 'FMDD Mon YYYY') || '.',
                   E'\n\n' ORDER BY p.label
               )
        FROM recorded_pace r JOIN pace_candidates p ON p.id = r.plan_id AND p.category_id = r.category_id
        GROUP BY p.user_id, p.id, p.plan_name
    """, user_id)


async def watch_plan_alerts(pool: asyncpg.Pool) -> None:
    while True:
        try:
            await evaluate_plan_alerts(pool)
        except Exception:
            logger.exception("Could not evaluate money plan alerts")
        await asyncio.sleep(SCAN_INTERVAL_SECONDS)
