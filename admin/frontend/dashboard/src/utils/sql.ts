const clauses =
  /\s*\b(FROM|WHERE|GROUP BY|ORDER BY|HAVING|LIMIT|UNION|SET|VALUES|(?:LEFT |RIGHT |INNER |OUTER )?JOIN|FOR UPDATE)\b/gi

const conditions = /\s+\b(AND|OR)\b/gi

const quoted = /('(?:[^'\\]|\\.|'')*'|"(?:[^"\\]|\\.)*"|`[^`]*`)/

export const formatSql = (sql: string): string =>
  sql
    .trim()
    .split(quoted)
    .map((part, index) =>
      index % 2
        ? part
        : part.replace(/\s+/g, ' ').replace(clauses, '\n$1').replace(conditions, '\n  $1'),
    )
    .join('')
    .trim()
