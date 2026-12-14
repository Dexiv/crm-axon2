import { render, screen, waitFor } from "@testing-library/react";
import { beforeEach, describe, expect, test, vi } from "vitest";
import { ChatWidget } from "./ChatWidget";

// Индикация ожидания в чате клиента (К-4.1, ТЗ 3.4.2).
//
// Ответ ассистента приходит не сразу: ход идёт через очередь и может занять
// до минуты. Всё это время клиент смотрит на экран, и молчание системы
// выглядит для человека ровно так же, как её поломка — он отправляет
// сообщение второй раз. Поэтому «ответ готовится» и «ответ задерживается» —
// не украшение, а часть обещания канала.
//
// Канал подменён целиком: настоящий `EventSource` в среде проверки не работает,
// да и проверяется здесь не доставка, а то, что страница делает с доставленным.

interface Слушатели {
  [имя: string]: (событие: MessageEvent<string>) => void;
}

const слушатели: Слушатели = {};

class ПодставнойКанал {
  onopen: (() => void) | null = null;
  onerror: (() => void) | null = null;

  constructor() {
    // Открытие объявляется в следующем такте: настоящий канал тоже не
    // открывается внутри конструктора.
    queueMicrotask(() => this.onopen?.());
  }

  addEventListener(имя: string, обработчик: (e: MessageEvent<string>) => void) {
    слушатели[имя] = обработчик;
  }

  close() {}
}

function прислать(имя: string, данные: unknown) {
  слушатели[имя]?.(
    new MessageEvent(имя, { data: JSON.stringify(данные), lastEventId: "1" }),
  );
}

vi.mock("../api", async () => {
  const настоящий = await vi.importActual<typeof import("../api")>("../api");
  return {
    ...настоящий,
    api: {
      openChat: vi.fn().mockResolvedValue({ dialog_id: "d1", version: 1 }),
      chatMessages: vi.fn().mockResolvedValue({ items: [], version: 0 }),
      sendChatMessage: vi.fn().mockResolvedValue({
        message_id: "m1",
        turn_id: "t1",
        version: 2,
      }),
    },
  };
});

beforeEach(() => {
  for (const имя of Object.keys(слушатели)) delete слушатели[имя];
  vi.stubGlobal("EventSource", ПодставнойКанал);
});

describe("Ожидание ответа в чате", () => {
  test("клиент видит, что ответ готовится, и перестаёт видеть, когда он пришёл", async () => {
    render(<ChatWidget widgetKey="ключ" />);
    await waitFor(() => {
      expect(слушатели["assistant.working"]).toBeDefined();
    });

    прислать("assistant.working", { turn_id: "t1" });
    expect(await screen.findByText(/Ассистент готовит ответ/)).toBeInTheDocument();

    прислать("message.created", {
      message_id: "m2",
      version: 3,
      author: "assistant",
      text: "Свободных дат несколько",
      at: "2026-12-14T10:00:00+00:00",
    });

    expect(await screen.findByText("Свободных дат несколько")).toBeInTheDocument();
    expect(screen.queryByText(/Ассистент готовит ответ/)).not.toBeInTheDocument();
  });

  test("задержка объясняется клиенту без внутренних подробностей", async () => {
    render(<ChatWidget widgetKey="ключ" />);
    await waitFor(() => {
      expect(слушатели["assistant.timeout"]).toBeDefined();
    });

    прислать("assistant.timeout", {});

    const строка = await screen.findByRole("status");
    expect(строка).toHaveTextContent(/задерживается/i);
    // Ни номера хода, ни кода причины клиент не получает (К-4.1, аудитория).
    expect(строка.textContent).not.toMatch(/turn|t1|timeout/i);
  });

  test("собственное сообщение клиента ожидание не снимает", async () => {
    render(<ChatWidget widgetKey="ключ" />);
    await waitFor(() => {
      expect(слушатели["assistant.working"]).toBeDefined();
    });

    прислать("assistant.working", { turn_id: "t1" });
    expect(await screen.findByText(/Ассистент готовит ответ/)).toBeInTheDocument();

    // Клиент дописал ещё одну реплику, пока ждал. Ответа это не отменяет.
    прислать("message.created", {
      message_id: "m3",
      version: 4,
      author: "client",
      text: "И ещё вопрос",
      at: "2026-12-14T10:00:05+00:00",
    });

    expect(await screen.findByText("И ещё вопрос")).toBeInTheDocument();
    expect(screen.getByText(/Ассистент готовит ответ/)).toBeInTheDocument();
  });

  test("два сообщения подряд без номера показываются оба", async () => {
    // Найдено прокликиванием живым браузером 14.12.2026 (журнал Р-66).
    //
    // Канал присылал сообщение без поля `version`, а страница отсеивала
    // повторы сравнением по нему. У первого сообщения номер был `undefined`,
    // у второго — тоже, и второе считалось повтором первого. Веб-чат показывал
    // первую реплику и молчал на все следующие, включая ответ ассистента.
    //
    // Проверки этого не ловили: здешние заглушки присылали номер, которого
    // настоящий сервер не слал. Поэтому проверка нарочно шлёт события без
    // номера — в том виде, в каком они приходили на самом деле.
    render(<ChatWidget widgetKey="w1" />);
    await waitFor(() => {
      expect(слушатели["message.created"]).toBeDefined();
    });

    прислать("message.created", {
      author: "client",
      text: "Нужен люкс на четверых",
      at: "2026-12-14T10:00:00+00:00",
    });
    прислать("message.created", {
      author: "assistant",
      text: "Проверяю наличие",
      at: "2026-12-14T10:00:01+00:00",
    });

    expect(await screen.findByText("Нужен люкс на четверых")).toBeInTheDocument();
    expect(await screen.findByText("Проверяю наличие")).toBeInTheDocument();
  });

  test("повтор одного и того же номера вторым сообщением не становится", async () => {
    // Обратная сторона предыдущей проверки: догон по `Last-Event-ID` может
    // прислать уже показанное, и дважды оно появляться не должно.
    render(<ChatWidget widgetKey="w1" />);
    await waitFor(() => {
      expect(слушатели["message.created"]).toBeDefined();
    });

    const сообщение = {
      message_id: "m9",
      version: 7,
      author: "assistant" as const,
      text: "Один и тот же ответ",
      at: "2026-12-14T10:00:02+00:00",
    };
    прислать("message.created", сообщение);
    прислать("message.created", сообщение);

    expect(await screen.findAllByText("Один и тот же ответ")).toHaveLength(1);
  });
});
