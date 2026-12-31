-- Vox PostgreSQL / Supabase schema
-- Run this in the Supabase SQL Editor (or let PostgresStore auto-create it on startup).
-- Numeric Unix epoch timestamps (DOUBLE PRECISION) match the operator dashboard JSON format.

CREATE TABLE IF NOT EXISTS users (
    phone TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    location TEXT NOT NULL,
    role TEXT NOT NULL CHECK (role IN ('seller', 'buyer', 'both')),
    created_at DOUBLE PRECISION NOT NULL,
    updated_at DOUBLE PRECISION NOT NULL
);

CREATE TABLE IF NOT EXISTS listings (
    id BIGSERIAL PRIMARY KEY,
    phone TEXT NOT NULL REFERENCES users(phone) ON UPDATE CASCADE,
    crop TEXT NOT NULL,
    location TEXT NOT NULL,
    quantity_tonnes DOUBLE PRECISION NOT NULL CHECK (quantity_tonnes >= 0),
    reserved_tonnes DOUBLE PRECISION NOT NULL DEFAULT 0 CHECK (reserved_tonnes >= 0),
    asking_price DOUBLE PRECISION NOT NULL CHECK (asking_price > 0),
    min_price DOUBLE PRECISION NOT NULL CHECK (min_price > 0),
    grade TEXT,
    delivery_terms TEXT,
    is_perishable BOOLEAN NOT NULL DEFAULT FALSE,
    shelf_life_days INTEGER,
    expires_at DOUBLE PRECISION,
    status TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'sold_out', 'cancelled')),
    created_at DOUBLE PRECISION NOT NULL,
    updated_at DOUBLE PRECISION NOT NULL
);

-- Safe additive migrations for existing listing/user deployments
ALTER TABLE listings ADD COLUMN IF NOT EXISTS reserved_tonnes DOUBLE PRECISION NOT NULL DEFAULT 0;
ALTER TABLE listings ADD COLUMN IF NOT EXISTS grade TEXT;
ALTER TABLE listings ADD COLUMN IF NOT EXISTS delivery_terms TEXT;
ALTER TABLE listings ADD COLUMN IF NOT EXISTS is_perishable BOOLEAN NOT NULL DEFAULT FALSE;
ALTER TABLE listings ADD COLUMN IF NOT EXISTS shelf_life_days INTEGER;
ALTER TABLE listings ADD COLUMN IF NOT EXISTS expires_at DOUBLE PRECISION;
ALTER TABLE users DROP CONSTRAINT IF EXISTS users_role_check;
ALTER TABLE users ADD CONSTRAINT users_role_check CHECK (role IN ('seller', 'buyer', 'both'));
ALTER TABLE listings DROP CONSTRAINT IF EXISTS listings_status_check;
ALTER TABLE listings ADD CONSTRAINT listings_status_check CHECK (status IN ('active', 'sold_out', 'cancelled'));

CREATE INDEX IF NOT EXISTS idx_listings_phone ON listings (phone);
CREATE INDEX IF NOT EXISTS idx_listings_active_price ON listings (status, asking_price);
CREATE INDEX IF NOT EXISTS idx_listings_crop_lower ON listings (LOWER(crop));

CREATE TABLE IF NOT EXISTS orders (
    id BIGSERIAL PRIMARY KEY,
    listing_id BIGINT NOT NULL REFERENCES listings(id) ON UPDATE CASCADE,
    buyer_phone TEXT NOT NULL,
    quantity_tonnes DOUBLE PRECISION NOT NULL CHECK (quantity_tonnes > 0),
    offer DOUBLE PRECISION NOT NULL CHECK (offer > 0),
    buyer_max DOUBLE PRECISION NOT NULL CHECK (buyer_max > 0),
    final_price DOUBLE PRECISION,
    rounds INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'pending',
    escalation_reason TEXT,
    escalated_at DOUBLE PRECISION,
    history_json JSONB NOT NULL DEFAULT '[]'::jsonb,
    farmer_attempts INTEGER NOT NULL DEFAULT 0,
    farmer_call_sid TEXT,
    farmer_last_status TEXT,
    farmer_answered BOOLEAN NOT NULL DEFAULT FALSE,
    buyer_attempts INTEGER NOT NULL DEFAULT 0,
    buyer_call_sid TEXT,
    buyer_last_status TEXT,
    buyer_answered BOOLEAN NOT NULL DEFAULT FALSE,
    buyer_notify_status TEXT NOT NULL DEFAULT 'none',
    buyer_sms_body TEXT,
    pickup_date TEXT,
    pickup_time TEXT,
    pickup_location TEXT,
    payment_method TEXT,
    logistics_status TEXT NOT NULL DEFAULT 'none',
    logistics_rounds INTEGER NOT NULL DEFAULT 0,
    logistics_history_json JSONB NOT NULL DEFAULT '[]'::jsonb,
    t_created_mono DOUBLE PRECISION,
    created_at DOUBLE PRECISION NOT NULL,
    updated_at DOUBLE PRECISION NOT NULL
);

-- Safe additive migrations for existing deployments
ALTER TABLE orders ADD COLUMN IF NOT EXISTS pickup_date TEXT;
ALTER TABLE orders ADD COLUMN IF NOT EXISTS pickup_time TEXT;
ALTER TABLE orders ADD COLUMN IF NOT EXISTS pickup_location TEXT;
ALTER TABLE orders ADD COLUMN IF NOT EXISTS payment_method TEXT;
ALTER TABLE orders ADD COLUMN IF NOT EXISTS logistics_status TEXT NOT NULL DEFAULT 'none';
ALTER TABLE orders ADD COLUMN IF NOT EXISTS logistics_rounds INTEGER NOT NULL DEFAULT 0;
ALTER TABLE orders ADD COLUMN IF NOT EXISTS logistics_history_json JSONB NOT NULL DEFAULT '[]'::jsonb;

CREATE INDEX IF NOT EXISTS idx_orders_buyer_phone ON orders (buyer_phone);
CREATE INDEX IF NOT EXISTS idx_orders_listing_id ON orders (listing_id);
CREATE INDEX IF NOT EXISTS idx_orders_status ON orders (status);

-- Call transcripts for operator review in the dashboard
CREATE TABLE IF NOT EXISTS call_logs (
    call_sid TEXT PRIMARY KEY,
    phone TEXT,
    order_id BIGINT,
    purpose TEXT NOT NULL DEFAULT 'inbound',
    direction TEXT NOT NULL DEFAULT 'inbound',
    started_at DOUBLE PRECISION NOT NULL,
    ended_at DOUBLE PRECISION,
    duration_s DOUBLE PRECISION
);

CREATE INDEX IF NOT EXISTS idx_call_logs_order_id ON call_logs (order_id);
CREATE INDEX IF NOT EXISTS idx_call_logs_started_at ON call_logs (started_at DESC);

CREATE TABLE IF NOT EXISTS call_messages (
    id BIGSERIAL PRIMARY KEY,
    call_sid TEXT NOT NULL REFERENCES call_logs(call_sid) ON DELETE CASCADE,
    turn INTEGER NOT NULL DEFAULT 0,
    role TEXT NOT NULL CHECK (role IN ('caller', 'agent', 'tool')),
    content TEXT NOT NULL,
    created_at DOUBLE PRECISION NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_call_messages_call_sid ON call_messages (call_sid, id);

-- Cached external market reference prices (HDX HAPI / WFP Nigeria + Opaindex fallback)
CREATE TABLE IF NOT EXISTS market_prices_cache (
    cache_key TEXT PRIMARY KEY,
    crop TEXT NOT NULL,
    location TEXT NOT NULL,
    source TEXT NOT NULL,
    price_per_kg DOUBLE PRECISION,
    raw_price DOUBLE PRECISION NOT NULL,
    raw_unit TEXT NOT NULL,
    price_type TEXT,
    currency TEXT NOT NULL DEFAULT 'NGN',
    reference_date TEXT,
    market_name TEXT,
    payload_json JSONB NOT NULL DEFAULT '{}'::jsonb,
    fetched_at DOUBLE PRECISION NOT NULL,
    expires_at DOUBLE PRECISION NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_market_prices_crop_loc ON market_prices_cache (crop, location);
CREATE INDEX IF NOT EXISTS idx_market_prices_expires_at ON market_prices_cache (expires_at);

-- Lock down Supabase PostgREST public access (anon/authenticated roles).
-- The FastAPI server connects via DATABASE_URL (server-side Postgres role), which bypasses RLS.
ALTER TABLE users ENABLE ROW LEVEL SECURITY;
ALTER TABLE listings ENABLE ROW LEVEL SECURITY;
ALTER TABLE orders ENABLE ROW LEVEL SECURITY;
ALTER TABLE call_logs ENABLE ROW LEVEL SECURITY;
ALTER TABLE call_messages ENABLE ROW LEVEL SECURITY;
ALTER TABLE market_prices_cache ENABLE ROW LEVEL SECURITY;
