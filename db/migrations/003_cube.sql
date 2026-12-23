ALTER TABLE portal_account
  ADD COLUMN enabled BOOLEAN NOT NULL DEFAULT TRUE,
  ADD COLUMN issuer VARCHAR(160) NULL,
  ADD COLUMN subject CHAR(36) NULL,
  ADD COLUMN display_name VARCHAR(100) NULL,
  ADD UNIQUE KEY external_id(issuer,subject);

CREATE TABLE IF NOT EXISTS portal_grant (
  account VARCHAR(64) NOT NULL,
  identity_id CHAR(32) NOT NULL,
  PRIMARY KEY(account,identity_id)
) ENGINE=InnoDB;
CREATE TABLE IF NOT EXISTS portal_setting (
  id TINYINT PRIMARY KEY,
  registration BOOLEAN NOT NULL
) ENGINE=InnoDB;
INSERT IGNORE INTO portal_setting VALUES(1,FALSE);
