
-- GATE-X PostgreSQL Database Schema
-- Migration: 001_initial
-- Description: Initial persistent configuration schema

-- ==================================================
-- 1. Services
-- ==================================================

CREATE TABLE services (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL UNIQUE,
    description TEXT NOT NULL DEFAULT '',
    enabled BOOLEAN NOT NULL DEFAULT TRUE,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),

    CONSTRAINT services_name_length
        CHECK (char_length(name) BETWEEN 1 AND 100)
);

-- ==================================================
-- 2. Routes
-- ==================================================

CREATE TABLE routes (
    id TEXT PRIMARY KEY,
    service_id TEXT NOT NULL
        REFERENCES services(id) ON DELETE CASCADE,
    path_prefix TEXT NOT NULL,
    methods TEXT[] NOT NULL
        DEFAULT ARRAY['GET', 'POST', 'PATCH', 'DELETE'],
    required_scope TEXT,
    rate_limit_per_minute INTEGER NOT NULL DEFAULT 100,
    timeout_seconds DOUBLE PRECISION NOT NULL DEFAULT 5.0,
    strip_prefix BOOLEAN NOT NULL DEFAULT FALSE,
    auth_required BOOLEAN NOT NULL DEFAULT TRUE,
    enabled BOOLEAN NOT NULL DEFAULT TRUE,

    CONSTRAINT routes_valid_prefix
        CHECK (LEFT(path_prefix, 1) = '/'),

    CONSTRAINT routes_valid_methods
        CHECK (cardinality(methods) > 0),

    CONSTRAINT routes_positive_rate_limit
        CHECK (rate_limit_per_minute > 0),

    CONSTRAINT routes_positive_timeout
        CHECK (
            timeout_seconds > 0
            AND timeout_seconds < 'Infinity'::DOUBLE PRECISION
        )
);

CREATE INDEX idx_routes_service_id
    ON routes(service_id);

CREATE INDEX idx_routes_enabled_prefix
    ON routes(path_prefix)
    WHERE enabled = TRUE;

-- ==================================================
-- 3. Upstreams
-- ==================================================

CREATE TABLE upstreams (
    id TEXT PRIMARY KEY,
    service_id TEXT NOT NULL
        REFERENCES services(id) ON DELETE CASCADE,
    url TEXT NOT NULL,
    weight INTEGER NOT NULL DEFAULT 1,
    health_path TEXT NOT NULL DEFAULT '/health',
    enabled BOOLEAN NOT NULL DEFAULT TRUE,

    CONSTRAINT upstreams_valid_weight
        CHECK (weight BETWEEN 1 AND 100)
);

CREATE INDEX idx_upstreams_service_id
    ON upstreams(service_id);

-- ==================================================
-- 4. API Keys
-- ==================================================

CREATE TABLE api_keys (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    key_hash TEXT NOT NULL UNIQUE,
    scopes TEXT[] NOT NULL DEFAULT ARRAY[]::TEXT[],
    expires_at TIMESTAMPTZ,
    revoked BOOLEAN NOT NULL DEFAULT FALSE,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),

    CONSTRAINT api_keys_name_length
        CHECK (char_length(name) BETWEEN 1 AND 100)
);

CREATE INDEX idx_api_keys_expiration
    ON api_keys(expires_at)
    WHERE revoked = FALSE;

-- ==================================================
-- 5. Configuration Version History
-- ==================================================

CREATE TABLE config_versions (
    version BIGINT PRIMARY KEY,
    snapshot JSONB NOT NULL,
    operation TEXT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),

    CONSTRAINT config_versions_positive_version
        CHECK (version > 0),

    CONSTRAINT config_versions_valid_snapshot
        CHECK (jsonb_typeof(snapshot) = 'object')
);

CREATE INDEX idx_config_versions_created_at
    ON config_versions(created_at DESC);

-- Initial empty configuration

INSERT INTO config_versions (
    version,
    snapshot,
    operation
)
VALUES (
    1,
    '{
        "version": 1,
        "services": {},
        "routes": {},
        "upstreams": {},
        "api_keys": {}
    }'::JSONB,
    'initial_configuration'
);
