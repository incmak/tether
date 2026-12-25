import js from '@eslint/js'
import globals from 'globals'
import reactHooks from 'eslint-plugin-react-hooks'
import reactRefresh from 'eslint-plugin-react-refresh'
import tseslint from 'typescript-eslint'

export default tseslint.config(
  { ignores: ['dist', 'dist-v2'] },
  {
    extends: [js.configs.recommended, ...tseslint.configs.recommended],
    files: ['**/*.{ts,tsx}'],
    languageOptions: {
      ecmaVersion: 2020,
      globals: globals.browser,
    },
    plugins: {
      'react-hooks': reactHooks,
      'react-refresh': reactRefresh,
    },
    rules: {
      ...reactHooks.configs.recommended.rules,
      'react-refresh/only-export-components': [
        'warn',
        { allowConstantExport: true },
      ],
    },
  },
  {
    // Tether v2: rules that stop the usual mistakes of generated code. Types are checked, unions are exhaustive.
    extends: [...tseslint.configs.strictTypeChecked],
    files: ['src/v2/**/*.{ts,tsx}'],
    languageOptions: { parserOptions: { project: './src/v2/tsconfig.json', tsconfigRootDir: import.meta.dirname } },
    linterOptions: { reportUnusedDisableDirectives: 'error' },
    rules: {
      '@typescript-eslint/switch-exhaustiveness-check': ['error', { allowDefaultCaseForExhaustiveSwitch: false, requireDefaultForNonUnion: true }],
      '@typescript-eslint/restrict-template-expressions': ['error', { allowNumber: true }],
      '@typescript-eslint/no-confusing-void-expression': ['error', { ignoreArrowShorthand: true }],
      '@typescript-eslint/consistent-type-assertions': ['error', { assertionStyle: 'never' }],
      'max-lines': ['error', { max: 300, skipBlankLines: true }],
      complexity: ['error', 16],
      eqeqeq: 'error',
      'no-restricted-globals': ['error', { name: 'fetch', message: 'Use request() in wire.ts.' }, { name: 'EventSource', message: 'Only wire.ts opens the stream.' }],
      'no-restricted-imports': ['error', { patterns: [{ group: ['../*', '!../schemes', '!../keyboardState', '!../notChecked'], message: 'v2 shares only small files without state with v1.' }] }],
      'react-refresh/only-export-components': 'off',
    },
  },
  {
    // The server and the page have the same SHAPE, so what arrives on the wire has the generated types.
    files: ['src/v2/wire.ts'],
    rules: { '@typescript-eslint/consistent-type-assertions': 'off', 'no-restricted-globals': 'off', '@typescript-eslint/no-unsafe-type-assertion': 'off' },
  },
)
