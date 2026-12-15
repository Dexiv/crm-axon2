import { useCallback, useEffect, useState } from "react";
import { ApiError, api, type RequestCard, type RequestListItem } from "../api";

// Список заявок и карточка заявки — два из пяти экранов, по которым проверяется
// критерий 30.8.
//
// Главное на карточке — история переходов статуса (ТЗ 3.1.2). Она не хранится
// отдельной таблицей: это выборка событий заявки, поэтому рассогласование между
// показанным статусом и его историей невозможно — источник один.

const СТАТУСЫ: Record<string, string> = {
  new: "Новая",
  in_progress: "В работе",
  waiting_client: "Ждёт клиента",
  done: "Завершена",
  cancelled: "Отменена",
};

function статус(код: string): string {
  return СТАТУСЫ[код] ?? код;
}

function дата(значение: string | null): string {
  if (значение === null) return "—";
  const д = new Date(значение);
  return Number.isNaN(д.getTime()) ? "—" : д.toLocaleString("ru-RU");
}

interface RequestsProps {
  /** Заявка, которую надо открыть сразу: переход из карточки разговора. */
  начальная?: string | null;
  onOpenDialog: (dialogId: string) => void;
}

export function Requests({ начальная, onOpenDialog }: RequestsProps) {
  const [фильтр, setФильтр] = useState("");
  const [открыта, setОткрыта] = useState<string | null>(начальная ?? null);
  const [ошибка, setОшибка] = useState<ApiError | null>(null);
  // Вместе с данными хранится фильтр, которому они соответствуют. Признак
  // «грузится» из этого выводится, а не выставляется в теле эффекта: установка
  // состояния прямо в эффекте вызывает лишний проход отрисовки, и её запрещают
  // правила React.
  const [загружено, setЗагружено] = useState<{
    фильтр: string;
    список: RequestListItem[];
  } | null>(null);

  useEffect(() => {
    let отменено = false;
    api
      .requests(фильтр === "" ? undefined : фильтр)
      .then((страница) => {
        if (отменено) return;
        setЗагружено({ фильтр, список: страница.results });
        setОшибка(null);
      })
      .catch((причина: unknown) => {
        if (отменено) return;
        setОшибка(
          причина instanceof ApiError
            ? причина
            : new ApiError(0, { code: "E_INTERNAL", message: "Список недоступен" }),
        );
      });
    // Отмена нужна при быстрой смене фильтра: ответ на прежний запрос может
    // прийти позже ответа на новый и перезаписать его.
    return () => {
      отменено = true;
    };
  }, [фильтр]);

  const грузится = загружено?.фильтр !== фильтр && ошибка === null;
  const список = загружено?.фильтр === фильтр ? загружено.список : [];

  return (
    <div className="workplace__body">
      <div className="list">
        <form
          className="filter"
          onSubmit={(e) => {
            e.preventDefault();
          }}
        >
          <label htmlFor="status">Статус</label>
          <select
            id="status"
            value={фильтр}
            onChange={(e) => {
              setФильтр(e.target.value);
            }}
          >
            <option value="">Все</option>
            {Object.entries(СТАТУСЫ).map(([код, имя]) => (
              <option key={код} value={код}>
                {имя}
              </option>
            ))}
          </select>
        </form>

        {ошибка !== null && (
          <p className="error" role="alert">
            {ошибка.message}
          </p>
        )}

        {грузится && <p className="empty">Загрузка…</p>}
        {!грузится && список.length === 0 && ошибка === null && (
          <p className="empty">Заявок с таким статусом нет.</p>
        )}

        <ul>
          {список.map((заявка) => (
            <li key={заявка.aggregate_id}>
              <button
                type="button"
                className={
                  открыта === заявка.aggregate_id
                    ? "list__item list__item--active"
                    : "list__item"
                }
                aria-current={открыта === заявка.aggregate_id}
                onClick={() => {
                  setОткрыта(заявка.aggregate_id);
                }}
              >
                <span className="list__title">Заявка №{заявка.number}</span>
                <span className="list__meta">
                  {статус(заявка.status)} · {дата(заявка.created_at)}
                </span>
              </button>
            </li>
          ))}
        </ul>
      </div>

      {открыта === null ? (
        <p className="empty">Выберите заявку слева.</p>
      ) : (
        <RequestDetails key={открыта} id={открыта} onOpenDialog={onOpenDialog} />
      )}
    </div>
  );
}

function RequestDetails({
  id,
  onOpenDialog,
}: {
  id: string;
  onOpenDialog: (dialogId: string) => void;
}) {
  const [карточка, setКарточка] = useState<RequestCard | null>(null);
  const [ошибка, setОшибка] = useState<ApiError | null>(null);
  const [меняется, setМеняется] = useState<string | null>(null);

  const загрузить = useCallback(() => {
    api
      .requestCard(id)
      .then((данные) => {
        setКарточка(данные);
        setОшибка(null);
      })
      .catch((причина: unknown) => {
        setОшибка(
          причина instanceof ApiError
            ? причина
            : new ApiError(0, { code: "E_INTERNAL", message: "Заявка недоступна" }),
        );
      });
  }, [id]);

  useEffect(загрузить, [загрузить]);

  async function перевести(куда: string) {
    setМеняется(куда);
    setОшибка(null);
    try {
      await api.changeStatus(id, куда);
      загрузить();
    } catch (причина: unknown) {
      setОшибка(
        причина instanceof ApiError
          ? причина
          : new ApiError(0, { code: "E_INTERNAL", message: "Статус не изменён" }),
      );
    } finally {
      setМеняется(null);
    }
  }

  if (карточка === null && ошибка !== null) {
    return (
      <section className="card" aria-label="Заявка">
        <p className="error" role="alert">
          {ошибка.message}
        </p>
      </section>
    );
  }
  if (карточка === null) return <p className="empty">Загрузка…</p>;

  const поля = Object.entries(карточка.fields);

  return (
    <section className="card" aria-label={`Заявка №${String(карточка.number)}`}>
      <header className="card__header">
        <h2>Заявка №{карточка.number}</h2>
        <p className="card__state">{статус(карточка.status)}</p>
      </header>

      {карточка.dialog_id !== null && (
        // Откуда заявка взялась. Сотруднику, разбирающему заявку, нужен не
        // только её состав, но и разговор: в нём видно, что клиент имел в виду
        // и о чём договорились словами.
        <p className="card__link">
          Заявка из разговора с клиентом:{" "}
          <button
            type="button"
            className="link"
            onClick={() => {
              if (карточка.dialog_id !== null) onOpenDialog(карточка.dialog_id);
            }}
          >
            открыть переписку
          </button>
        </p>
      )}

      {карточка.available_transitions.length === 0 ? (
        <p className="hint">
          Статус завершённый: переходов из него нет.
        </p>
      ) : (
        <div className="actions" role="group" aria-label="Сменить статус">
          {карточка.available_transitions.map((куда) => (
            <button
              key={куда}
              type="button"
              className="button button--quiet"
              disabled={меняется !== null}
              onClick={() => void перевести(куда)}
            >
              {меняется === куда ? "Меняем…" : статус(куда)}
            </button>
          ))}
        </div>
      )}

      {ошибка !== null && (
        <p className="error" role="alert">
          {ошибка.message}
        </p>
      )}

      <dl className="props">
        <dt>Создана</dt>
        <dd>{дата(карточка.created_at)}</dd>
        <dt>Изменена</dt>
        <dd>{дата(карточка.updated_at)}</dd>
        <dt>Ответственный</dt>
        <dd>{карточка.assignee_id ?? "не назначен"}</dd>
      </dl>

      <h3>Поля заявки</h3>
      {поля.length === 0 ? (
        <p className="empty">Полей нет.</p>
      ) : (
        <dl className="props">
          {поля.map(([код, значение]) => {
            const закрыто = карточка.locked_fields.includes(код);
            return (
              <div className="props__row" key={код}>
                <dt>{код}</dt>
                <dd>
                  {String(значение)}
                  {closedMark(закрыто)}
                </dd>
              </div>
            );
          })}
        </dl>
      )}

      <h3>История статусов</h3>
      {карточка.history.length === 0 ? (
        // Заявка без переходов — это не пустота, а состояние «создана и не
        // двигалась». Сказать об этом лучше, чем показать пустое место.
        <p className="empty">Переходов не было: заявка в исходном статусе.</p>
      ) : (
        <ol className="history">
          {карточка.history.map((переход) => (
            <li key={переход.version}>
              <span className="history__move">
                {статус(переход.from ?? "")} → {статус(переход.to ?? "")}
              </span>
              <time className="history__at">{дата(переход.at)}</time>
            </li>
          ))}
        </ol>
      )}
    </section>
  );
}

/** Пометка «поле зафиксировано успешной операцией» (ADR-0014). */
function closedMark(закрыто: boolean) {
  if (!закрыто) return null;
  return (
    <span className="lock" title="Поле зафиксировано успешной операцией">
      {" "}
      · не изменяется
    </span>
  );
}
