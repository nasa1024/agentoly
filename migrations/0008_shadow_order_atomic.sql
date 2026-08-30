BEGIN;

ALTER TABLE shadow.orders
ADD COLUMN IF NOT EXISTS intent_id uuid;

DO $$
DECLARE
    local_order_id_type text;
BEGIN
    IF EXISTS (
        SELECT 1
        FROM shadow.orders
        WHERE intent->>'intent_id' IS NULL
           OR intent->>'intent_id' !~* '^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$'
    ) THEN
        RAISE EXCEPTION
            'SHADOW_ORDER_MIGRATION_ORPHAN: invalid or missing intent_id in shadow.orders.intent';
    END IF;

    IF EXISTS (
        SELECT 1
        FROM shadow.orders
        WHERE intent_id IS NOT NULL
          AND intent_id <> (intent->>'intent_id')::uuid
    ) THEN
        RAISE EXCEPTION
            'SHADOW_ORDER_MIGRATION_CONFLICT: intent_id column does not match intent payload';
    END IF;

    UPDATE shadow.orders
    SET intent_id = (intent->>'intent_id')::uuid
    WHERE intent_id IS NULL;

    -- The legacy writer put intent_id into local_order_id. Only repair rows that have one
    -- unambiguous managed-order counterpart and whose immutable order fields all agree.
    -- Any partial/orphan history aborts the migration instead of blessing inconsistent state.
    IF EXISTS (
        SELECT 1
        FROM shadow.orders AS shadow_order
        LEFT JOIN agent_poly.orders AS managed
          ON managed.intent_id = shadow_order.intent_id
        WHERE managed.local_order_id IS NULL
           OR managed.platform_order_id IS DISTINCT FROM shadow_order.platform_order_id
           OR managed.condition_id IS DISTINCT FROM shadow_order.condition_id
           OR managed.token_id IS DISTINCT FROM shadow_order.token_id
           OR managed.side IS DISTINCT FROM shadow_order.side
           OR managed.price IS DISTINCT FROM shadow_order.price
           OR managed.quantity IS DISTINCT FROM shadow_order.quantity
           OR (shadow_order.intent->>'strategy_id')::uuid IS DISTINCT FROM managed.strategy_id
           OR (shadow_order.intent->>'condition_id') IS DISTINCT FROM managed.condition_id
           OR (shadow_order.intent->>'token_id') IS DISTINCT FROM managed.token_id
           OR (shadow_order.intent->>'side') IS DISTINCT FROM managed.side
           OR CASE shadow_order.state
                WHEN 'LIVE' THEN managed.status <> 'LIVE'
                WHEN 'PARTIAL' THEN managed.status <> 'PARTIAL'
                WHEN 'FILLED' THEN managed.status <> 'FILLED'
                WHEN 'CANCELLED' THEN managed.status <> 'CANCELLED'
                ELSE true
              END
    ) THEN
        RAISE EXCEPTION
            'SHADOW_ORDER_MIGRATION_ORPHAN: shadow and managed order history is not one-to-one';
    END IF;

    IF EXISTS (
        SELECT 1
        FROM agent_poly.orders AS managed
        LEFT JOIN shadow.orders AS shadow_order
          ON shadow_order.intent_id = managed.intent_id
        WHERE managed.status IN (
                'PENDING','LIVE','PARTIAL','FILLED','CANCEL_PENDING','CANCELLED','UNKNOWN'
              )
          AND shadow_order.shadow_order_id IS NULL
    ) THEN
        RAISE EXCEPTION
            'SHADOW_ORDER_MIGRATION_ORPHAN: managed order has no shadow counterpart';
    END IF;

    IF EXISTS (
        SELECT 1
        FROM agent_poly.loss_budget_reservations AS reservation
        LEFT JOIN agent_poly.orders AS managed
          ON managed.intent_id = reservation.intent_id
        WHERE managed.local_order_id IS NULL
           OR managed.side <> 'BUY'
           OR CASE reservation.state
                WHEN 'RESERVED' THEN
                    managed.status NOT IN ('LIVE','PARTIAL')
                    OR managed.reserved_loss_pusd <> reservation.amount_pusd
                    OR managed.reserved_loss_pusd <= 0
                WHEN 'CONSUMED' THEN
                    managed.status <> 'FILLED'
                    OR managed.reserved_loss_pusd <> 0
                    OR reservation.amount_pusd <> managed.max_loss_pusd
                WHEN 'RELEASED' THEN
                    managed.status NOT IN ('CANCELLED','REJECTED')
                    OR managed.reserved_loss_pusd <> 0
                ELSE true
              END
    ) THEN
        RAISE EXCEPTION
            'SHADOW_ORDER_MIGRATION_ORPHAN: reservation and managed BUY history disagree';
    END IF;

    IF EXISTS (
        SELECT 1
        FROM agent_poly.orders AS managed
        LEFT JOIN agent_poly.loss_budget_reservations AS reservation
          ON reservation.intent_id = managed.intent_id
        WHERE managed.side = 'BUY'
          AND managed.status IN ('LIVE','PARTIAL','FILLED','CANCELLED')
          AND reservation.intent_id IS NULL
    ) THEN
        RAISE EXCEPTION
            'SHADOW_ORDER_MIGRATION_ORPHAN: accepted managed BUY has no reservation history';
    END IF;

    SELECT data_type
    INTO local_order_id_type
    FROM information_schema.columns
    WHERE table_schema = 'shadow'
      AND table_name = 'orders'
      AND column_name = 'local_order_id';

    IF local_order_id_type = 'text' THEN
        UPDATE shadow.orders AS shadow_order
        SET local_order_id = managed.local_order_id::text
        FROM agent_poly.orders AS managed
        WHERE managed.intent_id = shadow_order.intent_id;

        ALTER TABLE shadow.orders
        ALTER COLUMN local_order_id TYPE uuid USING local_order_id::uuid;
    ELSIF local_order_id_type = 'uuid' THEN
        UPDATE shadow.orders AS shadow_order
        SET local_order_id = managed.local_order_id
        FROM agent_poly.orders AS managed
        WHERE managed.intent_id = shadow_order.intent_id;
    ELSE
        RAISE EXCEPTION
            'SHADOW_ORDER_MIGRATION_CONFLICT: unsupported local_order_id type %',
            local_order_id_type;
    END IF;
END
$$;

ALTER TABLE shadow.orders
ALTER COLUMN intent_id SET NOT NULL;

DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint
        WHERE conrelid = 'agent_poly.orders'::regclass
          AND conname = 'uq_orders_local_intent_mapping'
    ) THEN
        ALTER TABLE agent_poly.orders
        ADD CONSTRAINT uq_orders_local_intent_mapping UNIQUE(local_order_id, intent_id);
    END IF;

    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint
        WHERE conrelid = 'shadow.orders'::regclass
          AND conname = 'uq_shadow_orders_intent_id'
    ) THEN
        ALTER TABLE shadow.orders
        ADD CONSTRAINT uq_shadow_orders_intent_id UNIQUE(intent_id);
    END IF;

    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint
        WHERE conrelid = 'shadow.orders'::regclass
          AND conname = 'fk_shadow_orders_managed_mapping'
    ) THEN
        ALTER TABLE shadow.orders
        ADD CONSTRAINT fk_shadow_orders_managed_mapping
        FOREIGN KEY(local_order_id, intent_id)
        REFERENCES agent_poly.orders(local_order_id, intent_id);
    END IF;

    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint
        WHERE conrelid = 'shadow.orders'::regclass
          AND conname = 'ck_shadow_orders_intent_payload_id'
    ) THEN
        ALTER TABLE shadow.orders
        ADD CONSTRAINT ck_shadow_orders_intent_payload_id
        CHECK ((intent->>'intent_id')::uuid = intent_id);
    END IF;

    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint
        WHERE conrelid = 'agent_poly.loss_budget_reservations'::regclass
          AND conname = 'fk_loss_reservations_managed_intent'
    ) THEN
        ALTER TABLE agent_poly.loss_budget_reservations
        ADD CONSTRAINT fk_loss_reservations_managed_intent
        FOREIGN KEY(intent_id) REFERENCES agent_poly.orders(intent_id);
    END IF;
END
$$;

INSERT INTO agent_poly.schema_migrations(version)
VALUES ('0008_shadow_order_atomic')
ON CONFLICT (version) DO NOTHING;

COMMIT;
