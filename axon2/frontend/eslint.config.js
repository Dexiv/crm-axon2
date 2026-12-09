// Правила линтера фронтенда (ТЗ роли R5, разделы 6.11 и R5-30-01).
//
// Три группы правил здесь не стилистические, а защитные, и ослаблять их нельзя
// без решения уровня ADR:
//
// * `jsx-a11y` — доступность. Критерий 30.8 требует, чтобы формы проходились с
//   клавиатуры, а ошибки стояли рядом с полями. Линтер ловит часть этого на
//   месте: подпись без поля, обработчик нажатия на элементе, который нельзя
//   получить табуляцией, пропущенные роли;
// * запрет `eval`, `new Function` и `dangerouslySetInnerHTML` — текст клиента и
//   ответы ассистента это недоверенный ввод (АИ-12). Он выводится только как
//   текст, иначе внедрение разметки в сообщение становится внедрением кода;
// * `react-hooks/exhaustive-deps` как ошибка, а не предупреждение. Забытая
//   зависимость в подписке на канал даёт подписку на устаревший диалог: ошибка
//   не видна, пока не переключишься между диалогами.

import js from "@eslint/js";
import globals from "globals";
import tseslint from "typescript-eslint";
import reactHooks from "eslint-plugin-react-hooks";
import jsxA11y from "eslint-plugin-jsx-a11y";

export default tseslint.config(
  { ignores: ["dist", "node_modules", "coverage"] },
  js.configs.recommended,
  ...tseslint.configs.recommendedTypeChecked,
  {
    files: ["**/*.{ts,tsx}"],
    languageOptions: {
      ecmaVersion: 2022,
      globals: globals.browser,
      parserOptions: {
        projectService: true,
        tsconfigRootDir: import.meta.dirname,
      },
    },
    plugins: {
      "react-hooks": reactHooks,
      "jsx-a11y": jsxA11y,
    },
    rules: {
      ...reactHooks.configs.recommended.rules,
      ...jsxA11y.flatConfigs.recommended.rules,

      "react-hooks/exhaustive-deps": "error",

      // Недоверенный ввод выводится только текстом (АИ-12, ТЗ R5 6.11).
      "react/no-danger": "off", // плагин react не подключён; запрет ниже по имени
      "no-restricted-properties": [
        "error",
        {
          object: "window",
          property: "eval",
          message: "Выполнение строк как кода запрещено (АИ-12)",
        },
      ],
      "no-eval": "error",
      "no-implied-eval": "error",
      "no-new-func": "error",
      "no-restricted-syntax": [
        "error",
        {
          selector: "JSXAttribute[name.name='dangerouslySetInnerHTML']",
          message:
            "Текст клиента и ассистента выводится только как текст (АИ-12): " +
            "вставка разметки превращает сообщение в код",
        },
      ],

      // Пустой блок catch прячет ошибку, а молча проглоченная ошибка в
      // интерфейсе выглядит как «ничего не произошло».
      "no-empty": ["error", { allowEmptyCatch: false }],
    },
  },
  {
    // Тесты: в них допустимы утверждения о типах, которых в рабочем коде быть
    // не должно.
    files: ["**/*.test.{ts,tsx}", "vitest.setup.ts"],
    languageOptions: { globals: { ...globals.browser, ...globals.node } },
    rules: {
      "@typescript-eslint/no-non-null-assertion": "off",
      "@typescript-eslint/no-unsafe-assignment": "off",
    },
  },
  {
    files: ["vite.config.ts", "eslint.config.js"],
    languageOptions: { globals: globals.node },
    rules: { "@typescript-eslint/no-unsafe-call": "off" },
  },
);
