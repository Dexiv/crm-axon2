// Чтение и правка разделов документа профиля.
//
// Документ непрозрачен для фронтенда нарочно (ADR-0019): правила формы задаёт
// схема сервера, и вторая копия правил здесь означала бы, что они расходятся
// молча. Но читать и менять разделы надо, и делается это в одном месте — иначе
// каждый шаг мастера изобретёт свой способ добраться до `meta.currency`.
//
// Все функции **не меняют** переданный документ, а возвращают новый: мастер
// хранит его в состоянии React, и правка на месте не вызвала бы перерисовку.

import type { ProfilePayload } from "../api";

export interface Field {
  code: string;
  title: string;
  type: string;
  required: boolean;
  stage: string;
  pii?: boolean;
  constraints?: Record<string, unknown>;
}

export interface Stage {
  code: string;
  title: string;
  operations: string[];
}

export interface Service {
  code: string;
  title: string;
  unit?: string;
}

export const ТИПЫ_ПОЛЕЙ = [
  { value: "text", label: "Текст" },
  { value: "number", label: "Число" },
  { value: "date", label: "Дата" },
  { value: "datetime", label: "Дата и время" },
  { value: "boolean", label: "Да или нет" },
  { value: "enum", label: "Выбор из списка" },
] as const;

function раздел(документ: ProfilePayload, ключ: string): Record<string, unknown> {
  const значение = документ[ключ];
  return значение && typeof значение === "object" && !Array.isArray(значение)
    ? (значение as Record<string, unknown>)
    : {};
}

function список<T>(документ: ProfilePayload, ключ: string): T[] {
  const значение = документ[ключ];
  return Array.isArray(значение) ? (значение as T[]) : [];
}

export function meta(документ: ProfilePayload): Record<string, unknown> {
  return раздел(документ, "meta");
}

export function company(документ: ProfilePayload): Record<string, unknown> {
  return раздел(документ, "company");
}

export function scenario(документ: ProfilePayload): Record<string, unknown> {
  return раздел(документ, "scenario");
}

export function fields(документ: ProfilePayload): Field[] {
  return список<Field>(документ, "fields");
}

export function stages(документ: ProfilePayload): Stage[] {
  const сценарий = scenario(документ);
  return Array.isArray(сценарий.stages) ? (сценарий.stages as Stage[]) : [];
}

export function services(документ: ProfilePayload): Service[] {
  return список<Service>(документ, "services");
}

export function operations(документ: ProfilePayload): string[] {
  return список<string>(документ, "operations");
}

/** Заменить значение в разделе верхнего уровня. */
export function setIn(
  документ: ProfilePayload,
  ключ: string,
  поле: string,
  значение: unknown,
): ProfilePayload {
  return { ...документ, [ключ]: { ...раздел(документ, ключ), [поле]: значение } };
}

/** Заменить список верхнего уровня. */
export function setList(
  документ: ProfilePayload,
  ключ: string,
  значение: unknown[],
): ProfilePayload {
  return { ...документ, [ключ]: значение };
}

/** Заменить список внутри сценария. */
export function setScenario(
  документ: ProfilePayload,
  ключ: string,
  значение: unknown,
): ProfilePayload {
  return { ...документ, scenario: { ...scenario(документ), [ключ]: значение } };
}

/** Поле по коду: нужно подсветке ошибок и редактору ограничений. */
export function fieldAt(документ: ProfilePayload, индекс: number): Field | undefined {
  return fields(документ)[индекс];
}

/** Путь из нарушения указывает на место в документе: `fields[3].code`.
 *  Для подсветки нужен корень — раздел, который открыт на шаге. */
export function rootOf(путь: string): string {
  return /^[a-z_]+/.exec(путь)?.[0] ?? "";
}


/** Значение документа как строка для поля ввода.
 *
 *  Документ непрозрачен, и в разделе может оказаться что угодно — объект,
 *  список, число. `String(объект)` дал бы «[object Object]» прямо в поле ввода,
 *  и человек увидел бы это вместо своего значения. Поэтому строкой становятся
 *  только примитивы, а всё прочее — пустым полем: показать нечего, и честнее
 *  показать пустоту, чем служебную строку.
 */
export function текстом(значение: unknown): string {
  if (значение === null || значение === undefined) return "";
  if (typeof значение === "string") return значение;
  if (typeof значение === "number" || typeof значение === "boolean") {
    return String(значение);
  }
  return "";
}
