-- migration 042: the hub's board check, its own reset-loop flag, its plain HTTP flag and the sensors whose set-up it left out
-- the hub posts these four beside diag and board_mismatch (firmware/esp32/comms/telemetry_body.cpp) and the API now keeps the
-- latest of each on device_health, as it does those two. Sent only when a catalogue check says a column is missing, so a re-run
-- on a database that is up to date takes no table lock at all (psql's \gexec runs what the check returns)
SET lock_timeout = '3s';

SELECT $q$
ALTER TABLE device_health
    ADD COLUMN IF NOT EXISTS board_check    VARCHAR(16),
    ADD COLUMN IF NOT EXISTS hub_reset_loop BOOLEAN NOT NULL DEFAULT FALSE,
    ADD COLUMN IF NOT EXISTS plain_http     BOOLEAN NOT NULL DEFAULT FALSE,
    ADD COLUMN IF NOT EXISTS setup_excluded JSONB   NOT NULL DEFAULT '[]'::jsonb
$q$
WHERE (
    SELECT count(*) FROM information_schema.columns
    WHERE table_schema = current_schema() AND table_name = 'device_health'
      AND column_name IN ('board_check', 'hub_reset_loop', 'plain_http', 'setup_excluded')
) < 4 \gexec
