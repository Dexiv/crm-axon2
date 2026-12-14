// Шаг 3: конструктор полей (экран S8, К-1.1).
//
// Поля — это то, что ассистент спрашивает у клиента. Здесь нет и не будет
// режима «править JSON» (ADR-0020, АИ-4): всё, что вводит человек, попадает в
// документ **значением**, а не ключом и не выражением. Поэтому тип выбирается
// из списка, этап — из списка этапов, а ограничения зависят от типа и тоже
// задаются полями формы.
//
// Пометка «персональные данные» важнее, чем кажется: такие поля не попадают в
// выгрузку профиля вовсе (К-1.3), и администратор обязан видеть, какие из его
// полей так помечены, — иначе он отправит подрядчику файл, считая его полным.

import type { ProfilePayload } from "../../api";
import * as parts from "../parts";

type Правка = (изменение: (прежний: ProfilePayload) => ProfilePayload) => void;

export function FieldsStep({
  payload,
  обновить,
}: {
  payload: ProfilePayload;
  обновить: Правка;
}) {
  const поля = parts.fields(payload);
  const этапы = parts.stages(payload);

  function изменить(индекс: number, правка: Partial<parts.Field>) {
    обновить((п) =>
      parts.setList(
        п,
        "fields",
        parts.fields(п).map((поле, i) => (i === индекс ? { ...поле, ...правка } : поле)),
      ),
    );
  }

  function переставить(индекс: number, сдвиг: number) {
    обновить((п) => {
      const список = [...parts.fields(п)];
      const цель = индекс + сдвиг;
      if (цель < 0 || цель >= список.length) return п;
      const перемещаемое = список[индекс];
      if (перемещаемое === undefined) return п;
      список.splice(индекс, 1);
      список.splice(цель, 0, перемещаемое);
      return parts.setList(п, "fields", список);
    });
  }

  return (
    <div className="wizard__step">
      <p className="hint">
        Порядок полей — это порядок, в котором ассистент их спрашивает. Поля с
        пометкой «персональные данные» не попадают в выгрузку профиля.
      </p>

      <ol className="list">
        {поля.map((поле, индекс) => (
          <li className="card" key={`поле-${String(индекс)}`}>
            <div className="list__row">
              <label className="field">
                <span className="field__label">Код</span>
                <input
                  className="field__input"
                  value={поле.code}
                  onChange={(e) => {
                    изменить(индекс, { code: e.target.value });
                  }}
                />
              </label>

              <label className="field">
                <span className="field__label">Что спросить</span>
                <input
                  className="field__input"
                  value={поле.title}
                  onChange={(e) => {
                    изменить(индекс, { title: e.target.value });
                  }}
                />
              </label>

              <label className="field">
                <span className="field__label">Тип</span>
                <select
                  className="field__input"
                  value={поле.type}
                  onChange={(e) => {
                    // Ограничения относятся к типу: сменив тип, их приходится
                    // сбрасывать, иначе в документе останется `max_len` у даты
                    // — и публикация откажет, не объяснив человеку почему.
                    изменить(индекс, { type: e.target.value, constraints: {} });
                  }}
                >
                  {parts.ТИПЫ_ПОЛЕЙ.map((т) => (
                    <option key={т.value} value={т.value}>
                      {т.label}
                    </option>
                  ))}
                </select>
              </label>

              <label className="field">
                <span className="field__label">Этап</span>
                <select
                  className="field__input"
                  value={поле.stage}
                  onChange={(e) => {
                    изменить(индекс, { stage: e.target.value });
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
            </div>

            <div className="list__row">
              <label className="field field--inline">
                <input
                  type="checkbox"
                  checked={Boolean(поле.required)}
                  onChange={(e) => {
                    изменить(индекс, { required: e.target.checked });
                  }}
                />
                <span>Обязательное</span>
              </label>

              <label className="field field--inline">
                <input
                  type="checkbox"
                  checked={Boolean(поле.pii)}
                  onChange={(e) => {
                    изменить(индекс, { pii: e.target.checked });
                  }}
                />
                <span>Персональные данные</span>
              </label>

              <button
                type="button"
                className="button button--quiet"
                aria-label={`Поднять поле ${поле.code || String(индекс + 1)}`}
                onClick={() => {
                  переставить(индекс, -1);
                }}
              >
                Выше
              </button>
              <button
                type="button"
                className="button button--quiet"
                aria-label={`Опустить поле ${поле.code || String(индекс + 1)}`}
                onClick={() => {
                  переставить(индекс, 1);
                }}
              >
                Ниже
              </button>
              <button
                type="button"
                className="button button--quiet"
                onClick={() => {
                  обновить((п) =>
                    parts.setList(
                      п,
                      "fields",
                      parts.fields(п).filter((_, i) => i !== индекс),
                    ),
                  );
                }}
              >
                Удалить
              </button>
            </div>

            <Constraints
              поле={поле}
              изменить={(ограничения) => {
                изменить(индекс, { constraints: ограничения });
              }}
            />
          </li>
        ))}
      </ol>

      <button
        type="button"
        className="button"
        onClick={() => {
          обновить((п) =>
            parts.setList(п, "fields", [
              ...parts.fields(п),
              {
                code: "",
                title: "",
                type: "text",
                required: false,
                stage: parts.stages(п)[0]?.code ?? "",
                pii: false,
                constraints: {},
              },
            ]),
          );
        }}
      >
        Добавить поле
      </button>
    </div>
  );
}

/** Ограничения зависят от типа поля (К-1.1): у текста длина и образец, у числа
 *  границы, у выбора — варианты. У логического поля ограничений нет вовсе, и
 *  показывать там пустой раздел значило бы приглашать искать несуществующее. */
function Constraints({
  поле,
  изменить,
}: {
  поле: parts.Field;
  изменить: (ограничения: Record<string, unknown>) => void;
}) {
  const текущие = поле.constraints ?? {};

  function правка(ключ: string, значение: unknown) {
    const новые = { ...текущие };
    if (значение === "" || значение === undefined) delete новые[ключ];
    else новые[ключ] = значение;
    изменить(новые);
  }

  if (поле.type === "boolean") return null;

  if (поле.type === "enum") {
    const варианты = Array.isArray(текущие.options) ? (текущие.options as string[]) : [];
    return (
      <div className="list__row">
        <label className="field">
          <span className="field__label">Варианты через запятую</span>
          <input
            className="field__input"
            value={варианты.join(", ")}
            onChange={(e) => {
              правка(
                "options",
                e.target.value
                  .split(",")
                  .map((в) => в.trim())
                  .filter((в) => в !== ""),
              );
            }}
          />
        </label>
      </div>
    );
  }

  if (поле.type === "number") {
    return (
      <div className="list__row">
        <label className="field">
          <span className="field__label">Не меньше</span>
          <input
            className="field__input"
            type="number"
            value={parts.текстом(текущие.min)}
            onChange={(e) => {
              правка("min", e.target.value === "" ? "" : Number(e.target.value));
            }}
          />
        </label>
        <label className="field">
          <span className="field__label">Не больше</span>
          <input
            className="field__input"
            type="number"
            value={parts.текстом(текущие.max)}
            onChange={(e) => {
              правка("max", e.target.value === "" ? "" : Number(e.target.value));
            }}
          />
        </label>
      </div>
    );
  }

  if (поле.type === "text") {
    return (
      <div className="list__row">
        <label className="field">
          <span className="field__label">Не короче</span>
          <input
            className="field__input"
            type="number"
            value={parts.текстом(текущие.min_len)}
            onChange={(e) => {
              правка("min_len", e.target.value === "" ? "" : Number(e.target.value));
            }}
          />
        </label>
        <label className="field">
          <span className="field__label">Не длиннее</span>
          <input
            className="field__input"
            type="number"
            value={parts.текстом(текущие.max_len)}
            onChange={(e) => {
              правка("max_len", e.target.value === "" ? "" : Number(e.target.value));
            }}
          />
        </label>
      </div>
    );
  }

  // Дата и дата со временем: границы задаются словом «today» или датой, и это
  // проверяет схема сервера. Здесь поле обычное текстовое — разбирать его
  // значение на фронтенде значило бы завести вторую копию правил.
  return (
    <div className="list__row">
      <label className="field">
        <span className="field__label">Не раньше (today или дата)</span>
        <input
          className="field__input"
          value={parts.текстом(текущие.min)}
          onChange={(e) => {
            правка("min", e.target.value);
          }}
        />
      </label>
    </div>
  );
}
