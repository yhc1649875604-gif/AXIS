BEGIN READ ONLY;
SELECT current_database(), current_user, to_regclass('agent.conversation_titles') AS target;
SELECT obj_description(c.oid,'pg_class') AS table_description, a.attname,
       format_type(a.atttypid,a.atttypmod) AS data_type, col_description(c.oid,a.attnum) AS description
FROM pg_class c JOIN pg_attribute a ON c.oid=a.attrelid
WHERE c.oid=to_regclass('agent.conversation_titles') AND a.attnum>0 AND NOT a.attisdropped ORDER BY a.attnum;
SELECT pg_get_constraintdef(oid) FROM pg_constraint WHERE conrelid=to_regclass('agent.conversation_titles');
COMMIT;
