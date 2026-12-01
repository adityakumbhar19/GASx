CREATE TABLE IF NOT EXISTS employees (
    id          SERIAL PRIMARY KEY,
    emp_code    VARCHAR(20) UNIQUE NOT NULL,
    full_name   VARCHAR(100) NOT NULL,
    department  VARCHAR(50),
    is_active   BOOLEAN NOT NULL DEFAULT TRUE
);

CREATE TABLE IF NOT EXISTS nfc_cards (
    id          SERIAL PRIMARY KEY,
    card_uid    VARCHAR(32) UNIQUE NOT NULL,
    employee_id INT NOT NULL REFERENCES employees(id),
    is_active   BOOLEAN NOT NULL DEFAULT TRUE
);

CREATE TABLE IF NOT EXISTS attendance_logs (
    id          BIGSERIAL PRIMARY KEY,
    employee_id INT NOT NULL REFERENCES employees(id),
    direction   VARCHAR(3) NOT NULL CHECK (direction IN ('IN', 'OUT')),
    tapped_at   TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_logs_emp_time
    ON attendance_logs (employee_id, tapped_at DESC);

CREATE TABLE IF NOT EXISTS employee_photos (
    employee_id INT PRIMARY KEY REFERENCES employees(id) ON DELETE CASCADE,
    photo       BYTEA NOT NULL,
    mime_type   VARCHAR(30) NOT NULL DEFAULT 'image/jpeg',
    updated_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);


-- ---------------------------------------------------------------------------
-- Light relay: acknowledgement history + latest known device state
-- ---------------------------------------------------------------------------

-- Every acknowledgement the ESP publishes on MQTT topic relayACK (history, append-only).
CREATE TABLE IF NOT EXISTS public.ack_data (
    "NM"        VARCHAR(17) NOT NULL,
    state       INTEGER,
    "timestamp" TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP,
    id          BIGSERIAL
);

CREATE UNIQUE INDEX IF NOT EXISTS ack_data_id_key ON public.ack_data (id);
CREATE INDEX IF NOT EXISTS idx_ack_data_nm_id ON public.ack_data ("NM", id DESC);

-- Latest known relay state, one row per device (1 = ON, 0 = OFF).
CREATE TABLE IF NOT EXISTS public.device_state (
    device_id   VARCHAR(17) PRIMARY KEY,
    state       SMALLINT    NOT NULL CHECK (state IN (0, 1)),
    acked_at    TIMESTAMPTZ NOT NULL,
    ack_id      BIGINT,
    updated_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);