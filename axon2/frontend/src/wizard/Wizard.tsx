// Мастер настройки: каркас шагов (экран S7, ТЗ 3.1.3).
//
// Шаги переключаются свободно, а не по очереди: человек настраивает не по
// порядку и возвращается к сделанному. Порядок шагов — подсказка, а не замок.
//
// Текущий шаг помечен `aria-current`, поэтому программа чтения с экрана
// называет его, а не только подсвечивает цветом.
//
// Черновик сохраняется сам (см. `useDraft`): кнопка «Сохранить» в длинной форме
// означает потерю получаса работы у того, кто просто закрыл вкладку.

import { useCallback, useState } from "react";

import { Basics } from "./steps/Basics";
import { FieldsStep } from "./steps/FieldsStep";
import { HistoryStep, PreviewStep, SandboxStep } from "./steps/Finish";
import { ScenarioStep } from "./steps/ScenarioStep";
import { rootOf } from "./parts";
import { useDraft } from "./useDraft";

type Шаг = "basics" | "fields" | "scenario" | "preview" | "history" | "sandbox";

const ШАГИ: { код: Шаг; имя: string }[] = [
  { код: "basics", имя: "Организация" },
  { код: "fields", имя: "Поля" },
  { код: "scenario", имя: "Сценарий" },
  { код: "preview", имя: "Предпросмотр" },
  { код: "sandbox", имя: "Проверка" },
  { код: "history", имя: "Версии" },
];

/** Какому шагу принадлежит место из отказа публикации: по нему мастер
 *  переключается туда, где это место правится. */
const ШАГ_РАЗДЕЛА: Record<string, Шаг> = {
  meta: "basics",
  company: "basics",
  services: "basics",
  pricing: "basics",
  fields: "fields",
  scenario: "scenario",
  operations: "scenario",
  adapter: "basics",
};

export function Wizard() {
  const [шаг, setШаг] = useState<Шаг>("basics");
  const { payload, состояние, обновить, сохранить, перечитать } = useDraft();

  const наМесто = useCallback((путь: string) => {
    setШаг(ШАГ_РАЗДЕЛА[rootOf(путь)] ?? "basics");
  }, []);

  async function перейти(куда: Шаг) {
    // Сохранение при смене шага, а не только по задержке: смена шага — тот
    // момент, когда человек считает кусок работы законченным.
    await сохранить();
    setШаг(куда);
  }

  return (
    <div className="wizard">
      {/* `div`, а не `header`: заголовок страницы уже есть у рабочего места,
          а два баннера на странице — нарушение (axe: landmark-no-duplicate-banner).
          Навигация внутри сохраняет своё имя и остаётся ориентиром. */}
      <div className="wizard__header">
        <nav aria-label="Шаги настройки" className="tabs">
          {ШАГИ.map((э) => (
            <button
              key={э.код}
              type="button"
              className={шаг === э.код ? "tab tab--active" : "tab"}
              aria-current={шаг === э.код}
              onClick={() => void перейти(э.код)}
            >
              {э.имя}
            </button>
          ))}
        </nav>
        <СостояниеЧерновика состояние={состояние} перечитать={перечитать} />
      </div>

      {шаг === "basics" && <Basics payload={payload} обновить={обновить} />}
      {шаг === "fields" && <FieldsStep payload={payload} обновить={обновить} />}
      {шаг === "scenario" && <ScenarioStep payload={payload} обновить={обновить} />}
      {шаг === "preview" && <PreviewStep сохранить={сохранить} наШаг={наМесто} />}
      {шаг === "sandbox" && <SandboxStep сохранить={сохранить} />}
      {шаг === "history" && <HistoryStep />}
    </div>
  );
}

function СостояниеЧерновика({
  состояние,
  перечитать,
}: {
  состояние: ReturnType<typeof useDraft>["состояние"];
  перечитать: () => Promise<void>;
}) {
  // Состояние сохранения названо словами, а не значком: «Сохранено в 14:03»
  // отвечает на вопрос «мою правку записали?», а кружок — нет.
  if (состояние.вид === "конфликт") {
    return (
      <p className="notice notice--warning" role="status">
        Черновик изменён в другом окне. Ваша правка не записана.{" "}
        <button type="button" className="link" onClick={() => void перечитать()}>
          Загрузить чужую версию
        </button>
      </p>
    );
  }
  const текст =
    состояние.вид === "загрузка"
      ? "Загрузка…"
      : состояние.вид === "сохраняем"
        ? "Сохранение…"
        : состояние.вид === "сохранено"
          ? `Сохранено в ${состояние.время}`
          : `Не сохранено: ${состояние.текст}`;
  return (
    <p className="wizard__state" role="status">
      {текст}
    </p>
  );
}
