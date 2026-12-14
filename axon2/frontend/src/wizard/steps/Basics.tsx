// Шаги 1–2: организация, валюта и часовой пояс, услуги.
//
// Валюта и часовой пояс выбираются **явно** (АИ-9): подставленные по умолчанию,
// они однажды окажутся не теми — расчёт уедет на часовой пояс сервера, а цены в
// чужую валюту, и человек, который этого не выбирал, об ошибке не узнает.

import type { ProfilePayload } from "../../api";
import * as parts from "../parts";

/** Валюты стенда. Список короткий нарочно: это не справочник мира, а то, в чём
 *  действительно работают организации учебного стенда. */
const ВАЛЮТЫ = ["KGS", "RUB", "USD", "EUR"];

const ПОЯСА = ["Asia/Bishkek", "Europe/Moscow", "Asia/Almaty", "UTC"];

type Правка = (изменение: (прежний: ProfilePayload) => ProfilePayload) => void;

export function Basics({
  payload,
  обновить,
}: {
  payload: ProfilePayload;
  обновить: Правка;
}) {
  const мета = parts.meta(payload);
  const компания = parts.company(payload);
  const услуги = parts.services(payload);

  return (
    <div className="wizard__step">
      <fieldset className="card">
        <legend>Организация</legend>

        <label className="field">
          <span className="field__label">Название для клиента</span>
          <input
            className="field__input"
            value={parts.текстом(мета.name)}
            onChange={(e) => {
              обновить((п) => parts.setIn(п, "meta", "name", e.target.value));
            }}
          />
        </label>

        <label className="field">
          <span className="field__label">Юридическое название</span>
          <input
            className="field__input"
            value={parts.текстом(компания.legal_name)}
            onChange={(e) => {
              обновить((п) => parts.setIn(п, "company", "legal_name", e.target.value));
            }}
          />
        </label>

        <label className="field">
          <span className="field__label">Описание</span>
          <textarea
            className="field__input"
            rows={3}
            value={parts.текстом(компания.description)}
            onChange={(e) => {
              обновить((п) => parts.setIn(п, "company", "description", e.target.value));
            }}
          />
        </label>
      </fieldset>

      <fieldset className="card">
        <legend>Валюта и время</legend>
        <p className="hint">
          Выбираются явно: подставленные по умолчанию однажды окажутся не теми, и
          расчёт уедет в чужой часовой пояс, а цены — в чужую валюту.
        </p>

        <label className="field">
          <span className="field__label">Валюта</span>
          <select
            className="field__input"
            value={parts.текстом(мета.currency)}
            onChange={(e) => {
              обновить((п) => parts.setIn(п, "meta", "currency", e.target.value));
            }}
          >
            <option value="">— выберите —</option>
            {ВАЛЮТЫ.map((в) => (
              <option key={в} value={в}>
                {в}
              </option>
            ))}
          </select>
        </label>

        <label className="field">
          <span className="field__label">Часовой пояс</span>
          <select
            className="field__input"
            value={parts.текстом(мета.timezone)}
            onChange={(e) => {
              обновить((п) => parts.setIn(п, "meta", "timezone", e.target.value));
            }}
          >
            <option value="">— выберите —</option>
            {ПОЯСА.map((п) => (
              <option key={п} value={п}>
                {п}
              </option>
            ))}
          </select>
        </label>
      </fieldset>

      <fieldset className="card">
        <legend>Услуги</legend>
        <p className="hint">
          То, что ассистент предлагает клиенту. Код услуги совпадает с кодом в
          источнике — по нему адаптер находит цену и наличие.
        </p>

        <ul className="list">
          {услуги.map((услуга, индекс) => (
            <li className="list__row" key={`услуга-${String(индекс)}`}>
              <input
                className="field__input"
                aria-label={`Код услуги ${String(индекс + 1)}`}
                placeholder="код"
                value={услуга.code}
                onChange={(e) => {
                  обновить((п) =>
                    parts.setList(
                      п,
                      "services",
                      parts
                        .services(п)
                        .map((у, i) => (i === индекс ? { ...у, code: e.target.value } : у)),
                    ),
                  );
                }}
              />
              <input
                className="field__input"
                aria-label={`Название услуги ${String(индекс + 1)}`}
                placeholder="название"
                value={услуга.title}
                onChange={(e) => {
                  обновить((п) =>
                    parts.setList(
                      п,
                      "services",
                      parts
                        .services(п)
                        .map((у, i) => (i === индекс ? { ...у, title: e.target.value } : у)),
                    ),
                  );
                }}
              />
              <button
                type="button"
                className="button button--quiet"
                onClick={() => {
                  обновить((п) =>
                    parts.setList(
                      п,
                      "services",
                      parts.services(п).filter((_, i) => i !== индекс),
                    ),
                  );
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
            обновить((п) =>
              parts.setList(п, "services", [
                ...parts.services(п),
                { code: "", title: "", unit: "item" },
              ]),
            );
          }}
        >
          Добавить услугу
        </button>
      </fieldset>
    </div>
  );
}
