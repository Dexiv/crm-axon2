import { cleanup, render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, test, vi } from "vitest";
import axe from "axe-core";
import { ApiError } from "../api";
import { LoginForm } from "./LoginForm";

// Проверяется то, что требует критерий 30.8, и ровно в той формулировке:
// форма проходится с клавиатуры, ошибка стоит рядом с полем, введённые данные
// при ошибке не теряются.
//
// Эти три свойства ломаются молча. Ни одно из них не вызывает исключения и не
// видно в журнале: форма просто становится неудобной или теряет введённое, и
// замечает это человек, а не программа. Поэтому проверка автоматическая.

vi.mock("../api", async () => {
  const настоящий = await vi.importActual<typeof import("../api")>("../api");
  return {
    ...настоящий,
    api: { login: vi.fn() },
  };
});

const { api } = await import("../api");
const вход = vi.mocked(api.login);

afterEach(() => {
  // Сначала размонтирование, потом заглушки: иначе живой компонент успевает
  // сделать запрос уже по сброшенной заглушке. Разбор — в `Workplace.test.tsx`.
  cleanup();
  vi.clearAllMocks();
});

describe("Форма входа", () => {
  test("проходится с клавиатуры: табуляция идёт по полям и кнопке", async () => {
    const человек = userEvent.setup();
    render(<LoginForm onDone={vi.fn()} />);

    await человек.tab();
    expect(screen.getByLabelText("Электронная почта")).toHaveFocus();

    await человек.tab();
    expect(screen.getByLabelText("Пароль")).toHaveFocus();

    await человек.tab();
    expect(screen.getByRole("button", { name: "Войти" })).toHaveFocus();
  });

  test("отправляется нажатием Enter, без мыши", async () => {
    const человек = userEvent.setup();
    вход.mockResolvedValue({
      user: {
        id: "1",
        email: "staff@axon.local",
        role: "staff",
        organization: "o",
      },
    });
    render(<LoginForm onDone={vi.fn()} />);

    await человек.click(screen.getByLabelText("Электронная почта"));
    await человек.keyboard("staff@axon.local");
    await человек.tab();
    await человек.keyboard("axon12345{Enter}");

    expect(вход).toHaveBeenCalledWith("staff@axon.local", "axon12345");
  });

  test("ошибка поля стоит рядом с полем и связана с ним", async () => {
    const человек = userEvent.setup();
    вход.mockRejectedValue(
      new ApiError(400, {
        code: "E_VALIDATION",
        message: "Проверьте почту",
        field: "/email",
      }),
    );
    render(<LoginForm onDone={vi.fn()} />);

    // Почта синтаксически верная: иначе отправку заблокирует сама проверка
    // браузера по `type="email"`, запрос до сервера не дойдёт, и проверять
    // будет нечего. Серверная ошибка поля приходит именно на правильно
    // написанную, но неизвестную почту.
    await человек.type(screen.getByLabelText("Электронная почта"), "unknown@axon.local");
    await человек.type(screen.getByLabelText("Пароль"), "тайна");
    await человек.click(screen.getByRole("button", { name: "Войти" }));

    const поле = screen.getByLabelText("Электронная почта");
    const сообщение = await screen.findByRole("alert");
    expect(сообщение).toHaveTextContent("Проверьте почту");
    // Связь через aria-describedby: программа чтения с экрана произносит
    // ошибку вместе с полем, а не где-то отдельно.
    expect(поле).toHaveAttribute("aria-describedby", сообщение.id);
    expect(поле).toHaveAttribute("aria-invalid", "true");
  });

  test("введённые данные при ошибке не теряются", async () => {
    const человек = userEvent.setup();
    вход.mockRejectedValue(
      new ApiError(401, { code: "E_AUTH", message: "Неверная почта или пароль" }),
    );
    render(<LoginForm onDone={vi.fn()} />);

    await человек.type(screen.getByLabelText("Электронная почта"), "staff@axon.local");
    await человек.type(screen.getByLabelText("Пароль"), "неверный");
    await человек.click(screen.getByRole("button", { name: "Войти" }));

    await screen.findByRole("alert");
    // Почта осталась: человек поправляет пароль, а не вводит всё заново.
    expect(screen.getByLabelText("Электронная почта")).toHaveValue("staff@axon.local");
    expect(screen.getByLabelText("Пароль")).toHaveValue("неверный");
  });

  test("после отказа внимание возвращается на первое поле", async () => {
    const человек = userEvent.setup();
    вход.mockRejectedValue(
      new ApiError(401, { code: "E_AUTH", message: "Неверная почта или пароль" }),
    );
    render(<LoginForm onDone={vi.fn()} />);

    await человек.type(screen.getByLabelText("Электронная почта"), "a@b.c");
    await человек.type(screen.getByLabelText("Пароль"), "x");
    await человек.click(screen.getByRole("button", { name: "Войти" }));

    await screen.findByRole("alert");
    // Иначе человек, работающий с клавиатуры, остался бы на кнопке и не
    // понял бы, что произошло.
    expect(screen.getByLabelText("Электронная почта")).toHaveFocus();
  });

  test("нарушений доступности нет", async () => {
    const { container } = render(<LoginForm onDone={vi.fn()} />);
    const результат = await axe.run(container);
    const нарушения = результат.violations.map((в) => `${в.id}: ${в.help}`);
    expect(нарушения).toEqual([]);
  });
});
