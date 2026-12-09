// `defineConfig` из `vitest/config`, а не из `vite`: раздел `test` принадлежит
// Vitest, и у типа из `vite` его нет — проверка типов это показала сразу.
import { defineConfig } from "vitest/config";
import react from "@vitejs/plugin-react";
import { resolve } from "node:path";

// `import.meta.dirname`, а не `__dirname`: файл — модуль ESM, и `__dirname`
// в нём не существует. Линтер с типами это и поймал.

// Две точки входа: рабочее место сотрудника и виджет чата клиента. Разделены
// намеренно — чат отдаётся на страницу стороннего сайта, и тащить туда весь
// интерфейс рабочего места нельзя ни по размеру, ни по смыслу.
export default defineConfig({
  plugins: [react()],
  build: {
    rollupOptions: {
      input: {
        workplace: resolve(import.meta.dirname, "index.html"),
        chat: resolve(import.meta.dirname, "chat.html"),
      },
    },
  },
  server: {
    port: 5173,
    // Запросы идут через посредника, а не напрямую на 8000. Так браузер считает
    // их однородными: cookie сессии и токен защиты от подделки работают без
    // послаблений CORS, которые пришлось бы делать ради разработки.
    proxy: {
      "/api": {
        target: "http://127.0.0.1:8000",
        changeOrigin: false,
      },
    },
  },
  test: {
    environment: "jsdom",
    globals: true,
    setupFiles: ["./vitest.setup.ts"],
    css: false,
  },
});
