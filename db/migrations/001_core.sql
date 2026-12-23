CREATE TABLE IF NOT EXISTS identity (
    id CHAR(32) CHARACTER SET ascii COLLATE ascii_bin PRIMARY KEY,
    uid INT UNSIGNED NOT NULL,
    name VARCHAR(128) NOT NULL,
    first_us BIGINT UNSIGNED NOT NULL,
    last_us BIGINT UNSIGNED NOT NULL,
    state VARCHAR(24) NOT NULL,
    KEY identity_uid (uid, first_us)
) ENGINE=InnoDB;

CREATE TABLE IF NOT EXISTS identity_name (
    identity_id CHAR(32) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
    since_us BIGINT UNSIGNED NOT NULL,
    name VARCHAR(128) NOT NULL,
    PRIMARY KEY (identity_id, since_us)
) ENGINE=InnoDB;

CREATE TABLE IF NOT EXISTS gpu_device (
    id VARCHAR(96) CHARACTER SET ascii COLLATE ascii_bin PRIMARY KEY,
    vendor VARCHAR(24) NOT NULL,
    model VARCHAR(96) NOT NULL,
    pci VARCHAR(32) NOT NULL,
    capacity BIGINT UNSIGNED,
    first_us BIGINT UNSIGNED NOT NULL,
    last_us BIGINT UNSIGNED NOT NULL
) ENGINE=InnoDB;

CREATE TABLE IF NOT EXISTS gpu_capability (
    device_id VARCHAR(96) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
    revision CHAR(32) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
    first_us BIGINT UNSIGNED NOT NULL,
    last_us BIGINT UNSIGNED NOT NULL,
    details JSON NOT NULL,
    PRIMARY KEY (device_id, revision)
) ENGINE=InnoDB;

CREATE TABLE IF NOT EXISTS login_session (
    boot CHAR(36) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
    session_id VARCHAR(96) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
    identity_id CHAR(32) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
    start_us BIGINT UNSIGNED NOT NULL,
    end_us BIGINT UNSIGNED,
    confirmed_us BIGINT UNSIGNED NOT NULL,
    changed_us BIGINT UNSIGNED NOT NULL,
    kind VARCHAR(32) NOT NULL,
    source VARCHAR(32) NOT NULL,
    quality VARCHAR(32) NOT NULL,
    PRIMARY KEY (boot, session_id),
    KEY session_start (start_us),
    KEY session_identity (identity_id, start_us)
) ENGINE=InnoDB;

CREATE TABLE IF NOT EXISTS collection_config (
    revision CHAR(32) CHARACTER SET ascii COLLATE ascii_bin PRIMARY KEY,
    first_us BIGINT UNSIGNED NOT NULL,
    details JSON NOT NULL
) ENGINE=InnoDB;

CREATE TABLE IF NOT EXISTS applied_batch (
    id BINARY(16) PRIMARY KEY,
    created_us BIGINT UNSIGNED NOT NULL,
    KEY batch_created (created_us)
) ENGINE=InnoDB;

CREATE TABLE IF NOT EXISTS metric (
    bucket_us BIGINT UNSIGNED NOT NULL,
    span_us BIGINT UNSIGNED NOT NULL,
    identity_id CHAR(32) CHARACTER SET ascii COLLATE ascii_bin NOT NULL DEFAULT '',
    device_id VARCHAR(96) CHARACTER SET ascii COLLATE ascii_bin NOT NULL DEFAULT '',
    metric_type TINYINT UNSIGNED NOT NULL,
    part BINARY(16) NOT NULL,
    integral DECIMAL(38,0),
    valid_us BIGINT UNSIGNED NOT NULL,
    low_value BIGINT UNSIGNED,
    high_value BIGINT UNSIGNED,
    observations INT UNSIGNED NOT NULL,
    flags INT UNSIGNED NOT NULL,
    PRIMARY KEY (bucket_us, identity_id, device_id, metric_type, part),
    KEY metric_identity (identity_id, bucket_us),
    KEY metric_device (device_id, bucket_us)
) ENGINE=InnoDB;

CREATE TABLE IF NOT EXISTS provider_health (
    bucket_us BIGINT UNSIGNED NOT NULL,
    span_us BIGINT UNSIGNED NOT NULL,
    provider VARCHAR(24) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
    part BINARY(16) NOT NULL,
    revision CHAR(32) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
    success_count INT UNSIGNED NOT NULL,
    error_count INT UNSIGNED NOT NULL,
    latency_max_us BIGINT UNSIGNED NOT NULL,
    covered_us BIGINT UNSIGNED NOT NULL,
    flags INT UNSIGNED NOT NULL,
    PRIMARY KEY (bucket_us, provider, part)
) ENGINE=InnoDB;
