-- TomYum-OSS / osu-web-tomyum store orders (BACKEND_MODE=tomyum): links a payment to store order id.
ALTER TABLE donation_transactions
    ADD COLUMN store_order_id BIGINT UNSIGNED NULL AFTER target_user_id,
    ADD KEY store_order (store_order_id);
