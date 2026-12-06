-- Instantiate one recipe as a check row: validate the parameters, apply
-- defaults, and fill ${name} placeholders. Parameters: $recipe (one recipe
-- object of recipes.json as JSON text), $params (JSON object or NULL),
-- $check_id. Returns one row: params, args, transform_sql. In args, a string
-- that is exactly "${name}" becomes the JSON value; ${name} inside a longer
-- string becomes its text. In transform_sql, ${name} becomes a SQL literal.
WITH
r AS (
  SELECT CAST($recipe AS JSON) AS recipe, CAST(coalesce($params, '{}') AS JSON) AS given
),
spec AS (
  SELECT unnest(json_keys(recipe, '$.params')) AS name FROM r
),
named AS (
  SELECT
    s.name,
    json_extract(r.recipe, '$.params."' || s.name || '"') AS spec,
    json_extract(r.given, '$."' || s.name || '"') AS given_value
  FROM spec s, r
),
resolved AS (
  SELECT name, spec, coalesce(given_value, json_extract(spec, '$.default')) AS value FROM named
),
problems AS (
  SELECT 'unknown parameter ' || k AS problem
  FROM (SELECT unnest(json_keys(given)) AS k FROM r) g
  WHERE k NOT IN (SELECT name FROM spec)
  UNION ALL
  SELECT 'parameter ' || name || ' is required' FROM resolved
  WHERE value IS NULL OR json_type(value) = 'NULL'
  UNION ALL
  SELECT 'parameter ' || name || ' must be one of ' || CAST(json_extract(spec, '$.enum') AS VARCHAR)
  FROM resolved
  WHERE json_extract(spec, '$.enum') IS NOT NULL
    AND NOT list_contains(
      CAST(json_extract(spec, '$.enum[*]') AS VARCHAR[]), CAST(value AS VARCHAR))
  UNION ALL
  SELECT 'parameter ' || name || ' must be ' || (spec->>'$.type') FROM resolved
  WHERE (spec->>'$.type' = 'string' AND json_type(value) <> 'VARCHAR')
     OR (spec->>'$.type' = 'integer' AND json_type(value) NOT IN ('UBIGINT', 'BIGINT'))
     OR (spec->>'$.type' = 'boolean' AND json_type(value) <> 'BOOLEAN')
),
vals AS (
  SELECT coalesce(to_json(map(list(name), list(value))), CAST('{}' AS JSON)) AS params
  FROM resolved
),
literal AS (
  -- SQL literal and plain text of each value.
  SELECT
    name,
    CASE json_type(value)
      WHEN 'VARCHAR' THEN '''' || replace(value ->> '$', '''', '''''') || ''''
      WHEN 'NULL' THEN 'NULL'
      ELSE CAST(value AS VARCHAR)
    END AS sql_text,
    CASE json_type(value) WHEN 'VARCHAR' THEN value ->> '$' ELSE CAST(value AS VARCHAR) END AS plain,
    CAST(value AS VARCHAR) AS json_text
  FROM resolved
),
rendered AS (
  SELECT
    list_reduce(
      [{name: 'check_id', sql_text: '''' || replace($check_id, '''', '''''') || ''''}]
        || coalesce((SELECT list({name: name, sql_text: sql_text}) FROM literal), []),
      (acc, item) -> {name: acc.name, sql_text: replace(acc.sql_text, '${' || item.name || '}', item.sql_text)},
      {name: '', sql_text: r.recipe ->> '$.transform_sql'}
    ).sql_text AS transform_sql,
    list_reduce(
      coalesce((SELECT list({name: name, json_text: json_text, plain: plain}) FROM literal), []),
      (acc, item) -> {
        name: acc.name,
        json_text: replace(
          replace(acc.json_text, '"${' || item.name || '}"', item.json_text),
          '${' || item.name || '}',
          substr(CAST(to_json(item.plain) AS VARCHAR), 2, length(CAST(to_json(item.plain) AS VARCHAR)) - 2)
        ),
        plain: acc.plain
      },
      {name: '', json_text: CAST(r.recipe -> '$.args' AS VARCHAR), plain: ''}
    ).json_text AS args
  FROM r
)
SELECT
  CASE WHEN (SELECT count(*) FROM problems) > 0
       THEN error((SELECT string_agg(problem, '; ') FROM problems)) END AS failed,
  (SELECT params FROM vals) AS params,
  CAST(rendered.args AS JSON) AS args,
  rendered.transform_sql
FROM rendered;
