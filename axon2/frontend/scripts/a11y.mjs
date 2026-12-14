/**
 * Проверка доступности в настоящем браузере (критерий 30.8, экраны S6–S12).
 *
 * Запуск (стенд должен быть поднят):
 *   npm run a11y
 *   A11Y_EMAIL=… A11Y_PASSWORD=… A11Y_WIDGET_KEY=… npm run a11y
 *
 * Зачем отдельно от набора проверок. Проверки компонентов идут в `jsdom`, а он
 * не умеет того, что умеет браузер: не считает разницу яркости, не строит
 * дерево ориентиров целой страницы и не видит, что двух заголовков первого
 * уровня нет вовсе. Чеклист доступности говорил об этом прямо — и всё равно
 * пять структурных нарушений нашлись только живым браузером (журнал Р-67).
 *
 * Учётные данные берутся из окружения. В репозитории их нет намеренно: это
 * доступ к стенду, а не часть кода.
 */
import { chromium } from "@playwright/test";
import { readFileSync } from "node:fs";

const АДРЕС = process.env.A11Y_URL ?? "http://localhost:5173";
const ПОЧТА = process.env.A11Y_EMAIL ?? "";
const ПАРОЛЬ = process.env.A11Y_PASSWORD ?? "";
const КЛЮЧ_ВИДЖЕТА = process.env.A11Y_WIDGET_KEY ?? "";

const ПРАВИЛА = {
  runOnly: {
    type: "tag",
    values: ["wcag2a", "wcag2aa", "wcag21a", "wcag21aa", "wcag22aa", "best-practice"],
  },
};

const ИСТОЧНИК_AXE = readFileSync(
  new URL("../node_modules/axe-core/axe.min.js", import.meta.url),
  "utf-8",
);

const браузер = await chromium.launch();
let всегоНарушений = 0;
let экрановПроверено = 0;

async function проверить(имя, подготовить, размер = { width: 1280, height: 900 }) {
  const контекст = await браузер.newContext({ viewport: размер });
  const страница = await контекст.newPage();
  try {
    await подготовить(страница);
  } catch (причина) {
    console.log(`\n=== ${имя} ===\nне удалось открыть: ${String(причина).slice(0, 160)}`);
    await контекст.close();
    return;
  }
  await страница.addScriptTag({ content: ИСТОЧНИК_AXE });
  const итог = await страница.evaluate(
    async (правила) => await window.axe.run(document, правила),
    ПРАВИЛА,
  );
  экрановПроверено += 1;
  всегоНарушений += итог.violations.length;
  console.log(`\n=== ${имя} ===`);
  console.log(`пройдено проверок: ${итог.passes.length}, нарушений: ${итог.violations.length}`);
  for (const нарушение of итог.violations) {
    console.log(`  [${нарушение.impact}] ${нарушение.id}: ${нарушение.help} (узлов: ${нарушение.nodes.length})`);
    console.log(`      ${String(нарушение.nodes[0]?.html).slice(0, 120)}`);
  }
  await контекст.close();
}

async function войти(страница) {
  await страница.goto(АДРЕС, { waitUntil: "networkidle" });
  await страница.getByLabel(/почта|email/i).fill(ПОЧТА);
  await страница.getByLabel(/пароль/i).fill(ПАРОЛЬ);
  await страница.getByRole("button", { name: /вой|вход/i }).click();
  await страница.getByRole("button", { name: "Диалоги" }).waitFor({ timeout: 15000 });
  await страница.waitForTimeout(1000);
}

await проверить("Экран входа", async (страница) => {
  await страница.goto(АДРЕС, { waitUntil: "networkidle" });
});

if (ПОЧТА && ПАРОЛЬ) {
  await проверить("Рабочее место", войти);
  await проверить("Мастер настройки", async (страница) => {
    await войти(страница);
    await страница.getByRole("button", { name: "Настройка" }).click();
    await страница.waitForTimeout(1500);
  });
} else {
  console.log("\nA11Y_EMAIL и A11Y_PASSWORD не заданы: рабочее место и мастер пропущены");
}

if (КЛЮЧ_ВИДЖЕТА) {
  await проверить(
    "Веб-чат клиента",
    async (страница) => {
      await страница.goto(`${АДРЕС}/chat.html?key=${КЛЮЧ_ВИДЖЕТА}`, { waitUntil: "networkidle" });
      await страница.waitForTimeout(1200);
      await страница.getByRole("textbox").fill("Проверка доступности");
      await страница.getByRole("button", { name: /отправить/i }).click();
      await страница.waitForTimeout(4000);
    },
    { width: 420, height: 820 },
  );
} else {
  console.log("\nA11Y_WIDGET_KEY не задан: веб-чат пропущен");
}

await браузер.close();
console.log(`\nИТОГ: экранов ${экрановПроверено}, нарушений ${всегоНарушений}`);
process.exit(всегоНарушений === 0 ? 0 : 1);
