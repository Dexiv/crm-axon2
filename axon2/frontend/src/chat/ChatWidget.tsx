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
}

export function ChatWidget({ widgetKey }: ChatWidgetProps) {
  const [opened, setOpened] = useState(false);
  const [messages, setMessages] = useState<Message[]>([]);
  const [draft, setDraft] = useState("");
  const [error, setError] = useState<ApiError | null>(null);
  const [sending, setSending] = useState(false);
  const поле = useRef<HTMLTextAreaElement>(null);

  // Страница открыта без ключа виджета — это не сбой сервера, а неправильно
  // встроенный чат. Условие постоянное, поэтому оно выводится, а не хранится
  // в состоянии: установка состояния в эффекте дала бы лишний проход
  // отрисовки, и правила React её запрещают.
  const ключаНет = widgetKey === "";

  useEffect(() => {
    if (ключаНет) return;
    api
      .openChat(widgetKey)
      .then(async () => {
        const прочитано = await api.chatMessages();
        setMessages(прочитано.items);
        setOpened(true);
      })
      .catch((причина: unknown) => {
        setError(
          причина instanceof ApiError
            ? причина
            : new ApiError(0, { code: "E_INTERNAL", message: "Чат недоступен" }),
        );
      });
  }, [widgetKey, ключаНет]);

  const принять = useCallback((событие: { name: string; data: unknown }) => {
    if (событие.name !== "message.created") return;
    const сообщение = событие.data as Message;
    setMessages((было) =>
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
      <section className="chat" aria-label="Чат поддержки">
        <p role="alert" className="error">
          Чат открыт без ключа виджета. Добавьте его в адрес: chat.html?key=…
        </p>
      </section>
    );
  }

  if (error !== null && !opened) {
    return (
      <section className="chat" aria-label="Чат поддержки">
        <p role="alert" className="error">
          {error.message}
        </p>
      </section>
    );
  }

  const ошибкаПоля = error?.fieldName === "text" ? error : null;

  return (
    <section className="chat" aria-label="Чат поддержки">
      <h1 className="chat__title">Чат поддержки</h1>

      <MessageList
        messages={messages}
        self="client"
        empty="Напишите первым — вам ответят здесь же."
      />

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
    </section>
  );
}
