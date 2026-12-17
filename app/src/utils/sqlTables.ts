/**
 * Lightweight SQL table extraction.
 *
 * Pulls the table names referenced by a generated SQL query so the schema
 * canvas can highlight the tables (and the relations between them) the query
 * actually touches. This is intentionally a heuristic scanner — it does not
 * aim to be a full SQL parser.
 */

// Keywords that may directly follow FROM/JOIN/... and must never be treated
// as a table name or as a table alias.
const RESERVED = new Set([
  'select', 'from', 'where', 'group', 'order', 'having', 'limit', 'offset',
  'union', 'intersect', 'except', 'join', 'inner', 'left', 'right', 'full',
  'cross', 'outer', 'natural', 'lateral', 'on', 'using', 'as', 'and', 'or',
  'not', 'set', 'values', 'returning', 'with', 'distinct', 'into', 'window',
  'fetch', 'for', 'exists', 'case', 'when', 'then', 'else', 'end',
]);

// A quoted name, where a doubled delimiter stands for the character itself:
// "order""history", `a``b`, [a]]b].
const QUOTED = '"(?:""|[^"])*"|`(?:``|[^`])*`|\\[(?:\\]\\]|[^\\]])*\\]';
const BARE = '[A-Za-z_][\\w$]*';

// Optionally-qualified identifier: schema."table", `db`.`table`, [dbo].[table]
const IDENTIFIER =
  `(?:${BARE}|${QUOTED})(?:\\s*\\.\\s*(?:${BARE}|${QUOTED}))*`;

/** The name a single part spells: delimiters dropped, doubled ones decoded. */
const unquote = (part: string): string => {
  const close = { '"': '"', '`': '`', '[': ']' }[part[0]];
  if (!close) return part;
  return part.slice(1, -1).split(close + close).join(close);
};

// A single (possibly quoted) part of a qualified name. Quoted forms come first
// so that a dot inside quotes stays part of the same name.
const NAME_PART = new RegExp(`${QUOTED}|${BARE}`, 'g');

/**
 * Keep only the table part of a qualified name (`public.users` → `users`), and
 * whether it was quoted: a quoted name is an identifier even when it spells a
 * keyword, as in `FROM "order"`.
 */
const tablePart = (qualified: string): { name: string; quoted: boolean } => {
  const parts = qualified.match(NAME_PART) ?? [];
  const last = parts[parts.length - 1] ?? '';
  return { name: unquote(last), quoted: /^["`[]/.test(last) };
};

// Comments, string literals and quoted identifiers, matched in one left-to-right
// pass so that whichever starts first wins: `--` inside '...' or "..." is text,
// not a comment, and a quote inside a comment opens nothing.
const LEXICAL_SPAN = new RegExp(
  `'(?:''|[^'])*'|${QUOTED}|--[^\\n]*|\\/\\*[\\s\\S]*?\\*\\/`, 'g');

// Words a bracketed name may follow with no space between, as in FROM[dbo].[t].
const CLAUSE_WORDS = new Set([...RESERVED, 'update', 'table']);

/**
 * True when the `[` that ends `before` opens an array rather than a name:
 * `ARRAY['a', 'b']`, or a subscript such as `tags[1]` or `(expr)[1]`. Its
 * contents are then SQL like any other -- strings in it are strings, which
 * matters once one of them holds a `]`.
 */
const opensArray = (before: string): boolean => {
  if (/\barray\s*$/i.test(before)) return true;
  const adjacent = /(?:[A-Za-z_][\w$]*|[\])"`])$/.exec(before);
  return !!adjacent && !CLAUSE_WORDS.has(adjacent[0].toLowerCase());
};

/**
 * Lexes `sql` once into two copies of the same length, so offsets found in
 * one hold in the other. Both drop comments and empty string literals. In
 * `cleaned` quoted identifiers stay intact, to be read as names; in `masked`
 * they are blanked, so a scan for keywords and parentheses cannot be fooled by
 * a name such as `"from users"` or `"x)"`.
 */
const lex = (sql: string): { cleaned: string; masked: string } => {
  const span = new RegExp(LEXICAL_SPAN.source, 'g');
  let cleaned = '';
  let masked = '';
  let copied = 0;
  let match: RegExpExecArray | null;
  while ((match = span.exec(sql)) !== null) {
    const text = match[0];
    if (text.startsWith('[') && opensArray(sql.slice(0, match.index))) {
      // Not a name: carry on lexing from just inside the bracket.
      span.lastIndex = match.index + 1;
      continue;
    }
    const between = sql.slice(copied, match.index);
    cleaned += between;
    masked += between;
    if (text.startsWith("'")) {
      cleaned += "''";
      masked += "''";
    } else if (text.startsWith('--') || text.startsWith('/*')) {
      cleaned += ' ';
      masked += ' ';
    } else {
      cleaned += text;
      masked += ' '.repeat(text.length);
    }
    copied = match.index + text.length;
  }
  const rest = sql.slice(copied);
  return { cleaned: cleaned + rest, masked: masked + rest };
};

// Functions that use FROM as an argument separator rather than a table clause.
const FROM_ARG_FUNCTIONS = new Set(['extract', 'substring', 'trim', 'overlay']);

/**
 * True when the `FROM` at `index` belongs to a call such as
 * `EXTRACT(YEAR FROM ts)` or `TRIM(BOTH ' ' FROM name)`, where what follows is
 * a column rather than a table. `sql` must be quote-masked.
 */
const isFunctionArgumentFrom = (sql: string, index: number): boolean => {
  let depth = 0;

  // Walk back to the innermost unclosed `(` and look at the name before it.
  for (let i = index - 1; i >= 0; i -= 1) {
    const char = sql[i];
    if (char === ')') {
      depth += 1;
    } else if (char === '(') {
      if (depth === 0) {
        const callee = /([A-Za-z_][\w$]*)\s*$/.exec(sql.slice(0, i));
        return !!callee && FROM_ARG_FUNCTIONS.has(callee[1].toLowerCase());
      }
      depth -= 1;
    }
  }

  return false;
};

/**
 * Extracts the table names referenced by a SQL statement.
 * Returns unique names in the order they appear.
 */
export const extractTablesFromSQL = (sql: string): string[] => {
  if (!sql || !sql.trim()) return [];

  // Comments and string literals are gone from both copies, so they cannot
  // produce false matches. Keywords and parentheses are found in `masked`;
  // names are read from `cleaned`, where quoted ones are still intact.
  const { cleaned, masked } = lex(sql);

  const tables: string[] = [];
  const seen = new Set<string>();

  // CTE names are deliberately kept: a CTE may shadow a real table
  // (`WITH orders AS (SELECT * FROM public.orders) SELECT * FROM orders`), and
  // callers match the result against the schema, so a name that is not a table
  // simply never matches.
  const add = (qualified: string) => {
    const { name, quoted } = tablePart(qualified);
    const key = name.toLowerCase();
    if (!name || (!quoted && RESERVED.has(key)) || seen.has(key)) return;
    seen.add(key);
    tables.push(name);
  };

  const keywordRe = /\b(from|join|update|into)\b/gi;
  const referenceRe = new RegExp(`^\\s*(${IDENTIFIER})`, 'i');
  // An alias is a bare word or a quoted name (`AS "o"`, `[o]`). Only a bare
  // one can be a keyword in disguise; a quoted alias needs no space before it.
  const aliasRe = new RegExp(
    `^(?:\\s+as\\b)?\\s*(?:${QUOTED})|^\\s+(?:as\\s+)?(${BARE})`, 'i');

  let keyword: RegExpExecArray | null;
  while ((keyword = keywordRe.exec(masked)) !== null) {
    // Only `FROM` accepts a comma-separated list of tables.
    const acceptsList = keyword[1].toLowerCase() === 'from';
    if (acceptsList && isFunctionArgumentFrom(masked, keyword.index)) continue;
    let index = keywordRe.lastIndex;

    for (;;) {
      const reference = cleaned.slice(index).match(referenceRe);
      // A subquery or unexpected token — the inner FROM is picked up separately.
      if (!reference) break;

      index += reference[0].length;
      add(reference[1]);

      if (!acceptsList) break;

      const alias = cleaned.slice(index).match(aliasRe);
      if (alias && !(alias[1] && RESERVED.has(alias[1].toLowerCase()))) {
        index += alias[0].length;
      }

      const comma = cleaned.slice(index).match(/^\s*,/);
      if (!comma) break;
      index += comma[0].length;
    }
  }

  return tables;
};
