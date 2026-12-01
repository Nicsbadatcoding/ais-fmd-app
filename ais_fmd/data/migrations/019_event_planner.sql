-- ===========================================================================
-- Migration 019 -- the event planner and charge confirmation (2026-11-27).
-- NOT YET RUN. Needs 016 (events, event_links) and 018 (planned_events) first.
-- The Supabase backend does not read these yet (backend.py stubs); SQLite
-- (sqlite_backend.SCHEMA) is the shape this mirrors.
--
--   event_links: a link is 'confirmed' (a person said so) or 'inferred' (the
--     rules matched it when history was seeded, with their confidence and
--     reason). An inferred write never overwrites a confirmed link.
--   planned_events: times, place, cost as fixed + per head, and which
--     recommendation it was picked from.
--   event_plan_settings: share of budget for planned events (default 80%) and
--     dismissed recommendations, per committee and semester.
--
--   Undo:  DROP TABLE IF EXISTS public.event_plan_settings;
--          ALTER TABLE public.event_links DROP COLUMN status, DROP COLUMN confidence,
--            DROP COLUMN reason, DROP COLUMN confirmed_by, DROP COLUMN confirmed_at;
--          ALTER TABLE public.planned_events DROP COLUMN start_time, DROP COLUMN end_time,
--            DROP COLUMN location, DROP COLUMN fixed_cost, DROP COLUMN per_head_cost,
--            DROP COLUMN source, DROP COLUMN suggestion_key;
--   transaction_flags.kind / event_id: 'committee' ("This isn't ours") or
--     'event_link' (a VP disputed which event a charge was linked to; event_id
--     is the event the link pointed to). Older disputes are backfilled by note.
--   event_link_rejections: a rejected (charge, event) pair that the rule-based
--     linker must never re-create until the treasurer restores it (cleared_at).
--
--   Undo (additions):  DROP TABLE IF EXISTS public.event_link_rejections;
--          ALTER TABLE public.transaction_flags DROP COLUMN kind, DROP COLUMN event_id;
-- ===========================================================================

BEGIN;

ALTER TABLE public.event_links
    ADD COLUMN IF NOT EXISTS status       text NOT NULL DEFAULT 'confirmed'
        CHECK (status IN ('confirmed', 'inferred')),
    ADD COLUMN IF NOT EXISTS confidence   numeric(4, 3) CHECK (confidence IS NULL OR confidence BETWEEN 0 AND 1),
    ADD COLUMN IF NOT EXISTS reason       text,
    ADD COLUMN IF NOT EXISTS confirmed_by text,
    ADD COLUMN IF NOT EXISTS confirmed_at timestamptz;

ALTER TABLE public.planned_events
    ADD COLUMN IF NOT EXISTS start_time     text,
    ADD COLUMN IF NOT EXISTS end_time       text,
    ADD COLUMN IF NOT EXISTS location       text CHECK (location IS NULL OR char_length(location) <= 120),
    ADD COLUMN IF NOT EXISTS fixed_cost     numeric(12, 2) CHECK (fixed_cost IS NULL OR fixed_cost >= 0),
    ADD COLUMN IF NOT EXISTS per_head_cost  numeric(12, 2) CHECK (per_head_cost IS NULL OR per_head_cost >= 0),
    ADD COLUMN IF NOT EXISTS source         text NOT NULL DEFAULT 'manual'
        CHECK (source IN ('manual', 'suggested')),
    ADD COLUMN IF NOT EXISTS suggestion_key text;

CREATE TABLE IF NOT EXISTS public.event_plan_settings (
    committee_id   integer NOT NULL,
    semester       text NOT NULL,
    budget_share   numeric(4, 3) NOT NULL DEFAULT 0.8 CHECK (budget_share BETWEEN 0 AND 1),
    dismissed_keys jsonb,
    updated_by     text,
    updated_at     timestamptz DEFAULT now(),
    PRIMARY KEY (committee_id, semester)
);

ALTER TABLE public.event_plan_settings ENABLE ROW LEVEL SECURITY;
REVOKE ALL ON public.event_plan_settings FROM anon, authenticated;
GRANT ALL ON public.event_plan_settings TO service_role;

ALTER TABLE public.transaction_flags
    ADD COLUMN IF NOT EXISTS kind     text NOT NULL DEFAULT 'committee'
        CHECK (kind IN ('committee', 'event_link')),
    ADD COLUMN IF NOT EXISTS event_id integer;

UPDATE public.transaction_flags SET kind = 'event_link'
    WHERE kind = 'committee' AND note LIKE 'Disputed link to %';

CREATE TABLE IF NOT EXISTS public.event_link_rejections (
    transaction_id integer NOT NULL,
    event_id       integer NOT NULL,
    rejected_by    text,
    reason         text,
    rejected_at    timestamptz DEFAULT now(),
    cleared_at     timestamptz,
    cleared_by     text,
    PRIMARY KEY (transaction_id, event_id)
);

ALTER TABLE public.event_link_rejections ENABLE ROW LEVEL SECURITY;
REVOKE ALL ON public.event_link_rejections FROM anon, authenticated;
GRANT ALL ON public.event_link_rejections TO service_role;

-- The semester's game days: fetched once by the treasurer (AI call) or typed in.
-- game_date NULL means the date has not been announced.
CREATE TABLE IF NOT EXISTS public.game_schedule (
    semester   text NOT NULL,
    game_date  date,
    opponent   text NOT NULL CHECK (char_length(opponent) <= 60),
    venue      text NOT NULL DEFAULT 'home' CHECK (venue IN ('home', 'away', 'neutral')),
    sport      text NOT NULL DEFAULT 'football',
    note       text CHECK (note IS NULL OR char_length(note) <= 200),
    source     text NOT NULL DEFAULT 'manual' CHECK (source IN ('ai', 'manual', 'seed')),
    fetched_at timestamptz DEFAULT now(),
    updated_by text,
    PRIMARY KEY (semester, opponent, sport)
);

ALTER TABLE public.game_schedule ENABLE ROW LEVEL SECURITY;
REVOKE ALL ON public.game_schedule FROM anon, authenticated;
GRANT ALL ON public.game_schedule TO service_role;

-- Ideas from a committee's idea-list sheet, shown on the Plan view as manual adds.
CREATE TABLE IF NOT EXISTS public.event_ideas (
    committee_id integer NOT NULL,
    season       text NOT NULL,
    idea         text NOT NULL,
    done         boolean NOT NULL DEFAULT false,
    source       text NOT NULL DEFAULT 'seed',
    PRIMARY KEY (committee_id, season, idea)
);

ALTER TABLE public.event_ideas ENABLE ROW LEVEL SECURITY;
REVOKE ALL ON public.event_ideas FROM anon, authenticated;
GRANT ALL ON public.event_ideas TO service_role;

-- llm_runs.purpose: allow 'explain' (the Plan view's "Explain this suggestion")
-- and 'schedule' (the game-day fetch), metered under the same monthly cap;
-- domain/categorize/metering.PURPOSES.
ALTER TABLE public.llm_runs DROP CONSTRAINT IF EXISTS llm_runs_purpose_check;
ALTER TABLE public.llm_runs ADD CONSTRAINT llm_runs_purpose_check
    CHECK (purpose IN ('categorize', 'spend_review', 'explain', 'schedule'));

COMMIT;
