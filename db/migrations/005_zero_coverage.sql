-- Identical observed zero intervals share one list of identity IDs per batch.
CREATE TABLE IF NOT EXISTS zero_coverage (
    bucket_us BIGINT UNSIGNED NOT NULL,
    span_us BIGINT UNSIGNED NOT NULL,
    device_id VARCHAR(96) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
    metric_type TINYINT UNSIGNED NOT NULL,
    part BINARY(16) NOT NULL,
    valid_us BIGINT UNSIGNED NOT NULL,
    observations INT UNSIGNED NOT NULL,
    flags INT UNSIGNED NOT NULL,
    identity_ids JSON NOT NULL,
    PRIMARY KEY (bucket_us, device_id, metric_type, part, valid_us, observations, flags),
    CHECK (valid_us > 0 AND observations > 0 AND JSON_TYPE(identity_ids)='ARRAY')
) ENGINE=InnoDB;
