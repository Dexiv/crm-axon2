import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, test, vi } from "vitest";

import type { Me } from "../api";
import { Workplace } from "./Workplace";

// Проверяется одно: раздел настройки виден администратору и не виден
// сотруднику.
//
// Сервер это и проверяет — маршруты мастера закрыты ролью, и сотрудник получит
// `403`. Но показать ему кнопку, которая всегда отказывает, значит предложить
// действие и наказать за попытку. Поэтому раздела у него нет вовсе, и это
// свойство ломается молча: кнопка появляется и выглядит рабочей.

vi.mock("../api", async () => {
  const настоящий = await vi.importActual<typeof import("../api")>("../api");
  return {
    ...настоящий,
    // Реализации заданы здесь, а не только в тестах: список диалогов
    // обновляется по таймеру, и его запрос может прийтись на промежуток между
    // тестами. Функция без реализации возвращает `undefined`, и вызов
    // `.then` на нём валит прогон (см. afterEach ниже).
    api: {
      dialogCard: vi.fn().mockResolvedValue({
        aggregate_id: "d1",
        assigned_to_human: null,
        requests: [{ aggregate_id: "r1", number: 7, status: "new" }],
      }),
      dialogMessages: vi.fn().mockResolvedValue({ items: [], next_after: null }),
      requestCard: vi.fn().mockResolvedValue({
        aggregate_id: "r1",
        number: 7,
        status: "new",
        dialog_id: "d1",
        fields: {},
        locked_fields: [],
        available_transitions: [],
        history: [],
        created_at: "2026-12-16T00:00:00+00:00",
        updated_at: "2026-12-16T00:00:00+00:00",
      }),
      me: vi.fn().mockResolvedValue({
        id: "u0",
        email: "nikto@axon.local",
        role: "staff",
        organization: "o1",
      }),
      logout: vi.fn().mockResolvedValue(undefined),
      dialogs: vi
        .fn()
        .mockResolvedValue({ results: [], next: null, previous: null }),
      requests: vi
        .fn()
        .mockResolvedValue({ results: [], next: null, previous: null }),
    },
  };
});

const { api } = await import("../api");

// Канал событий подменяется целиком: настоящего `EventSource` в среде проверок
// нет, да и проверяется здесь не доставка, а переходы между карточками.
class ПодставнойКанал {
  onopen: (() => void) | null = null;
  onerror: (() => void) | null = null;
  addEventListener() {}
  close() {}
}
vi.stubGlobal("EventSource", ПодставнойКанал);

function кто(role: Me["role"]): Me {
  return { id: "u1", email: "kto@axon.local", role, organization: "o1" };
}

afterEach(() => {
  // Порядок двух строк существенный, и он — причина нестабильности, которую
  // сборка ловила раз в три прогона, а локальный запуск почти никогда.
  //
  // Список диалогов обновляется по таймеру (`setInterval` в `Dialogs`), а
  // `afterEach` библиотеки отрисовки, который размонтирует компонент, вызывается
  // ПОСЛЕ нашего: хуки идут в обратном порядке регистрации. Значит между
  // сбросом заглушек и размонтированием компонент ещё жив и продолжает
  // запрашивать список. `resetAllMocks` стирал реализации, запрос получал
  // `undefined`, и `.then` на нём валил тест — тот, который к этому моменту уже
  // прошёл.
  //
  // Поэтому: сначала размонтировать, потом трогать заглушки. И не
  // `resetAllMocks`, а `clearAllMocks` — он очищает историю вызовов, оставляя
  // реализации на месте.
  cleanup();
  vi.clearAllMocks();
});

describe("Рабочее место", () => {
  test("администратор видит раздел настройки", async () => {
    vi.mocked(api.me).mockResolvedValue(кто("admin"));

    render(<Workplace />);

    expect(
      await screen.findByRole("button", { name: "Настройка" }),
    ).toBeInTheDocument();
  });

  test("сотруднику раздел настройки не показывается", async () => {
    // Кнопка, которая всегда отказывает, — это предложение действия и
    // наказание за попытку. Право при этом держит сервер, а не интерфейс.
    vi.mocked(api.me).mockResolvedValue(кто("staff"));

    render(<Workplace />);

    expect(await screen.findByRole("button", { name: "Диалоги" })).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Настройка" })).not.toBeInTheDocument();
  });

  test("из разговора виден переход к его заявке, из заявки — назад к переписке", async () => {
    // Связь была в данных всегда: заявка хранит идентификатор диалога. На
    // экране перехода не было, и сотрудник не знал, вышло ли из переписки
    // хоть что-то (найдено разбором 16.12.2026).
    vi.mocked(api.me).mockResolvedValue(кто("staff"));
    vi.mocked(api.dialogs).mockResolvedValue({
      results: [
        {
          aggregate_id: "d1",
          client_id: "c1",
          channel: "web",
          handoff_reason: null,
          message_count: 2,
          assigned_to_human: null,
          created_at: "2026-12-16T00:00:00+00:00",
          updated_at: "2026-12-16T00:00:00+00:00",
        },
      ],
      next: null,
      previous: null,
    });

    render(<Workplace />);

    // Открыть разговор из списка.
    const строка = await screen.findByText(/d1/i);
    fireEvent.click(строка);

    const ссылка = await screen.findByRole("button", { name: /заявка №7/i });
    expect(ссылка).toBeInTheDocument();

    // Переход в заявку.
    fireEvent.click(ссылка);
    expect(
      await screen.findByRole("heading", { name: /Заявка №7/i }),
    ).toBeInTheDocument();

    // И обратно в переписку.
    fireEvent.click(await screen.findByRole("button", { name: /открыть переписку/i }));
    expect(
      await screen.findByRole("heading", { name: /Диалог/i }),
    ).toBeInTheDocument();
  });
});
