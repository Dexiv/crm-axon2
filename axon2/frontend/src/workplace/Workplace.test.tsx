import { render, screen } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, test, vi } from "vitest";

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
    api: {
      me: vi.fn(),
      logout: vi.fn(),
      dialogs: vi.fn().mockResolvedValue({ results: [] }),
      requests: vi.fn().mockResolvedValue({ results: [] }),
    },
  };
});

const { api } = await import("../api");

function кто(role: Me["role"]): Me {
  return { id: "u1", email: "kto@axon.local", role, organization: "o1" };
}

beforeEach(() => {
  // Списки отвечают пустотой: проверяется навигация, а не содержимое разделов.
  // Заданы здесь, а не в фабрике мока: `resetAllMocks` стирает и реализации,
  // и тогда второй тест получает `undefined` вместо промиса.
  vi.mocked(api.dialogs).mockResolvedValue({ results: [], next: null, previous: null });
  vi.mocked(api.requests).mockResolvedValue({ results: [], next: null, previous: null });
});

afterEach(() => {
  vi.resetAllMocks();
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
});
