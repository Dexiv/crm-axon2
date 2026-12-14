import { useCallback, useEffect, useRef, useState } from "react";
import { ApiError, api, type Message } from "../api";
import { MessageList } from "../MessageList";
import { useEventStream } from "../useEventStream";

// Виджет веб-чата клиента (К-12, критерий 30.7).
//
// Клиент не регистрируется: страница открывается с публичным ключом виджета,
// первое обращение создаёт карточку клиента, диалог и сессию. Токен сессии
// уходит в cookie с признаком `HttpOnly`, поэтому этот код его не видит и
// видеть не должен.
//
// Ответы приходят каналом, страница не перезагружается и не опрашивает сервер.

interface ChatWidgetProps {
  widgetKey: string;
  /** Снимок черновика: тот же чат, но разговор идёт по проверяемой настройке
   *  (К-2 п. 6, ADR-0025). Пусто — обычный клиентский чат. */
  sandboxSnapshot?: string;
}

export function ChatWidget({ widgetKey, sandboxSnapshot = "" }: ChatWidgetProps) {
  const [opened, setOpened] = useState(false);
  const [messages, setMessages] = useState<Message[]>([]);
  const [draft, setDraft] = useState("");
  const [error, setError] = useState<ApiError | null>(null);
  const [sending, setSending] = useState(false);
  // Что показывать вместо ответа, пока его нет: `working` — ассистент готовит,
  // `timeout` — не успел, диалог уходит сотруднику (К-4.1, ТЗ 3.4.2).
  const [ожидание, setОжидание] = useState<"нет" | "working" | "timeout">("нет");
  // Проверка черновика (К-2 п. 6, ADR-0025). Признак приходит от сервера, а не
  // выводится из адреса: в адресе может стоять что угодно, а правду о том,
  // пробный это разговор или настоящий, знает тот, кто его открыл.
  const [песочница, setПесочница] = useState(false);
  const поле = useRef<HTMLTextAreaElement>(null);

  // Страница открыта без ключа виджета — это не сбой сервера, а неправильно
  // встроенный чат. Условие постоянное, поэтому оно выводится, а не хранится
  // в состоянии: установка состояния в эффекте дала бы лишний проход
  // отрисовки, и правила React её запрещают.
  const ключаНет = widgetKey === "";

  // Какой чат уже открывали. Без этой памяти строгий режим разработки
  // выполняет действие дважды, и два запроса уходят до того, как браузер
  // получит cookie сессии: сервер считает их двумя разными посетителями и
  // заводит два диалога и две карточки клиента на одно открытие страницы.
  // Найдено прокликиванием 14.12.2026 (журнал Р-67).
  const открытый = useRef<string | null>(null);

  useEffect(() => {
    if (ключаНет) return;
    const ключОткрытия = `${widgetKey}|${sandboxSnapshot ?? ""}`;
    if (открытый.current === ключОткрытия) return;
    открытый.current = ключОткрытия;
    api
      .openChat(widgetKey, sandboxSnapshot)
      .then(async (сессия) => {
        const прочитано = await api.chatMessages();
        setMessages(прочитано.items);
        setOpened(true);
        setПесочница(Boolean(сессия.sandbox));
      })
      .catch((причина: unknown) => {
        // Отказ снимает память: иначе страница, не сумевшая открыть чат,
        // больше не попробует — ни при перезагрузке данных, ни при смене
        // ключа обратно.
        открытый.current = null;
        setError(
          причина instanceof ApiError
            ? причина
            : new ApiError(0, { code: "E_INTERNAL", message: "Чат недоступен" }),
        );
      });
  }, [widgetKey, sandboxSnapshot, ключаНет]);

  const принять = useCallback((событие: { name: string; data: unknown }) => {
    if (событие.name === "assistant.working") {
      setОжидание("working");
      return;
    }
    if (событие.name === "assistant.timeout") {
      // Ответ не успел. Клиенту говорится именно это, без внутренних
      // подробностей: кода причины и номера хода он не получает (К-4.1).
      setОжидание("timeout");
      return;
    }
    if (событие.name !== "message.created") return;
    const сообщение = событие.data as Message;
    // Ответ пришёл — ожидание снимается. Снимает его только ответ ассистента:
    // собственное сообщение клиента ожидание не заканчивает.
    if (сообщение.author !== "client") setОжидание("нет");
    setMessages((было) =>
      // Сравнение только по заданному номеру. Если номера нет, сообщение
      // считается новым: иначе второе сообщение без номера совпадало бы с
      // первым таким же и терялось. Веб-чат так и терял все реплики после
      // первой, пока сервер не присылал номер (журнал Р-66).
      сообщение.version !== undefined &&
      было.some((м) => м.version === сообщение.version)
        ? было
        : [...было, сообщение],
    );
  }, []);

  useEventStream(opened ? "/api/chat/stream" : null, принять);

  async function отправить(событие: React.FormEvent) {
    событие.preventDefault();
    const текст = draft.trim();
    if (текст === "" || sending) return;

    setSending(true);
    setError(null);
    try {
      await api.sendChatMessage(текст);
      // Поле очищается только после успеха. При отказе текст остаётся на
      // месте: потерять написанное из-за ошибки сервера недопустимо
      // (ТЗ 3.3.3, критерий 30.8).
      setDraft("");
    } catch (причина: unknown) {
      setError(
        причина instanceof ApiError
          ? причина
          : new ApiError(0, {
              code: "E_INTERNAL",
              message: "Сообщение не отправлено",
            }),
      );
      поле.current?.focus();
    } finally {
      setSending(false);
    }
  }

  if (ключаНет) {
    return (
      <main className="chat" aria-label="Чат поддержки">
        <p role="alert" className="error">
          Чат открыт без ключа виджета. Добавьте его в адрес: chat.html?key=…
        </p>
      </main>
    );
  }

  if (error !== null && !opened) {
    return (
      <main className="chat" aria-label="Чат поддержки">
        <p role="alert" className="error">
          {error.message}
        </p>
      </main>
    );
  }

  const ошибкаПоля = error?.fieldName === "text" ? error : null;

  return (
    <main className="chat" aria-label="Чат поддержки">
      {песочница && (
        // Баннер постоянный, а не всплывающий: человек проверяет настройку
        // минутами, и предупреждение, исчезнувшее через пять секунд, он не
        // увидит ровно тогда, когда решит, что говорит с рабочим чатом.
        <p className="notice notice--sandbox" role="status">
          Проверка черновика. Рабочие настройки не затронуты, заявки и брони не
          создаются.
        </p>
      )}
      <h1 className="chat__title">Чат поддержки</h1>

      <MessageList
        messages={messages}
        self="client"
        empty="Напишите первым — вам ответят здесь же."
      />

      {ожидание !== "нет" && (
        // Строка состояния, а не сообщение: в ленту она не попадает и в
        // переписке не сохраняется. `aria-live="polite"` объявляет её
        // программе чтения с экрана, не перебивая набор текста.
        <p className="chat__status" role="status" aria-live="polite">
          {ожидание === "working"
            ? "Ассистент готовит ответ…"
            : "Ответ задерживается. Подключаем сотрудника."}
        </p>
      )}

      <form className="chat__form" onSubmit={(e) => void отправить(e)}>
        <label className="chat__label" htmlFor="chat-text">
          Ваше сообщение
        </label>
        <textarea
          id="chat-text"
          ref={поле}
          className="chat__input"
          value={draft}
          rows={3}
          onChange={(e) => {
            setDraft(e.target.value);
          }}
          aria-invalid={ошибкаПоля !== null}
          aria-describedby={ошибкаПоля === null ? undefined : "chat-text-error"}
        />
        {ошибкаПоля !== null && (
          // Ошибка стоит рядом с полем и связана с ним через aria-describedby:
          // программа чтения с экрана произносит её вместе с полем, а не
          // где-то в стороне (критерий 30.8).
          <p className="error" id="chat-text-error" role="alert">
            {ошибкаПоля.message}
          </p>
        )}
        <button className="button" type="submit" disabled={sending || !opened}>
          {sending ? "Отправляется…" : "Отправить"}
        </button>
      </form>

      {error !== null && ошибкаПоля === null && (
        <p role="alert" className="error">
          {error.message}
        </p>
      )}
    </main>
  );
}
