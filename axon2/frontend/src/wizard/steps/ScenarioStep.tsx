// Шаг 4: конструктор сценария (экран S9, К-1.2, АИ-4).
//
// Здесь — главное место запрета исполнения кода, и устроено оно так: **ни одно
// поле ввода не становится ключом или выражением**. Предикат выбирается из
// списка, поле — из списка полей профиля, операция — из списка операций.
// Человек вводит только значения (например, какое значение должно быть у поля),
// и значение остаётся значением.
//
// Режима «править условие как JSON» нет и не будет (ADR-0020): он превратил бы
// конструктор в редактор структуры, а проверку — в разбор того, что человек
// написал. Сложные условия собираются комбинаторами «и», «или», «не», и
// глубина ограничена самой схемой.

import type { ProfilePayload } from "../../api";
import * as parts from "../parts";

type Правка = (изменение: (прежний: ProfilePayload) => ProfilePayload) => void;

interface Transition {
  from: string;
  to: string;
  when: Record<string, unknown>;
}

/** Предикаты К-1.2 в том виде, в каком их выбирает человек. */
const ПРЕДИКАТЫ = [
  { value: "always", label: "всегда" },
  { value: "field_filled", label: "поле заполнено" },
  { value: "all_required_filled", label: "заполнены все перечисленные поля" },
  { value: "field_equals", label: "поле равно значению" },
  { value: "operation_succeeded", label: "операция удалась" },
] as const;

function transitions(документ: ProfilePayload): Transition[] {
  const сценарий = parts.scenario(документ);
  return Array.isArray(сценарий.transitions)
    ? (сценарий.transitions as Transition[])
    : [];
}

/** Какой предикат выбран в условии. Условие — объект ровно с одним ключом
 *  (К-1.2), поэтому имя первого ключа и есть ответ. */
function предикатУсловия(условие: Record<string, unknown>): string {
  return Object.keys(условие)[0] ?? "always";
}

export function ScenarioStep({
  payload,
  обновить,
}: {
  payload: ProfilePayload;
  обновить: Правка;
}) {
  const этапы = parts.stages(payload);
  const переходы = transitions(payload);
  const поля = parts.fields(payload);
  const операции = parts.operations(payload);
  const сценарий = parts.scenario(payload);

  function правкаЭтапов(новые: parts.Stage[]) {
    обновить((п) => parts.setScenario(п, "stages", новые));
  }

  function правкаПереходов(новые: Transition[]) {
    обновить((п) => parts.setScenario(п, "transitions", новые));
  }

  return (
    <div className="wizard__step">
      <fieldset className="card">
        <legend>Этапы разговора</legend>
        <p className="hint">
          Этап — это то, что ассистенту разрешено делать сейчас. Операции,
          которых на этапе нет, он не предложит клиенту даже по просьбе.
        </p>

        <label className="field">
          <span className="field__label">Начальный этап</span>
          <select
            className="field__input"
            value={parts.текстом(сценарий.initial_stage)}
            onChange={(e) => {
              обновить((п) => parts.setScenario(п, "initial_stage", e.target.value));
            }}
          >
            <option value="">— выберите —</option>
            {этапы.map((э) => (
              <option key={э.code} value={э.code}>
                {э.title || э.code}
              </option>
            ))}
          </select>
        </label>

        <ul className="list">
          {этапы.map((этап, индекс) => (
            <li className="list__row" key={`этап-${String(индекс)}`}>
              <input
                className="field__input"
                aria-label={`Код этапа ${String(индекс + 1)}`}
                placeholder="код"
                value={этап.code}
                onChange={(e) => {
                  правкаЭтапов(
                    этапы.map((э, i) => (i === индекс ? { ...э, code: e.target.value } : э)),
                  );
                }}
              />
              <input
                className="field__input"
                aria-label={`Название этапа ${String(индекс + 1)}`}
                placeholder="название"
                value={этап.title}
                onChange={(e) => {
                  правкаЭтапов(
                    этапы.map((э, i) => (i === индекс ? { ...э, title: e.target.value } : э)),
                  );
                }}
              />
              <fieldset className="field">
                <legend className="field__label">Операции этапа</legend>
                {операции.map((операция) => (
                  <label className="field field--inline" key={`${этап.code}-${операция}`}>
                    <input
                      type="checkbox"
                      checked={этап.operations.includes(операция)}
                      onChange={(e) => {
                        правкаЭтапов(
                          этапы.map((э, i) =>
                            i === индекс
                              ? {
                                  ...э,
                                  operations: e.target.checked
                                    ? [...э.operations, операция]
                                    : э.operations.filter((о) => о !== операция),
                                }
                              : э,
                          ),
                        );
                      }}
                    />
                    <span>{операция}</span>
                  </label>
                ))}
              </fieldset>
              <button
                type="button"
                className="button button--quiet"
                onClick={() => {
                  правкаЭтапов(этапы.filter((_, i) => i !== индекс));
                }}
              >
                Удалить
              </button>
            </li>
          ))}
        </ul>

        <button
          type="button"
          className="button"
          onClick={() => {
            правкаЭтапов([...этапы, { code: "", title: "", operations: [] }]);
          }}
        >
          Добавить этап
        </button>
      </fieldset>

      <fieldset className="card">
        <legend>Переходы</legend>
        <p className="hint">
          Условие собирается из списков: ни одно введённое здесь слово не
          становится ключом или выражением (АИ-4).
        </p>

        <ul className="list">
          {переходы.map((переход, индекс) => {
            const предикат = предикатУсловия(переход.when);
            return (
              <li className="card" key={`переход-${String(индекс)}`}>
                <div className="list__row">
                  <label className="field">
                    <span className="field__label">Откуда</span>
                    <select
                      className="field__input"
                      value={переход.from}
                      onChange={(e) => {
                        правкаПереходов(
                          переходы.map((п, i) =>
                            i === индекс ? { ...п, from: e.target.value } : п,
                          ),
                        );
                      }}
                    >
                      <option value="">— этап —</option>
                      {этапы.map((э) => (
                        <option key={э.code} value={э.code}>
                          {э.title || э.code}
                        </option>
                      ))}
                    </select>
                  </label>

                  <label className="field">
                    <span className="field__label">Куда</span>
                    <select
                      className="field__input"
                      value={переход.to}
                      onChange={(e) => {
                        правкаПереходов(
                          переходы.map((п, i) =>
                            i === индекс ? { ...п, to: e.target.value } : п,
                          ),
                        );
                      }}
                    >
                      <option value="">— этап —</option>
                      {этапы.map((э) => (
                        <option key={э.code} value={э.code}>
                          {э.title || э.code}
                        </option>
                      ))}
                    </select>
                  </label>

                  <label className="field">
                    <span className="field__label">Когда</span>
                    <select
                      className="field__input"
                      value={предикат}
                      onChange={(e) => {
                        правкаПереходов(
                          переходы.map((п, i) =>
                            i === индекс
                              ? { ...п, when: пустоеУсловие(e.target.value) }
                              : п,
                          ),
                        );
                      }}
                    >
                      {ПРЕДИКАТЫ.map((п) => (
                        <option key={п.value} value={п.value}>
                          {п.label}
                        </option>
                      ))}
                    </select>
                  </label>

                  <button
                    type="button"
                    className="button button--quiet"
                    onClick={() => {
                      правкаПереходов(переходы.filter((_, i) => i !== индекс));
                    }}
                  >
                    Удалить
                  </button>
                </div>

                <ConditionBody
                  предикат={предикат}
                  условие={переход.when}
                  поля={поля}
                  операции={операции}
                  изменить={(новое) => {
                    правкаПереходов(
                      переходы.map((п, i) => (i === индекс ? { ...п, when: новое } : п)),
                    );
                  }}
                />
              </li>
            );
          })}
        </ul>

        <button
          type="button"
          className="button"
          onClick={() => {
            правкаПереходов([
              ...переходы,
              { from: "", to: "", when: { always: true } },
            ]);
          }}
        >
          Добавить переход
        </button>
      </fieldset>
    </div>
  );
}

/** Пустое условие выбранного вида. Форма условия задана К-1.2, и собирается она
 *  здесь, а не вводится человеком: это и есть запрет исполнения кода. */
function пустоеУсловие(предикат: string): Record<string, unknown> {
  switch (предикат) {
    case "field_filled":
      return { field_filled: "" };
    case "all_required_filled":
      return { all_required_filled: [] };
    case "field_equals":
      return { field_equals: { field: "", value: "" } };
    case "operation_succeeded":
      return { operation_succeeded: "" };
    default:
      return { always: true };
  }
}

function ConditionBody({
  предикат,
  условие,
  поля,
  операции,
  изменить,
}: {
  предикат: string;
  условие: Record<string, unknown>;
  поля: parts.Field[];
  операции: string[];
  изменить: (новое: Record<string, unknown>) => void;
}) {
  if (предикат === "always") return null;

  if (предикат === "field_filled" || предикат === "operation_succeeded") {
    const варианты = предикат === "field_filled" ? поля.map((п) => п.code) : операции;
    return (
      <label className="field">
        <span className="field__label">
          {предикат === "field_filled" ? "Поле" : "Операция"}
        </span>
        <select
          className="field__input"
          value={parts.текстом(условие[предикат])}
          onChange={(e) => {
            изменить({ [предикат]: e.target.value });
          }}
        >
          <option value="">— выберите —</option>
          {варианты.map((в) => (
            <option key={в} value={в}>
              {в}
            </option>
          ))}
        </select>
      </label>
    );
  }

  if (предикат === "all_required_filled") {
    const выбранные = Array.isArray(условие.all_required_filled)
      ? (условие.all_required_filled as string[])
      : [];
    return (
      <fieldset className="field">
        <legend className="field__label">Какие поля заполнены</legend>
        {поля.map((поле) => (
          <label className="field field--inline" key={поле.code}>
            <input
              type="checkbox"
              checked={выбранные.includes(поле.code)}
              onChange={(e) => {
                изменить({
                  all_required_filled: e.target.checked
                    ? [...выбранные, поле.code]
                    : выбранные.filter((к) => к !== поле.code),
                });
              }}
            />
            <span>{поле.title || поле.code}</span>
          </label>
        ))}
      </fieldset>
    );
  }

  const равенство =
    условие.field_equals && typeof условие.field_equals === "object"
      ? (условие.field_equals as { field?: string; value?: unknown })
      : {};
  return (
    <div className="list__row">
      <label className="field">
        <span className="field__label">Поле</span>
        <select
          className="field__input"
          value={parts.текстом(равенство.field)}
          onChange={(e) => {
            изменить({
              field_equals: { field: e.target.value, value: равенство.value ?? "" },
            });
          }}
        >
          <option value="">— выберите —</option>
          {поля.map((поле) => (
            <option key={поле.code} value={поле.code}>
              {поле.title || поле.code}
            </option>
          ))}
        </select>
      </label>
      <label className="field">
        <span className="field__label">Равно значению</span>
        <input
          className="field__input"
          value={parts.текстом(равенство.value)}
          onChange={(e) => {
            изменить({
              field_equals: { field: равенство.field ?? "", value: e.target.value },
            });
          }}
        />
      </label>
    </div>
  );
}
