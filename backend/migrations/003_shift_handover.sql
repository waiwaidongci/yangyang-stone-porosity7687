-- Shift-handover neighbor library installation, orders and slot ledger.

CREATE TABLE neighbor_libraries (
    id uuid PRIMARY KEY,
    code text NOT NULL UNIQUE,
    name text NOT NULL,
    kind text NOT NULL DEFAULT 'candidate'
        CHECK (kind IN ('original','candidate')),
    dataset_id uuid REFERENCES datasets(id) ON DELETE SET NULL,
    meta_alpha numeric(6,4) NOT NULL DEFAULT 2.0 CHECK (meta_alpha BETWEEN 0.01 AND 30),
    reference_count integer NOT NULL CHECK (reference_count >= 1 AND reference_count <= 5000),
    reference_ids jsonb NOT NULL CHECK (jsonb_typeof(reference_ids) = 'array'),
    "references" jsonb NOT NULL CHECK (jsonb_typeof("references") = 'array'),
    checksum char(64) NOT NULL,
    evaluation jsonb,
    holdout_mae numeric(12,6),
    saturation_misses integer CHECK (saturation_misses >= 0),
    capillary_misses integer CHECK (capillary_misses >= 0),
    gate_passed boolean,
    created_by uuid REFERENCES users(id),
    created_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE shift_orders (
    id uuid PRIMARY KEY,
    code text NOT NULL UNIQUE,
    dataset_id uuid REFERENCES datasets(id) ON DELETE SET NULL,
    library_id uuid NOT NULL REFERENCES neighbor_libraries(id),
    status text NOT NULL DEFAULT 'open' CHECK (status IN ('open','closed')),
    slice_ids jsonb NOT NULL CHECK (jsonb_typeof(slice_ids) = 'array'),
    request_key text,
    confirmation_seq bigint,
    opened_at timestamptz NOT NULL DEFAULT now(),
    closed_at timestamptz,
    closed_by uuid REFERENCES users(id),
    close_seq bigint,
    recompute_status text NOT NULL DEFAULT 'not_required'
        CHECK (recompute_status IN ('not_required','queued','done','failed')),
    recompute_report jsonb,
    recomputed_at timestamptz,
    created_by uuid REFERENCES users(id),
    created_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (created_by, request_key)
);
CREATE INDEX shift_orders_status ON shift_orders(status, opened_at);
CREATE INDEX shift_orders_library ON shift_orders(library_id);

CREATE TABLE desk_events (
    confirmation_seq bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    kind text NOT NULL CHECK (kind IN ('order.open','order.close','library.install')),
    resource_id uuid,
    actor_id uuid REFERENCES users(id),
    request_key text,
    payload jsonb NOT NULL,
    status text NOT NULL DEFAULT 'confirmed'
        CHECK (status IN ('confirmed','applied','skipped','failed')),
    result jsonb,
    error text,
    created_at timestamptz NOT NULL DEFAULT now(),
    applied_at timestamptz,
    UNIQUE (actor_id, request_key)
);
CREATE INDEX desk_events_pending ON desk_events(confirmation_seq) WHERE status = 'confirmed';
-- A given order can only be closed by one confirmation event; retries replay it.
CREATE UNIQUE INDEX desk_events_close_once
    ON desk_events(resource_id) WHERE kind = 'order.close';

CREATE TABLE desk_state (
    id integer PRIMARY KEY CHECK (id = 1),
    capacity integer NOT NULL CHECK (capacity BETWEEN 1 AND 100000),
    active_library_id uuid REFERENCES neighbor_libraries(id),
    updated_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE slot_reservations (
    owner_kind text NOT NULL CHECK (owner_kind IN ('library','order')),
    owner_id uuid NOT NULL,
    slice_id text NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (owner_kind, owner_id, slice_id)
);
CREATE INDEX slot_reservations_slice ON slot_reservations(slice_id);
CREATE INDEX slot_reservations_owner ON slot_reservations(owner_kind, owner_id);
