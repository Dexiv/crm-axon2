import type { Message } from "./api";

// Лента сообщений. Одна на чат клиента и на рабочее место: расходиться им
// нельзя — сотрудник должен видеть ровно ту переписку, что и клиент, плюс то,
// что положено ему по аудитории канала.
//
// Текст выводится только как текст. Никакой разметки из сообщения: текст
// клиента — недоверенный ввод (АИ-12), и вставка разметки превратила бы
// сообщение в код. React экранирует по умолчанию, а линтер запрещает
// `dangerouslySetInnerHTML`, то есть это ещё и нельзя обойти случайно.

const ПОДПИСИ: Record<string, string> = {
  client: "Клиент",
  staff: "Сотрудник",
  assistant: "Ассистент",
};

function времяИз(значение: string | null): string {
  if (значение === null) return "";
  const дата = new Date(значение);
  return Number.isNaN(дата.getTime())
    ? ""
    : дата.toLocaleTimeString("ru-RU", { hour: "2-digit", minute: "2-digit" });
}

interface MessageListProps {
  messages: Message[];
  /** Чьи сообщения показывать как «свои». */
  self: string;
  empty: string;
}

export function MessageList({ messages, self, empty }: MessageListProps) {
  if (messages.length === 0) {
    return <p className="empty">{empty}</p>;
  }

  return (
    // `log` и `aria-live`: программа чтения с экрана объявляет новые сообщения,
    // не требуя от человека искать их самому. Для чата это и есть доступность —
    // сообщение приходит само, и о нём надо сообщить.
    <ol className="messages" aria-live="polite" aria-relevant="additions">
      {messages.map((сообщение) => {
        const своё = сообщение.author === self;
        return (
          <li
            key={`${sourceKey(сообщение)}`}
            className={своё ? "message message--own" : "message"}
          >
            <span className="message__author">
              {ПОДПИСИ[сообщение.author] ?? сообщение.author}
            </span>
            <span className="message__text">{сообщение.text}</span>
            <time className="message__time">{времяИз(сообщение.at)}</time>
          </li>
        );
      })}
    </ol>
  );
}

/** Устойчивый ключ строки: номер версии уникален в пределах диалога. */
function sourceKey(message: Message): string {
  return message.message_id ?? String(message.version);
}
