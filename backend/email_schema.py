"""Shared schema for For You digest and broadcast email storage.

Runtime callers use this helper so local/test databases work without running
migrations. Production changes belong in ``migrations/0007_email_tables_security.sql``;
both paths keep the same table definitions. RLS and grant checks are lock-free
once the tables are already secured.
"""

TABLES = (
    "foryou_profiles",
    "foryou_sent",
    "foryou_digest_claims",
    "foryou_digest_attempts",
    "email_suppressions",
    "email_marketing_consents",
    "broadcast_deliveries",
    "broadcast_events",
)


def _add_column_if_missing(cur, table, column, ddl):
    cur.execute(
        "SELECT 1 FROM information_schema.columns "
        "WHERE table_schema = 'public' AND table_name = %s AND column_name = %s",
        (table, column),
    )
    if cur.fetchone() is None:
        cur.execute(f"ALTER TABLE {table} ADD COLUMN {column} {ddl}")


def _index_if_missing(cur, table, name, columns):
    cur.execute("SELECT to_regclass(%s)", (f"public.{name}",))
    if cur.fetchone()[0] is None:
        cur.execute(f"CREATE INDEX {name} ON {table} ({columns})")


def ensure_email_tables(conn):
    """Create missing email tables and harden RLS/grants. Caller commits."""
    with conn.cursor() as cur:
        cur.execute("""
            CREATE TABLE IF NOT EXISTS foryou_profiles (
                user_id TEXT PRIMARY KEY,
                email TEXT NOT NULL,
                prefs JSONB NOT NULL DEFAULT '{}'::jsonb,
                opt_in BOOLEAN NOT NULL DEFAULT false,
                unsubscribe_token TEXT NOT NULL UNIQUE,
                last_sent_at TIMESTAMPTZ,
                updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
            )
        """)
        cur.execute("""
            CREATE TABLE IF NOT EXISTS foryou_sent (
                user_id TEXT NOT NULL,
                fingerprint TEXT NOT NULL,
                sent_at TIMESTAMPTZ NOT NULL DEFAULT now(),
                PRIMARY KEY (user_id, fingerprint)
            )
        """)
        cur.execute("""
            CREATE TABLE IF NOT EXISTS foryou_digest_claims (
                user_id TEXT NOT NULL,
                period_start TIMESTAMPTZ NOT NULL,
                status TEXT NOT NULL DEFAULT 'sending',
                claim_token TEXT NOT NULL,
                error TEXT,
                claimed_at TIMESTAMPTZ NOT NULL DEFAULT now(),
                finished_at TIMESTAMPTZ,
                attempts INTEGER NOT NULL DEFAULT 1,
                PRIMARY KEY (user_id, period_start)
            )
        """)
        cur.execute("""
            CREATE TABLE IF NOT EXISTS foryou_digest_attempts (
                id BIGSERIAL PRIMARY KEY,
                user_id TEXT NOT NULL,
                attempted_at TIMESTAMPTZ NOT NULL DEFAULT now()
            )
        """)
        cur.execute("""
            CREATE TABLE IF NOT EXISTS email_suppressions (
                email TEXT PRIMARY KEY,
                reason TEXT,
                created_at TIMESTAMPTZ NOT NULL DEFAULT now()
            )
        """)
        cur.execute("""
            CREATE TABLE IF NOT EXISTS email_marketing_consents (
                email TEXT PRIMARY KEY,
                user_id TEXT,
                opted_in BOOLEAN NOT NULL DEFAULT false,
                source TEXT,
                updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
            )
        """)
        cur.execute("""
            CREATE TABLE IF NOT EXISTS broadcast_deliveries (
                campaign TEXT NOT NULL,
                email TEXT NOT NULL,
                status TEXT NOT NULL,
                error TEXT,
                sent_at TIMESTAMPTZ NOT NULL DEFAULT now(),
                provider TEXT,
                provider_message_id TEXT,
                delivery_status TEXT,
                delivery_detail TEXT,
                updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
                PRIMARY KEY (campaign, email)
            )
        """)
        cur.execute("""
            CREATE TABLE IF NOT EXISTS broadcast_events (
                provider TEXT NOT NULL,
                event_key TEXT NOT NULL,
                event TEXT,
                email TEXT,
                message_id TEXT,
                payload JSONB,
                received_at TIMESTAMPTZ NOT NULL DEFAULT now(),
                PRIMARY KEY (provider, event_key)
            )
        """)

        _add_column_if_missing(cur, "foryou_digest_claims", "attempts", "INTEGER NOT NULL DEFAULT 1")
        _add_column_if_missing(cur, "broadcast_deliveries", "provider", "TEXT")
        _add_column_if_missing(cur, "broadcast_deliveries", "provider_message_id", "TEXT")
        _add_column_if_missing(cur, "broadcast_deliveries", "delivery_status", "TEXT")
        _add_column_if_missing(cur, "broadcast_deliveries", "delivery_detail", "TEXT")
        _add_column_if_missing(
            cur, "broadcast_deliveries", "updated_at",
            "TIMESTAMPTZ NOT NULL DEFAULT now()",
        )

        _index_if_missing(cur, "broadcast_deliveries", "idx_broadcast_deliveries_message_id", "provider_message_id")
        _index_if_missing(cur, "broadcast_deliveries", "idx_broadcast_deliveries_status", "status, sent_at")
        _index_if_missing(cur, "broadcast_deliveries", "idx_broadcast_deliveries_sent_at", "sent_at")
        _index_if_missing(cur, "broadcast_events", "idx_broadcast_events_received_at", "received_at")

        for table in TABLES:
            cur.execute(
                "SELECT c.relrowsecurity FROM pg_class c "
                "JOIN pg_namespace n ON n.oid = c.relnamespace "
                "WHERE n.nspname = 'public' AND c.relname = %s",
                (table,),
            )
            row = cur.fetchone()
            if row and not row[0]:
                cur.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")

        cur.execute("""
            DO $$
            DECLARE
                r text;
                t text;
                tables text[] := ARRAY[
                    'foryou_profiles', 'foryou_sent', 'foryou_digest_claims',
                    'foryou_digest_attempts', 'email_suppressions',
                    'email_marketing_consents', 'broadcast_deliveries',
                    'broadcast_events'
                ];
            BEGIN
                FOREACH r IN ARRAY ARRAY['anon', 'authenticated'] LOOP
                    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = r) THEN
                        FOREACH t IN ARRAY tables LOOP
                            IF to_regclass('public.' || t) IS NOT NULL
                               AND EXISTS (
                                   SELECT 1 FROM information_schema.role_table_grants
                                   WHERE grantee = r
                                     AND table_schema = 'public'
                                     AND table_name = t
                               ) THEN
                                EXECUTE format(
                                    'REVOKE ALL PRIVILEGES ON TABLE public.%I FROM %I',
                                    t, r
                                );
                            END IF;
                        END LOOP;
                        IF to_regclass('public.foryou_digest_attempts_id_seq') IS NOT NULL
                           AND has_sequence_privilege(
                               r, 'public.foryou_digest_attempts_id_seq', 'USAGE'
                           ) THEN
                            EXECUTE format(
                                'REVOKE ALL PRIVILEGES ON SEQUENCE public.foryou_digest_attempts_id_seq FROM %I',
                                r
                            );
                        END IF;
                    END IF;
                END LOOP;
            END $$;
        """)
