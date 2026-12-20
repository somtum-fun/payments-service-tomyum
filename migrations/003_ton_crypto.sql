-- Direct on-chain TON and USDT (TON Jetton) payments: locked quote metadata and anti-replay tx hash.
ALTER TABLE donation_transactions
    MODIFY COLUMN provider ENUM('truemoney', 'promptpay', 'stripe', 'ton') NOT NULL,
    ADD COLUMN crypto_asset VARCHAR(16) NULL AFTER provider_reference,
    ADD COLUMN crypto_amount_units BIGINT UNSIGNED NULL AFTER crypto_asset,
    ADD COLUMN crypto_memo VARCHAR(64) NULL AFTER crypto_amount_units,
    ADD COLUMN crypto_expires_at DATETIME NULL AFTER crypto_memo,
    ADD COLUMN onchain_tx_hash VARCHAR(128) NULL AFTER crypto_expires_at,
    ADD UNIQUE KEY crypto_memo (crypto_memo),
    ADD UNIQUE KEY onchain_tx_hash (onchain_tx_hash);
