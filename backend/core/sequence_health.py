"""Check generated primary keys before the primary API starts accepting writes."""

# Explicit IDs (e.g. COPY or a data migration) do not advance PostgreSQL
# sequences. Probe only indexed, single-column primary keys at startup. Other
# counters, such as activity job revisions, have their own allocation rules.
REPAIR_PRIMARY_KEYS = """
DO $$
DECLARE
    r record;
    high bigint;
    allocated bigint;
    called boolean;
BEGIN
    FOR r IN
        SELECT t.oid::regclass AS tbl, a.attname AS col, s.seqrelid::regclass AS seq
        FROM pg_sequence s
        JOIN pg_depend d ON d.objid = s.seqrelid AND d.classid = 'pg_class'::regclass
            AND d.refclassid = 'pg_class'::regclass AND d.deptype IN ('a', 'i')
        JOIN pg_class t ON t.oid = d.refobjid
        JOIN pg_attribute a ON a.attrelid = t.oid AND a.attnum = d.refobjsubid
        JOIN pg_index i ON i.indrelid = t.oid AND i.indisprimary
            AND i.indnkeyatts = 1 AND i.indkey[0] = a.attnum
        WHERE t.relnamespace = current_schema()::regnamespace
            AND s.seqincrement = 1 AND NOT s.seqcycle
        ORDER BY t.oid
    LOOP
        EXECUTE format('SELECT max(%I) FROM %s', r.col, r.tbl) INTO high;
        IF high IS NULL THEN CONTINUE; END IF;
        EXECUTE format('SELECT last_value, is_called FROM %s', r.seq) INTO allocated, called;
        IF high < allocated OR (high = allocated AND called) THEN CONTINUE; END IF;

        -- Recheck after blocking concurrent inserts. RESTART is transactional
        -- and invalidates cached allocations in other sessions.
        EXECUTE format('LOCK TABLE %s IN SHARE ROW EXCLUSIVE MODE', r.tbl);
        EXECUTE format('SELECT max(%I) FROM %s', r.col, r.tbl) INTO high;
        EXECUTE format('SELECT last_value, is_called FROM %s', r.seq) INTO allocated, called;
        IF high > allocated OR (high = allocated AND NOT called) THEN
            EXECUTE format('ALTER SEQUENCE %s RESTART WITH %s', r.seq, high + 1);
            RAISE LOG 'Advanced % past existing primary key %', r.seq, high;
        END IF;
    END LOOP;
END $$;
"""
