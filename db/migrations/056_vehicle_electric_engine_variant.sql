BEGIN;

ALTER TABLE vehicle_configurations
    DROP CONSTRAINT vehicle_configurations_engine_variant_check,
    ADD CONSTRAINT vehicle_configurations_engine_variant_check
        CHECK (engine_variant IN ('CNG', 'LNG', 'LPG', 'FLEX FUEL', 'ELECTRIC'));

INSERT INTO schema_migrations(version) VALUES ('056_vehicle_electric_engine_variant')
ON CONFLICT DO NOTHING;

COMMIT;
