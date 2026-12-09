-- Four checks, one for each planted issue in Streakly.
-- Each check starts with a marker line.

-- ### Issue 1: Where do users drop off during onboarding?
SELECT event_name,
       COUNT(DISTINCT user_id) AS users,
       ROUND(100.0 * COUNT(DISTINCT user_id) / (SELECT COUNT(*) FROM users), 1) AS pct_of_signups
FROM events
WHERE event_name IN ('signed_up', 'category_chosen', 'goal_created', 'checkin_completed')
GROUP BY event_name
ORDER BY users DESC;

-- ### Issue 2: Do users who turn on reminders come back more?
WITH early_users AS (
    SELECT u.user_id,
           u.signup_date,
           EXISTS (SELECT 1 FROM events e
                   WHERE e.user_id = u.user_id AND e.event_name = 'reminder_enabled') AS reminder,
           EXISTS (SELECT 1 FROM events e
                   WHERE e.user_id = u.user_id AND e.event_name = 'goal_created') AS goal
    FROM users u
    WHERE u.signup_date < DATE '2026-05-01'
),
returned AS (
    SELECT DISTINCT e.user_id
    FROM events e
    JOIN users u ON u.user_id = e.user_id
    WHERE e.event_name = 'app_opened'
      AND e.event_time::date - u.signup_date >= 14
)
SELECT CASE WHEN eu.reminder THEN 'reminder'
            WHEN eu.goal THEN 'goal_no_reminder'
            ELSE 'no_goal' END AS grp,
       COUNT(*) AS users,
       ROUND(AVG((r.user_id IS NOT NULL)::int), 2) AS returned_after_14_days
FROM early_users eu
LEFT JOIN returned r ON r.user_id = eu.user_id
GROUP BY grp
ORDER BY returned_after_14_days DESC;

-- ### Issue 3: Do Android Pro users cancel more after the April 15 update?
SELECT u.platform,
       COUNT(*) AS pro_users_on_apr_15,
       ROUND(AVG((s.end_date IS NOT NULL AND s.end_date <= DATE '2026-05-15')::int), 2) AS cancelled_within_30_days
FROM subscriptions s
JOIN users u ON u.user_id = s.user_id
WHERE s.start_date < DATE '2026-04-15'
  AND (s.end_date IS NULL OR s.end_date >= DATE '2026-04-15')
GROUP BY u.platform
ORDER BY u.platform;

-- ### Issue 4: Do users complain about price right before cancelling?
SELECT CASE WHEN s.end_date IS NOT NULL
                 AND s.end_date - f.created_at::date BETWEEN 0 AND 14
            THEN 'within 14 days of cancelling'
            ELSE 'any other time' END AS period,
       COUNT(*) AS messages,
       ROUND(AVG((f.text ILIKE '%expensive%' OR f.text ILIKE '%pric%'
                  OR f.text ILIKE '%cost%' OR f.text ILIKE '%paying%')::int), 2) AS share_about_price
FROM feedback f
LEFT JOIN subscriptions s ON s.user_id = f.user_id
GROUP BY period
ORDER BY period;
