import { useEffect, useRef, useState } from "react";

// Подписка на канал событий диалога (ADR-0002).
//
// Переподключение здесь не написано намеренно: его делает сам браузер, и он же
// присылает номер последнего полученного события заголовком `Last-Event-ID`.
// Самодельный повтор подключения сломал бы догон — сервер отдаёт события после
// номера, который прислал браузер, а не после того, что помнит страница.
//
// Состояние подписки выводится из адреса и того, какой адрес сейчас открыт, а
// не выставляется в теле эффекта. Разница не стилистическая: установка
// состояния прямо в эффекте вызывает лишний проход отрисовки, а при смене
// диалога — ещё и показ состояния от предыдущего.

export interface StreamEvent {
  name: string;
  id: string;
  data: unknown;
}

export type StreamState = "connecting" | "open" | "closed";

// Имена событий канала (ADR-0002). `reload` означает, что догон невозможен:
// пропущено больше суток, и состояние надо перечитать целиком.
const ИМЕНА = [
  "message.created",
  // События хода ассистента (К-4.1). Без них страница не знает, что ответ
  // готовится, и молчание системы выглядит для человека так же, как поломка.
  "assistant.working",
  "assistant.timeout",
  "dialog.handoff",
  "dialog.closed",
  "dialog.taken",
  "dialog.released",
  "dialog.opened",
  "reload",
] as const;

export function useEventStream(
  url: string | null,
  onEvent: (event: StreamEvent) => void,
): StreamState {
  // Адрес, по которому соединение сейчас установлено. Меняется только из
  // обработчиков `EventSource`, то есть из внешней системы, — так и должно
  // быть: эффект подписывается, а состояние приходит событием.
  const [openedUrl, setOpenedUrl] = useState<string | null>(null);

  // Обработчик держится в ссылке, чтобы его замена не пересоздавала подписку:
  // иначе канал переоткрывался бы на каждое входящее сообщение. Ссылка
  // обновляется в эффекте, а не во время отрисовки.
  const handler = useRef(onEvent);
  useEffect(() => {
    handler.current = onEvent;
  }, [onEvent]);

  useEffect(() => {
    if (url === null) return;

    const source = new EventSource(url, { withCredentials: true });

    source.onopen = () => {
      setOpenedUrl(url);
    };
    source.onerror = () => {
      // Браузер переподключится сам. Поток не закрываем: закрытие как раз и
      // отменило бы переподключение, а с ним и догон пропущенного.
      setOpenedUrl(null);
    };

    for (const имя of ИМЕНА) {
      source.addEventListener(имя, (event: MessageEvent<string>) => {
        let data: unknown = null;
        try {
          data = JSON.parse(event.data);
        } catch {
          data = event.data;
        }
        handler.current({ name: имя, id: event.lastEventId, data });
      });
    }

    return () => {
      source.close();
      setOpenedUrl(null);
    };
  }, [url]);

  if (url === null) return "closed";
  return openedUrl === url ? "open" : "connecting";
}
