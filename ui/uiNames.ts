import { relative, sep } from 'node:path'
import ts from 'typescript'
import type { Plugin } from 'vite'

// B120: give each label that the code builds from values a fixed name for the UI usage log. In aria-label, title and
// *label attributes, `Pin ${paneTitle(pane)}` becomes uiName(`Pin ${paneTitle(pane)}`, `Pin ${'…'}`) (src/uiName.ts).
// A value keeps its text only when the code proves that it is fixed: a literal, a constant, a count. A bare value
// (title={chat.title}) is hidden when its name says it holds a name; other bare values (label={label}) pass through,
// because the caller that built them is wrapped.
const ATTRIBUTE = /^(aria-label|title|label|\w+Label)$/
const NAME_LIKE = /(title|name|text|path|url|alt|cwd)$|^(helperLabel|waitingSummary|cronSummary)$/i
const FIXED_TABLES = /^(words|agentNames|[A-Z][A-Z0-9_]+)$/
const HIDDEN = "'…'"
const NONE = 'void 0'

const lastName = (node: ts.Expression): string => ts.isIdentifier(node) ? node.text : ts.isPropertyAccessExpression(node) ? node.name.text : ts.isCallExpression(node) ? lastName(node.expression) : ''
const rootName = (node: ts.Expression): string => ts.isIdentifier(node) ? node.text : ts.isPropertyAccessExpression(node) || ts.isElementAccessExpression(node) ? rootName(node.expression) : ''
const unwrap = (node: ts.Expression): ts.Expression => ts.isParenthesizedExpression(node) || ts.isAsExpression(node) || ts.isNonNullExpression(node) ? unwrap(node.expression) : node
const isEmpty = (node: ts.Expression) => node.kind === ts.SyntaxKind.NullKeyword || node.kind === ts.SyntaxKind.FalseKeyword || (ts.isIdentifier(node) && node.text === 'undefined')
function isLiteral(node: ts.Expression): boolean {
  const value = unwrap(node)
  if (ts.isStringLiteralLike(value) || ts.isNumericLiteral(value) || isEmpty(value)) return true
  return ts.isConditionalExpression(value) && isLiteral(value.whenTrue) && isLiteral(value.whenFalse)
}

/** The `const name = …` that the identifier refers to, searching its own scope outwards. */
function declared(identifier: ts.Identifier): ts.Expression | undefined {
  for (let scope: ts.Node = identifier.parent; scope; scope = scope.parent) {
    if (!ts.isBlock(scope) && !ts.isSourceFile(scope)) continue
    for (const statement of scope.statements) {
      if (!ts.isVariableStatement(statement)) continue
      const found = statement.declarationList.declarations.find(item => ts.isIdentifier(item.name) && item.name.text === identifier.text)
      if (found) return found.initializer
    }
  }
}

const bindsName = (binding: ts.BindingName, name: string): boolean => ts.isIdentifier(binding) ? binding.text === name
  : binding.elements.some(element => ts.isBindingElement(element) && bindsName(element.name, name))
/** A component's own prop: a function parameter, not a local value. */
function isProp(identifier: ts.Identifier) {
  if (declared(identifier)) return false
  for (let scope: ts.Node = identifier.parent; scope; scope = scope.parent) {
    if (ts.isFunctionLike(scope) && scope.parameters.some(parameter => bindsName(parameter.name, identifier.text))) return true
  }
  return false
}

/** array.join(…) or array.filter(Boolean).join(…) on an array literal: the items and the rest of the call chain. */
function joined(node: ts.Expression) {
  if (!ts.isCallExpression(node) || !ts.isPropertyAccessExpression(node.expression) || node.expression.name.text !== 'join') return
  let array: ts.Expression = node.expression.expression
  if (ts.isCallExpression(array) && ts.isPropertyAccessExpression(array.expression) && array.expression.name.text === 'filter') array = array.expression.expression
  if (!ts.isArrayLiteralExpression(array)) return
  return { items: array.elements, rest: node.getText().slice(array.getEnd() - node.getStart()) }
}

/** Code for the fixed form of a value that is part of a label. */
function part(node: ts.Expression): string {
  const value = unwrap(node)
  if (isLiteral(value)) return value.getText()
  if (ts.isTemplateExpression(value)) {
    return value.head.getText().slice(0, -2) + value.templateSpans.map(span => '${' + part(span.expression) + '}' + span.literal.getText().slice(1).replace(/(\$\{|`)$/, '')).join('') + '`'
  }
  if (ts.isConditionalExpression(value)) return `(${value.condition.getText()} ? ${part(value.whenTrue)} : ${part(value.whenFalse)})`
  if (ts.isBinaryExpression(value)) {
    const left = value.left.getText(), operator = value.operatorToken.kind
    if (operator === ts.SyntaxKind.AmpersandAmpersandToken) return `((${left}) ? ${part(value.right)} : '')`
    if (operator === ts.SyntaxKind.BarBarToken) return `((${left}) ? ${part(value.left)} : ${part(value.right)})`
    if (operator === ts.SyntaxKind.QuestionQuestionToken) return `((${left}) != null ? ${part(value.left)} : ${part(value.right)})`
    if (operator === ts.SyntaxKind.PlusToken) return `(${part(value.left)} + ${part(value.right)})`
  }
  if (ts.isPropertyAccessExpression(value) && value.name.text === 'length') return value.getText()
  if (ts.isCallExpression(value) && lastName(value) === 'keyLabel') return value.getText()
  if (FIXED_TABLES.test(rootName(value))) return value.getText()
  if (ts.isIdentifier(value)) { const from = declared(value); if (from && isLiteral(from)) return value.getText() }
  const list = joined(value)
  if (list) return `[${list.items.map(item => ts.isSpreadElement(item) ? HIDDEN : part(item)).join(', ')}]${list.rest}`
  return HIDDEN
}

/** Code for the fixed form of a whole label, or NONE when the label needs none. */
export function fixedForm(node: ts.Expression): string {
  const value = unwrap(node)
  if (isLiteral(value)) return NONE
  if (ts.isTemplateExpression(value) || joined(value) || (ts.isBinaryExpression(value) && value.operatorToken.kind === ts.SyntaxKind.PlusToken)) return part(value)
  const branches = (first: string, then: string, other: string) => then === NONE && other === NONE ? NONE : `(${first} ? ${then} : ${other})`
  if (ts.isConditionalExpression(value)) return branches(value.condition.getText(), fixedForm(value.whenTrue), fixedForm(value.whenFalse))
  if (ts.isBinaryExpression(value)) {
    const left = value.left.getText(), operator = value.operatorToken.kind
    if (operator === ts.SyntaxKind.AmpersandAmpersandToken) return branches(`(${left})`, fixedForm(value.right), NONE)
    if (operator === ts.SyntaxKind.BarBarToken) return branches(`(${left})`, fixedForm(value.left), fixedForm(value.right))
    if (operator === ts.SyntaxKind.QuestionQuestionToken) return branches(`(${left}) != null`, fixedForm(value.left), fixedForm(value.right))
  }
  // A title or label prop passes through: the caller's attribute has its fixed form.
  if (ts.isIdentifier(value) && ATTRIBUTE.test(value.text) && isProp(value)) return NONE
  return NAME_LIKE.test(lastName(value)) ? HIDDEN : NONE
}

const builds = (node: ts.Expression) => { const value = unwrap(node); return ts.isTemplateExpression(value) || ts.isConditionalExpression(value) || ts.isBinaryExpression(value) || !!joined(value) }

/** The source with each built label wrapped, or null when it has none. Only inserts on a line, so line numbers stay. */
export function withUiNames(code: string, file: string, from: string): string | null {
  const source = ts.createSourceFile(file, code, ts.ScriptTarget.Latest, true, ts.ScriptKind.TSX)
  const targets = new Set<ts.Expression>()
  const visit = (node: ts.Node) => {
    if (ts.isJsxAttribute(node) && ATTRIBUTE.test(node.name.getText()) && node.initializer && ts.isJsxExpression(node.initializer) && node.initializer.expression) {
      let target = node.initializer.expression
      const value = unwrap(target)
      if (ts.isIdentifier(value)) { const found = declared(value); if (found && builds(found)) target = found }
      targets.add(target)
    }
    ts.forEachChild(node, visit)
  }
  visit(source)
  const inserts: [number, number, string][] = []
  for (const target of targets) {
    const fixed = fixedForm(target)
    if (fixed === NONE || fixed === target.getText()) continue
    inserts.push([target.getStart(), 0, '__uiName('], [target.getEnd(), 1, `, ${fixed.replace(/\n\s*/g, ' ')})`])
  }
  if (!inserts.length) return null
  // From the end, so each position still holds. At one position an end goes before the next start.
  inserts.sort((a, b) => b[0] - a[0] || a[1] - b[1])
  let out = code
  for (const [at, , text] of inserts) out = out.slice(0, at) + text + out.slice(at)
  return `import { uiName as __uiName } from '${from}'; ${out}`
}

export function uiNames(): Plugin {
  let root = ''
  return {
    name: 'ui-names',
    enforce: 'pre',
    configResolved(config) { root = config.root },
    transform(code, id) {
      const path = relative(root, id.split('?')[0]).split(sep).join('/')
      if (!path.startsWith('src/') || !path.endsWith('.tsx') || /\.test\./.test(path)) return null
      const out = withUiNames(code, id, '/src/uiName')
      return out === null ? null : { code: out, map: null }
    },
  }
}
