CREATE TABLE IF NOT EXISTS portal_account (
    name VARCHAR(64) PRIMARY KEY,
    password_hash VARCHAR(255) NOT NULL,
    role VARCHAR(24) NOT NULL,
    generation BIGINT UNSIGNED NOT NULL DEFAULT 0
) ENGINE=InnoDB;

CREATE TABLE IF NOT EXISTS portal_session (
    token_hash BINARY(32) PRIMARY KEY,
    account VARCHAR(64) NOT NULL,
    generation BIGINT UNSIGNED NOT NULL,
    created_us BIGINT UNSIGNED NOT NULL,
    seen_us BIGINT UNSIGNED NOT NULL,
    cube_session CHAR(36) NULL,
    KEY session_expiry (created_us),
    KEY session_account (account)
) ENGINE=InnoDB;

CREATE TABLE IF NOT EXISTS login_throttle (
    origin BINARY(32) PRIMARY KEY,
    window_start_us BIGINT UNSIGNED NOT NULL,
    attempts INT UNSIGNED NOT NULL,
    KEY throttle_expiry (window_start_us)
) ENGINE=InnoDB;
