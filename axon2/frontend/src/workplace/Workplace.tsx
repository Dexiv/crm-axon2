import { useCallback, useEffect, useState } from "react";
import {
  ApiError,
  api,
  type DialogListItem,
  type Me,
  type Message,
} from "../api";
import { MessageList } from "../MessageList";
import { useEventStream } from "../useEventStream";
import { LoginForm } from "./LoginForm";
import { Requests } from "./Requests";
import { Wizard } from "../wizard/Wizard";

// Рабочее место сотрудника: список диалогов и один открытый диалог.
//
// Права здесь — удобство, а не защита: кнопка «перехватить» спрятана, когда
// диалог уже ведёт другой сотрудник, но запрос всё равно проверяется сервером.
// Если спрятать кнопку и понадеяться на это, останется путь мимо интерфейса.

export function Workplace() {
  const [me, setMe] = useState<Me | null>(null);
  const [проверено, setПроверено] = useState(false);

  useEffect(() => {
    api
      .me()
      .then(setMe)
      .catch(() => {
        setMe(null);
      })
      .finally(() => {
        setПроверено(true);
      });
  }, []);

  if (!проверено) return <p className="empty">Загрузка…</p>;
  if (me === null) return <LoginForm onDone={setMe} />;
  return (
    <WorkplaceShell
      me={me}
      onLogout={() => {
        setMe(null);
      }}
    />
  );
}

type Раздел = "dialogs" | "requests" | "wizard";

// Имя латиницей и с заглавной: React отличает компоненты от обычных функций
// именно по этому признаку, и правила хуков на кириллическое имя не действуют.
function WorkplaceShell({ me, onLogout }: { me: Me; onLogout: () => void }) {
  const [раздел, setРаздел] = useState<Раздел>("dialogs");
  //: Куда перейти по ссылке между разделами: из разговора в заявку и обратно.
  //: Состояние живёт здесь, потому что разделы — соседи, и ни один из них не
  //: может открыть другой сам.
  const [целевойДиалог, setЦелевойДиалог] = useState<string | null>(null);
  const [целеваяЗаявка, setЦелеваяЗаявка] = useState<string | null>(null);

  const открытьЗаявку = useCallback((id: string) => {
    setЦелеваяЗаявка(id);
    setРаздел("requests");
  }, []);

  const открытьДиалог = useCallback((id: string) => {
    setЦелевойДиалог(id);
    setРаздел("dialogs");
  }, []);

  async function выйти() {
    try {
      await api.logout();
    } finally {
      // Состояние страницы сбрасывается в любом случае: если сервер не ответил,
      // держать человека в интерфейсе, из которого он просил его вывести,
      // неправильно. Серверная сессия при этом истечёт сама.
      onLogout();
    }
  }

  return (
    <div className="workplace">
      <header className="workplace__header">
        {/* Заголовок страницы скрыт визуально, но не от программы чтения с
            экрана: по заголовку первого уровня человек понимает, где он
            оказался, а на экране его место занято названиями разделов.
            Настоящий браузер с axe нашёл отсутствие такого заголовка — в
            `jsdom` эта проверка не работает (журнал Р-67). */}
        <h1 className="visually-hidden">Рабочее место AXON-2</h1>
        {/* Переключение разделов — обычные кнопки в навигации: они доступны с
            клавиатуры по умолчанию, а текущий раздел помечен aria-current,
            поэтому программа чтения с экрана называет его, а не только цвет. */}
        <nav aria-label="Разделы рабочего места" className="tabs">
          <button
            type="button"
            className={раздел === "dialogs" ? "tab tab--active" : "tab"}
            aria-current={раздел === "dialogs"}
            onClick={() => {
              setРаздел("dialogs");
            }}
          >
            Диалоги
          </button>
          <button
            type="button"
            className={раздел === "requests" ? "tab tab--active" : "tab"}
            aria-current={раздел === "requests"}
            onClick={() => {
              setРаздел("requests");
            }}
          >
            Заявки
          </button>
          {/* Настройка — только администратору. Сотрудник работает по
              настройке, а не настраивает: право менять сценарий ассистента и
              список собираемых у клиента полей есть право менять работу всей
              организации. Сервер это и проверяет; здесь раздел просто не
              показывается, чтобы не предлагать того, что будет отвергнуто. */}
          {me.role === "admin" && (
            <button
              type="button"
              className={раздел === "wizard" ? "tab tab--active" : "tab"}
              aria-current={раздел === "wizard"}
              onClick={() => {
                setРаздел("wizard");
              }}
            >
              Настройка
            </button>
          )}
        </nav>
        <div className="workplace__who">
          <span>
            {me.email} · {me.role}
          </span>
          <button
            type="button"
            className="button button--quiet"
            onClick={() => void выйти()}
          >
            Выйти
          </button>
        </div>
      </header>

      {/* Основная область названа ориентиром: без него содержимое страницы
          лежит вне ориентиров, и человек, читающий страницу программой, не
          может перейти к ней одним движением. */}
      <main className="workplace__main">
        {/* Ключ — цель перехода. Смена цели пересоздаёт раздел, и он
            открывается сразу на нужном объекте. Так обходится установка
            состояния внутри эффекта: она вызывает лишний проход отрисовки, и
            правила React её запрещают. */}
        {раздел === "dialogs" && (
          <Dialogs
            key={целевойДиалог ?? "список"}
            me={me}
            начальный={целевойДиалог}
            onOpenRequest={открытьЗаявку}
          />
        )}
        {раздел === "requests" && (
          <Requests
            key={целеваяЗаявка ?? "список"}
            начальная={целеваяЗаявка}
            onOpenDialog={открытьДиалог}
          />
        )}
        {раздел === "wizard" && <Wizard />}
      </main>
    </div>
  );
}

// Как часто обновляется список диалогов. Пять секунд — не про скорость, а про
// цену: канал открытого диалога доставляет сообщения мгновенно, а списку
// достаточно заметить новый диалог за несколько секунд.
const ИНТЕРВАЛ_СПИСКА_МС = 5000;

interface DialogsProps {
  me: Me;
  /** Диалог, который надо открыть сразу: переход из карточки заявки. */
  начальный?: string | null;
  onOpenRequest: (requestId: string) => void;
}

function Dialogs({ me, начальный, onOpenRequest }: DialogsProps) {
  const [список, setСписок] = useState<DialogListItem[]>([]);
  const [открыт, setОткрыт] = useState<string | null>(начальный ?? null);
  const [ошибка, setОшибка] = useState<string | null>(null);

  const обновить = useCallback(() => {
    api
      .dialogs()
      .then((страница) => {
        setСписок(страница.results);
      })
      .catch((причина: unknown) => {
        setОшибка(
          причина instanceof ApiError ? причина.message : "Список недоступен",
        );
      });
  }, []);

  useEffect(обновить, [обновить]);

  // Список обновляется сам: новый диалог и новое сообщение обязаны появляться
  // без перезагрузки страницы.
  //
  // Опрос, а не подписка, и это осознанный выбор. Канал (ADR-0002) устроен
  // по диалогу: подписаться на него можно, только открыв диалог. Чтобы список
  // обновлялся подпиской, понадобился бы отдельный канал на всю организацию —
  // новый маршрут, своя таблица аудитории и свои права. Сам канал при этом
  // внутри тоже опрашивает журнал раз в секунду, так что разница только в том,
  // кто опрашивает. Для списка это несколько запросов в минуту на вкладку.
  //
  // Если вкладка не на виду, опрос прекращается: обновлять список, которого
  // никто не видит, — это нагрузка на базу ради ничего.
  useEffect(() => {
    const тикать = () => {
      if (document.visibilityState === "visible") обновить();
    };
    const таймер = window.setInterval(тикать, ИНТЕРВАЛ_СПИСКА_МС);
    // Возврат на вкладку обновляет список сразу: ждать целый интервал после
    // переключения окна человек не должен.
    document.addEventListener("visibilitychange", тикать);
    return () => {
      window.clearInterval(таймер);
      document.removeEventListener("visibilitychange", тикать);
    };
  }, [обновить]);

  return (
    <>
      {ошибка !== null && (
        <p role="alert" className="error">
          {ошибка}
        </p>
      )}

      <div className="workplace__body">
        <nav aria-label="Список диалогов" className="list">
          {список.length === 0 && <p className="empty">Диалогов пока нет.</p>}
          <ul>
            {список.map((диалог) => (
              <li key={диалог.aggregate_id}>
                <button
                  type="button"
                  className={
                    открыт === диалог.aggregate_id
                      ? "list__item list__item--active"
                      : "list__item"
                  }
                  aria-current={открыт === диалог.aggregate_id}
                  onClick={() => {
                    setОткрыт(диалог.aggregate_id);
                  }}
                >
                  <span className="list__title">
                    Диалог {диалог.aggregate_id.slice(0, 8)}
                  </span>
                  <span className="list__meta">
                    сообщений: {диалог.message_count}
                    {диалог.assigned_to_human !== null && " · ведёт сотрудник"}
                  </span>
                </button>
              </li>
            ))}
          </ul>
        </nav>

        {открыт === null ? (
          <p className="empty">Выберите диалог слева.</p>
        ) : (
          <DialogCard
            key={открыт}
            id={открыт}
            me={me}
            onChange={обновить}
            onOpenRequest={onOpenRequest}
          />
        )}
      </div>
    </>
  );
}

/** Заявка, рождённая разговором: столько, сколько нужно для перехода. */
interface ЗаявкаРазговора {
  aggregate_id: string;
  number: number | null;
  status: string;
}

interface DialogCardProps {
  id: string;
  me: Me;
  onChange: () => void;
  /** Открыть заявку этого разговора в разделе заявок. */
  onOpenRequest: (requestId: string) => void;
}

function DialogCard({ id, me, onChange, onOpenRequest }: DialogCardProps) {
  const [messages, setMessages] = useState<Message[]>([]);
  const [ведёт, setВедёт] = useState<string | null>(null);
  //: Заявки, рождённые этим разговором. Связь была в данных всегда, а на
  //: экране её не было: сотрудник не видел, вышло ли из переписки хоть что-то.
  const [заявки, setЗаявки] = useState<ЗаявкаРазговора[]>([]);
  const [draft, setDraft] = useState("");
  const [error, setError] = useState<ApiError | null>(null);
  const [sending, setSending] = useState(false);

  useEffect(() => {
    void (async () => {
      try {
        const [карточка, переписка] = await Promise.all([
          api.dialogCard(id),
          api.dialogMessages(id),
        ]);
        setВедёт(карточка.assigned_to_human);
        setЗаявки(карточка.requests ?? []);
        setMessages(переписка.items);
      } catch (причина: unknown) {
        setError(
          причина instanceof ApiError
            ? причина
            : new ApiError(0, { code: "E_INTERNAL", message: "Диалог недоступен" }),
        );
      }
    })();
  }, [id]);

  // Ассистент готовит ответ. Сотруднику это говорится так же, как клиенту:
  // иначе он начнёт отвечать поверх ассистента, и в диалоге окажутся два
  // голоса сразу (К-4.1).
  const [ожидание, setОжидание] = useState(false);

  const принять = useCallback(
    (событие: { name: string; data: unknown }) => {
      if (событие.name === "assistant.working") {
        setОжидание(true);
        return;
      }
      if (событие.name === "assistant.timeout") {
        setОжидание(false);
        return;
      }
      if (событие.name === "message.created") {
        const сообщение = событие.data as Message;
        setОжидание(false);
        setMessages((было) =>
          было.some((м) => м.version === сообщение.version)
            ? было
            : [...было, сообщение],
        );
        // Список тоже обязан показать свежее время и предпросмотр: сотрудник
        // смотрит на него чаще, чем на открытую карточку.
        onChange();
        return;
      }
      if (событие.name === "dialog.taken" || событие.name === "dialog.released") {
        void api.dialogCard(id).then((карточка) => {
          setВедёт(карточка.assigned_to_human);
          onChange();
        });
      }
    },
    [id, onChange],
  );

  useEventStream(`/api/dialogs/${id}/stream`, принять);

  async function перехватить() {
    try {
      const ответ = await api.takeover(id);
      setВедёт(ответ.assigned_to_human);
      onChange();
    } catch (причина: unknown) {
      setError(
        причина instanceof ApiError
          ? причина
          : new ApiError(0, { code: "E_INTERNAL", message: "Не удалось перехватить" }),
      );
    }
  }

  async function вернуть() {
    try {
      const ответ = await api.release(id);
      setВедёт(ответ.assigned_to_human);
      onChange();
    } catch (причина: unknown) {
      setError(
        причина instanceof ApiError
          ? причина
          : new ApiError(0, { code: "E_INTERNAL", message: "Не удалось вернуть" }),
      );
    }
  }

  async function отправить(событие: React.FormEvent) {
    событие.preventDefault();
    const текст = draft.trim();
    if (текст === "" || sending) return;
    setSending(true);
    setError(null);
    try {
      await api.staffMessage(id, текст);
      setDraft("");
    } catch (причина: unknown) {
      // Текст остаётся в поле: ошибка сервера не должна стоить написанного.
      setError(
        причина instanceof ApiError
          ? причина
          : new ApiError(0, { code: "E_INTERNAL", message: "Сообщение не отправлено" }),
      );
    } finally {
      setSending(false);
    }
  }

  const моё = ведёт === me.id;
  const ошибкаПоля = error?.fieldName === "text" ? error : null;

  return (
    <section className="card" aria-label="Диалог">
      <header className="card__header">
        <h2>Диалог {id.slice(0, 8)}</h2>
        {моё ? (
          <div className="card__actions">
            <p className="card__state">Диалог ведёте вы</p>
            <button
              type="button"
              className="button button--quiet"
              onClick={() => void вернуть()}
            >
              Вернуть ассистенту
            </button>
          </div>
        ) : (
          <button type="button" className="button" onClick={() => void перехватить()}>
            {ведёт === null ? "Перехватить диалог" : "Перехватить у коллеги"}
          </button>
        )}
      </header>

      {заявки.length > 0 && (
        // Путь «разговор → заявка» был виден только в базе: в заявке лежит
        // идентификатор диалога, а на экране перехода не было, и сотрудник не
        // знал, вышло ли из переписки хоть что-то (найдено разбором 16.12.2026).
        <p className="card__link">
          Из этого разговора:{" "}
          {заявки.map((заявка, номер) => (
            <span key={заявка.aggregate_id}>
              {номер > 0 && ", "}
              <button
                type="button"
                className="link"
                onClick={() => {
                  onOpenRequest(заявка.aggregate_id);
                }}
              >
                заявка №{заявка.number ?? "—"}
              </button>
            </span>
          ))}
        </p>
      )}

      {ведёт === null && (
        // Подсказка устарела и говорила неправду: «ассистент появится на
        // следующем этапе работы» — а он уже отвечает, и его реплики видны
        // прямо под этой строкой (найдено показом 16.12.2026). Текст
        // описывает нынешнее положение: разговор ведёт ассистент, пока
        // сотрудник не взял его себе.
        <p className="hint">
          Диалог ведёт ассистент. Чтобы ответить самому, перехватите разговор —
          после этого ассистент отвечать перестанет.
        </p>
      )}

      <MessageList messages={messages} self="staff" empty="Сообщений пока нет." />

      {ожидание && (
        <p className="chat__status" role="status" aria-live="polite">
          Ассистент готовит ответ…
        </p>
      )}

      <form className="card__form" onSubmit={(e) => void отправить(e)}>
        <label htmlFor="staff-text">Ответ клиенту</label>
        <textarea
          id="staff-text"
          rows={3}
          value={draft}
          onChange={(e) => {
            setDraft(e.target.value);
          }}
          aria-invalid={ошибкаПоля !== null}
          aria-describedby={ошибкаПоля === null ? undefined : "staff-text-error"}
        />
        {ошибкаПоля !== null && (
          <p className="error" id="staff-text-error" role="alert">
            {ошибкаПоля.message}
          </p>
        )}
        <button className="button" type="submit" disabled={sending}>
          {sending ? "Отправляется…" : "Отправить"}
        </button>
      </form>

      {error !== null && ошибкаПоля === null && (
        <p role="alert" className="error">
          {error.message}
        </p>
      )}
    </section>
  );
}
