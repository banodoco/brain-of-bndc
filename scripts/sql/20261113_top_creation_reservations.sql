-- Apply before deploying the reservation-aware publisher. Existing posted rows
-- remain protected by the publisher's strict lookup of live_top_creation_posts.
CREATE TABLE IF NOT EXISTS public.live_top_creation_reservations (
    reservation_id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    environment text NOT NULL,
    duplicate_key text NOT NULL,
    guild_id bigint,
    run_id text NOT NULL,
    channel_id bigint,
    status text NOT NULL DEFAULT 'reserved',
    discord_message_ids jsonb NOT NULL DEFAULT '[]'::jsonb,
    top_creation_post_id text,
    created_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (environment, duplicate_key)
);

ALTER TABLE public.live_top_creation_reservations ENABLE ROW LEVEL SECURITY;
REVOKE ALL ON TABLE public.live_top_creation_reservations FROM PUBLIC, anon, authenticated;
GRANT SELECT, INSERT, UPDATE ON TABLE public.live_top_creation_reservations TO service_role;
