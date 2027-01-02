import js from '@eslint/js'
import globals from 'globals'
import reactHooks from 'eslint-plugin-react-hooks'
import reactRefresh from 'eslint-plugin-react-refresh'
import { defineConfig, globalIgnores } from 'eslint/config'

export default defineConfig([
  globalIgnores(['dist']),
  {
    files: ['**/*.{js,jsx}'],
    extends: [
      js.configs.recommended,
      reactHooks.configs.flat.recommended,
      reactRefresh.configs.vite,
    ],
    languageOptions: {
      ecmaVersion: 2020,
      globals: globals.browser,
      parserOptions: {
        ecmaVersion: 'latest',
        ecmaFeatures: { jsx: true },
        sourceType: 'module',
      },
    },
    rules: {
      'no-unused-vars': ['error', { varsIgnorePattern: '^[A-Z_]' }],
      'no-restricted-globals': ['error',
        ...['alert', 'confirm', 'prompt'].map((name) => ({
          name, message: 'Use an application modal instead of a browser-native dialog.',
        })),
      ],
      'no-restricted-properties': ['error',
        ...['window', 'globalThis', 'self'].flatMap((object) => (
          ['alert', 'confirm', 'prompt'].map((property) => ({
            object, property, message: 'Use an application modal instead of a browser-native dialog.',
          }))
        )),
      ],
    },
  },
])
