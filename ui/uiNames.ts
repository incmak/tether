// The UI usage log records control names, and a label such as `Pin ${title}` holds a user's name. For each aria-label
// and title on a page element that holds a value, the build adds data-ui-label or data-ui-title: the same label with
// "…" in place of each value ("Pin …"). The log reads that (src/uiUsage.ts). A value counts as a name unless it is
// known fixed text: a literal, a table of fixed words, a key label or a count.
import ts from 'typescript'
import type { Plugin } from 'vite'

const ATTRIBUTES: Record<string, string> = { 'aria-label': 'data-ui-label', title: 'data-ui-title' }
const FIXED_TABLES = /^(words|agentNames|\w*StateLabel|[A-Z][A-Z0-9_]+)$/
const PASSED_ON = /^(title|label|\w+Label)$/  // a component's prop: its caller decides what it holds

const printer = ts.createPrinter({ removeComments: true })
const literal = (value: string) => JSON.stringify(value).replace(/\u2028|\u2029/g, ' ')

export function withUiNames(code: string, file: string) {
  const source = ts.createSourceFile(file, code, ts.ScriptTarget.Latest, true, ts.ScriptKind.TSX)
  const text = (node: ts.Node) => `(${printer.printNode(ts.EmitHint.Unspecified, node, source).replace(/\s*\n\s*/g, ' ')})`
  /** "…" when the value has something to show, so an absent part stays absent. */
  const hidden = (node: ts.Node) => `(${text(node)} || ${text(node)} === 0 ? "…" : "")`

  /** Is this a fixed table, or a part of one? */
  function fromTable(node: ts.Expression) {
    while (ts.isPropertyAccessExpression(node) || ts.isElementAccessExpression(node)) node = node.expression
    return ts.isIdentifier(node) && FIXED_TABLES.test(node.text)
  }

  /** The declaration that a name means here: a const, or a function's parameter. */
  function declared(name: ts.Identifier) {
    const binds = (binding: ts.BindingName): boolean => ts.isIdentifier(binding) ? binding.text === name.text
      : binding.elements.some(element => ts.isBindingElement(element) && binds(element.name))
    for (let scope: ts.Node = name; scope.parent; scope = scope.parent) {
      if (ts.isFunctionLike(scope) && scope.parameters.some(parameter => binds(parameter.name))) {
        // SCREENS.map(({ label }) => ...): an entry of a fixed table.
        const call = scope.parent
        const entry = ts.isCallExpression(call) && ts.isPropertyAccessExpression(call.expression) && fromTable(call.expression.expression) && binds(scope.parameters[0].name)
        return { parameter: true, fixed: entry }
      }
      const statements = ts.isBlock(scope.parent) || ts.isSourceFile(scope.parent) ? scope.parent.statements : []
      for (const statement of statements) {
        if (!ts.isVariableStatement(statement)) continue
        for (const declaration of statement.declarationList.declarations) {
          // const { title } = PANELS[kind]
          if (binds(declaration.name)) return ts.isIdentifier(declaration.name) ? { initializer: declaration.initializer }
            : { fixed: !!declaration.initializer && fromTable(declaration.initializer) }
        }
      }
    }
    return {}
  }

  /** A hook belongs at the top of its component: a copy in the JSX runs it twice, or after an early return, and React
   * stops the page (React error 310). */
  const callsHook = (node: ts.Node): boolean => {
    if (ts.isCallExpression(node)) {
      const called = ts.isPropertyAccessExpression(node.expression) ? node.expression.name : node.expression
      if (ts.isIdentifier(called) && /^use($|[A-Z0-9])/.test(called.text)) return true
    }
    return !!ts.forEachChild(node, child => callsHook(child) || undefined)
  }

  /** Code for the fixed form of an expression. */
  function fixed(node: ts.Expression, seen = new Set<ts.Node>()): string {
    const next = (child: ts.Expression) => fixed(child, seen)
    if (ts.isStringLiteralLike(node)) return literal(node.text)
    if (ts.isNumericLiteral(node) || node.kind === ts.SyntaxKind.NullKeyword || node.kind === ts.SyntaxKind.FalseKeyword) return text(node)
    if (ts.isParenthesizedExpression(node) || ts.isAsExpression(node) || ts.isNonNullExpression(node)) return next(node.expression)
    if (ts.isTemplateExpression(node)) return `(${[literal(node.head.text), ...node.templateSpans.flatMap(span => [next(span.expression), literal(span.literal.text)])].filter(piece => piece !== '""').join(' + ')})`
    if (ts.isConditionalExpression(node)) return `(${text(node.condition)} ? ${next(node.whenTrue)} : ${next(node.whenFalse)})`
    if (ts.isBinaryExpression(node)) {
      const { left, right, operatorToken: { kind } } = node
      if (kind === ts.SyntaxKind.PlusToken) return `(${next(left)} + ${next(right)})`
      if (kind === ts.SyntaxKind.AmpersandAmpersandToken) return `(${text(left)} ? ${next(right)} : "")`
      if (kind === ts.SyntaxKind.BarBarToken) return `(${text(left)} ? ${next(left)} : ${next(right)})`
      if (kind === ts.SyntaxKind.QuestionQuestionToken) return `(${text(left)} != null ? ${next(left)} : ${next(right)})`
      return hidden(node)
    }
    if (ts.isArrayLiteralExpression(node)) return `[${node.elements.map(element => ts.isSpreadElement(element) ? `...Array.from(${text(element.expression)}, value => value ? "…" : value)` : next(element)).join(', ')}]`
    if (ts.isCallExpression(node) && ts.isPropertyAccessExpression(node.expression)) {
      const method = node.expression.name.text
      // join and filter keep their shape only on a list written here; another list is one name.
      let list: ts.Expression = node.expression.expression
      while (ts.isCallExpression(list) && ts.isPropertyAccessExpression(list.expression) && list.expression.name.text === 'filter') list = list.expression.expression
      if (method === 'trim' || (method === 'join' || method === 'filter') && ts.isArrayLiteralExpression(list)) return `${next(node.expression.expression)}.${method}(${node.arguments.map(text).join(', ')})`
    }
    if (ts.isCallExpression(node) && ts.isIdentifier(node.expression) && node.expression.text === 'keyLabel') return text(node)
    if (ts.isPropertyAccessExpression(node) || ts.isElementAccessExpression(node)) {
      if (ts.isPropertyAccessExpression(node) && node.name.text === 'length') return text(node)
      let root: ts.Expression = node
      while (ts.isPropertyAccessExpression(root) || ts.isElementAccessExpression(root)) root = root.expression
      return ts.isIdentifier(root) && FIXED_TABLES.test(root.text) ? text(node) : hidden(node)
    }
    if (ts.isIdentifier(node)) {
      if (node.text === 'undefined' || FIXED_TABLES.test(node.text)) return text(node)
      const { initializer, fixed: known } = declared(node)
      if (known) return text(node)
      if (!initializer || seen.has(initializer) || callsHook(initializer)) return hidden(node)
      seen.add(initializer)
      const form = fixed(initializer, seen)
      seen.delete(initializer)
      return form
    }
    return hidden(node)
  }

  const isStatic = (node: ts.Expression): boolean => ts.isStringLiteralLike(node) || ts.isIdentifier(node) && node.text === 'undefined'
    || ts.isConditionalExpression(node) && isStatic(node.whenTrue) && isStatic(node.whenFalse)

  const added: [number, string][] = []
  const visit = (node: ts.Node) => {
    if (ts.isJsxAttribute(node) && node.initializer && ts.isJsxExpression(node.initializer) && node.initializer.expression) {
      const element = node.parent.parent
      const attribute = ATTRIBUTES[node.name.getText(source)]
      const value = node.initializer.expression
      const passedOn = ts.isIdentifier(value) && PASSED_ON.test(value.text) && declared(value).parameter
      const named = node.parent.properties.some(other => ts.isJsxAttribute(other) && (other.name.getText(source) === 'data-ui' || other.name.getText(source) === attribute))
      if (attribute && /^[a-z]/.test(element.tagName.getText(source)) && !isStatic(value) && !passedOn && !named) added.push([node.end, ` ${attribute}={${fixed(value)}}`])
    }
    ts.forEachChild(node, visit)
  }
  visit(source)
  if (!added.length) return null
  // Each addition is one line, so line numbers stay as they are.
  return added.sort((a, b) => b[0] - a[0]).reduce((out, [at, add]) => out.slice(0, at) + add + out.slice(at), code)
}

export function uiNames(): Plugin {
  return {
    name: 'ui-names',
    enforce: 'pre',
    transform(code, id) {
      const file = id.split('?')[0]
      if (!file.includes('/src/') || !file.endsWith('.tsx') || file.endsWith('.test.tsx')) return null
      const out = withUiNames(code, file)
      return out === null ? null : { code: out, map: null }
    },
  }
}
