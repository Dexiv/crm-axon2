// Шаги 5–6: предпросмотр с публикацией, история версий, песочница.
//
// Предпросмотр отвечает на вопрос «что получится», публикация — делает это
// настоящим, история возвращает назад, песочница даёт посмотреть, как
// ассистент отвечает, **не публикуя ничего**.
//
// Отказ публикации показывается списком мест со ссылкой на каждое: критерий
// 60.2 требует назвать поле, а не только причину. Поэтому сообщение сервера
// здесь не склеивается в одну строку — каждое место остаётся отдельной
// строкой с путём.

import { useCallback, useEffect, useState } from "react";

import {
  ApiError,
  api,
  type PreviewReport,
  type SandboxTicket,
  type Version,
  type Violation,
} from "../../api";

export function PreviewStep({
  сохранить,
  наШаг,
}: {
  сохранить: () => Promise<void>;
  наШаг: (путь: string) => void;
}) {
  const [отчёт, setОтчёт] = useState<PreviewReport | null>(null);
  const [нарушения, setНарушения] = useState<Violation[]>([]);
  const [годен, setГоден] = useState(false);
  const [примечание, setПримечание] = useState("");
  const [сообщение, setСообщение] = useState<string | null>(null);
  const [занят, setЗанят] = useState(false);

  const обновить = useCallback(async () => {
    setЗанят(true);
    try {
      // Черновик сохраняется до предпросмотра: иначе человек увидит сводку по
      // тому, что было минуту назад, и не поймёт, почему она не совпадает с
      // формой.
      await сохранить();
      const ответ = await api.previewProfile();
      setОтчёт(ответ.preview);
      setНарушения(ответ.violations);
      setГоден(ответ.publishable);
      setСообщение(null);
    } catch (ошибка) {
      setСообщение(ошибка instanceof Error ? ошибка.message : "Не удалось");
    } finally {
      setЗанят(false);
    }
  }, [сохранить]);

  useEffect(() => {
    void Promise.resolve().then(обновить);
  }, [обновить]);

  async function опубликовать() {
    setЗанят(true);
    try {
      const версия = await api.publishProfile(примечание);
      setСообщение(`Опубликована версия №${String(версия.number)}`);
      setНарушения([]);
      await обновить();
    } catch (ошибка) {
      if (ошибка instanceof ApiError && ошибка.code === "E_PROFILE_NOT_PUBLISHABLE") {
        // Места приходят подробностью отказа — это и есть то, что надо
        // показать: по пути человек находит поле, а по классу понимает,
        // какого рода ошибка.
        const подробности = (ошибка as ApiError & {
          details?: { violations?: Violation[] };
        }).details;
        setНарушения(подробности?.violations ?? []);
        setСообщение("Профиль нельзя опубликовать: исправьте перечисленное");
      } else {
        setСообщение(ошибка instanceof Error ? ошибка.message : "Не удалось");
      }
    } finally {
      setЗанят(false);
    }
  }

  return (
    <div className="wizard__step">
      {сообщение !== null && <p className="notice">{сообщение}</p>}

      {нарушения.length > 0 && (
        <section className="card card--warning">
          <h3>Что мешает публикации</h3>
          <ul className="list">
            {нарушения.map((н, и) => (
              <li key={`${н.path}-${String(и)}`}>
                <button
                  type="button"
                  className="link"
                  onClick={() => {
                    наШаг(н.path);
                  }}
                >
                  {н.path || "документ"}
                </button>
                {" — "}
                {н.message}
                {н.class && <span className="badge">{н.class}</span>}
              </li>
            ))}
          </ul>
        </section>
      )}

      {отчёт && (
        <section className="card">
          <h3>Что получится</h3>
          <dl className="summary">
            <dt>Услуги</dt>
            <dd>{отчёт.services.join(", ") || "—"}</dd>
            <dt>Валюта и пояс</dt>
            <dd>
              {отчёт.currency || "—"} · {отчёт.timezone || "—"}
            </dd>
            <dt>Полей</dt>
            <dd>
              {отчёт.field_count}
              {отчёт.pii_field_count > 0 &&
                `, из них ${String(отчёт.pii_field_count)} с персональными данными`}
            </dd>
          </dl>

          <h4>Этапы разговора</h4>
          <ul className="list">
            {отчёт.stages.map((э) => (
              <li key={э.code}>
                <strong>{э.title}</strong>
                {!э.reachable && (
                  <span className="badge badge--warning">недостижим</span>
                )}
                {": "}
                {э.operations.join(", ") || "без операций"}
                {э.fields.length > 0 && ` · поля: ${э.fields.join(", ")}`}
              </li>
            ))}
          </ul>

          {отчёт.orphan_fields.length > 0 && (
            <p className="hint">
              Поля вне этапов: {отчёт.orphan_fields.join(", ")}. Их никто не
              спросит.
            </p>
          )}
          {отчёт.missing_capabilities.length > 0 && (
            <p className="hint">
              Адаптер не умеет: {отчёт.missing_capabilities.join(", ")}.
            </p>
          )}
        </section>
      )}

      <section className="card">
        <h3>Публикация</h3>
        <p className="hint">
          Начатые разговоры продолжатся на своих версиях — публикация их не
          трогает.
        </p>
        <label className="field">
          <span className="field__label">Примечание к версии</span>
          <input
            className="field__input"
            value={примечание}
            onChange={(e) => {
              setПримечание(e.target.value);
            }}
          />
        </label>
        <button
          type="button"
          className="button button--primary"
          disabled={занят || !годен}
          onClick={() => void опубликовать()}
        >
          Опубликовать
        </button>
        <button type="button" className="button" onClick={() => void обновить()}>
          Проверить ещё раз
        </button>
      </section>
    </div>
  );
}

export function HistoryStep() {
  const [версии, setВерсии] = useState<Version[]>([]);
  const [сообщение, setСообщение] = useState<string | null>(null);

  const загрузить = useCallback(async () => {
    try {
      setВерсии((await api.versions()).items);
    } catch (ошибка) {
      setСообщение(ошибка instanceof Error ? ошибка.message : "Не загружено");
    }
  }, []);

  useEffect(() => {
    void Promise.resolve().then(загрузить);
  }, [загрузить]);

  async function откатить(номер: number) {
    setСообщение(null);
    try {
      const версия = await api.rollback(номер);
      setСообщение(
        `Создана версия №${String(версия.number)} с содержанием версии №${String(номер)}`,
      );
      await загрузить();
    } catch (ошибка) {
      setСообщение(ошибка instanceof Error ? ошибка.message : "Не удалось");
    }
  }

  return (
    <div className="wizard__step">
      {сообщение !== null && <p className="notice">{сообщение}</p>}
      <p className="hint">
        Откат не переписывает историю: создаётся новая версия с прежним
        содержанием. Начатые разговоры продолжаются на своих версиях.
      </p>
      <table className="table">
        <thead>
          <tr>
            <th scope="col">№</th>
            <th scope="col">Состояние</th>
            <th scope="col">Примечание</th>
            <th scope="col">Когда</th>
            <th scope="col" />
          </tr>
        </thead>
        <tbody>
          {версии.map((в) => (
            <tr key={в.id}>
              <td>{в.number}</td>
              <td>{в.status === "published" ? "действует" : "в архиве"}</td>
              <td>{в.note || "—"}</td>
              <td>{new Date(в.created_at).toLocaleString("ru-RU")}</td>
              <td>
                {в.status !== "published" && (
                  <button
                    type="button"
                    className="button button--quiet"
                    onClick={() => void откатить(в.number)}
                  >
                    Вернуть эту
                  </button>
                )}
              </td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}

export function SandboxStep({ сохранить }: { сохранить: () => Promise<void> }) {
  const [билет, setБилет] = useState<SandboxTicket | null>(null);
  const [сообщение, setСообщение] = useState<string | null>(null);

  async function начать() {
    setСообщение(null);
    try {
      await сохранить();
      setБилет(await api.sandbox());
    } catch (ошибка) {
      setСообщение(ошибка instanceof Error ? ошибка.message : "Не удалось");
    }
  }

  return (
    <div className="wizard__step">
      <section className="card">
        <h3>Проверка черновика</h3>
        <p className="hint">
          Разговор пойдёт по текущему черновику, а не по опубликованной
          настройке. Заявки и брони при этом не создаются: изменяющие операции
          в проверке помечаются как пробные и до источника не доходят.
        </p>
        {сообщение !== null && <p className="notice">{сообщение}</p>}
        <button type="button" className="button button--primary" onClick={() => void начать()}>
          Снять снимок и открыть чат
        </button>

        {билет && (
          <div className="sandbox">
            <p className="notice notice--sandbox">
              Проверка черновика (правка №{билет.draft_revision}). Рабочие
              настройки не затронуты. Снимок действует до{" "}
              {new Date(билет.expires_at).toLocaleString("ru-RU")}.
            </p>
            <p>
              <a
                className="link"
                href={`/chat.html?sandbox=${билет.snapshot_id}`}
                target="_blank"
                rel="noreferrer"
              >
                Открыть тестовый чат в новой вкладке
              </a>
            </p>
          </div>
        )}
      </section>
    </div>
  );
}
