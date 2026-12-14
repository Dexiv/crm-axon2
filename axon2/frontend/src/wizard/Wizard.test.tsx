import { cleanup, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, test, vi } from "vitest";

import { ApiError } from "../api";
import { Wizard } from "./Wizard";

// Что проверяется и почему именно это.
//
// Мастер — длинная форма, и ломается он тихо: правка не сохранилась, отказ не
// показал, где чинить, проверка черновика выглядит как рабочий чат. Ни одно из
// этих свойств не даёт исключения и не видно в журнале, поэтому проверка
// автоматическая.

vi.mock("../api", async () => {
  const настоящий = await vi.importActual<typeof import("../api")>("../api");
  return {
    ...настоящий,
    api: {
      draft: vi.fn(),
      saveDraft: vi.fn(),
      previewProfile: vi.fn(),
      publishProfile: vi.fn(),
      versions: vi.fn(),
      rollback: vi.fn(),
      sandbox: vi.fn(),
    },
  };
});

const { api } = await import("../api");

const ПУСТОЙ_ОТЧЁТ = {
  stages: [],
  unreachable_stages: [],
  orphan_fields: [],
  missing_capabilities: [],
  services: [],
  currency: "",
  timezone: "",
  field_count: 0,
  pii_field_count: 0,
};

function черновик(revision = 1, payload: Record<string, unknown> = {}) {
  return {
    draft: {
      id: "d1",
      revision,
      payload,
      updated_at: "2026-12-14T10:00:00+00:00",
    },
  };
}

afterEach(() => {
  // Сначала размонтирование, потом заглушки: иначе живой компонент успевает
  // сделать запрос уже по сброшенной заглушке. Разбор — в `Workplace.test.tsx`.
  cleanup();
  vi.clearAllMocks();
});

describe("Мастер настройки", () => {
  test("правка сохраняется сама, с номером правки", async () => {
    // Кнопка «Сохранить» в форме на шесть шагов означает потерю получаса
    // работы у того, кто просто закрыл вкладку. Поэтому сохранение идёт само,
    // а номер правки защищает от затирания чужой работы из соседнего окна.
    const человек = userEvent.setup();
    vi.mocked(api.draft).mockResolvedValue(черновик(3));
    vi.mocked(api.saveDraft).mockResolvedValue(черновик(4));

    render(<Wizard />);
    await screen.findByLabelText("Название для клиента");

    await человек.type(screen.getByLabelText("Название для клиента"), "Отель");

    await waitFor(
      () => {
        expect(api.saveDraft).toHaveBeenCalled();
      },
      { timeout: 3000 },
    );
    const [документ, номер] = vi.mocked(api.saveDraft).mock.calls[0] ?? [];
    expect((документ as { meta?: { name?: string } } | undefined)?.meta?.name).toBe(
      "Отель",
    );
    expect(номер).toBe(3);
  });

  test("конфликт правок не выглядит как успех", async () => {
    // Молча перезаписать чужую работу нельзя, но и сделать вид, что всё
    // записалось, — тоже: человек уйдёт, не зная, что его правка потеряна.
    const человек = userEvent.setup();
    vi.mocked(api.draft).mockResolvedValue(черновик(1));
    vi.mocked(api.saveDraft).mockRejectedValue(
      new ApiError(409, { code: "E_CONFLICT", message: "Черновик уже существует" }),
    );

    render(<Wizard />);
    await screen.findByLabelText("Название для клиента");
    await человек.type(screen.getByLabelText("Название для клиента"), "А");

    expect(
      await screen.findByText(/Черновик изменён в другом окне/, undefined, {
        timeout: 3000,
      }),
    ).toBeInTheDocument();
  });

  test("отказ публикации называет место, а не только причину", async () => {
    // Критерий 60.2: мастер обязан показать путь к полю и дать на него
    // перейти. Одно общее сообщение оставляет человека искать самому.
    const человек = userEvent.setup();
    vi.mocked(api.draft).mockResolvedValue(черновик(1));
    vi.mocked(api.saveDraft).mockResolvedValue(черновик(2));
    vi.mocked(api.previewProfile).mockResolvedValue({
      preview: ПУСТОЙ_ОТЧЁТ,
      publishable: false,
      violations: [
        {
          code: "E_PROFILE_NOT_PUBLISHABLE",
          path: "fields[0].code",
          message: "Код поля обязателен",
          class: "P1",
        },
      ],
    });

    render(<Wizard />);
    await screen.findByLabelText("Название для клиента");
    await человек.click(screen.getByRole("button", { name: "Предпросмотр" }));

    const место = await screen.findByRole("button", { name: "fields[0].code" });
    // Текст сообщения стоит рядом с путём, поэтому ищется подстрокой: в
    // разметке это один пункт списка, а не отдельный элемент.
    expect(screen.getByText(/Код поля обязателен/)).toBeInTheDocument();
    expect(screen.getByText("P1")).toBeInTheDocument();

    // Переход по месту ведёт на шаг, где это место правится.
    await человек.click(место);
    expect(screen.getByRole("button", { name: "Поля" })).toHaveAttribute(
      "aria-current",
      "true",
    );
  });

  test("кнопка публикации недоступна, пока профиль не годен", async () => {
    const человек = userEvent.setup();
    vi.mocked(api.draft).mockResolvedValue(черновик(1));
    vi.mocked(api.saveDraft).mockResolvedValue(черновик(2));
    vi.mocked(api.previewProfile).mockResolvedValue({
      preview: ПУСТОЙ_ОТЧЁТ,
      publishable: false,
      violations: [],
    });

    render(<Wizard />);
    await screen.findByLabelText("Название для клиента");
    await человек.click(screen.getByRole("button", { name: "Предпросмотр" }));

    expect(await screen.findByRole("button", { name: "Опубликовать" })).toBeDisabled();
  });

  test("предпросмотр показывает недостижимый этап", async () => {
    // Недостижимый этап публикацию не запрещает, но почти всегда означает
    // ошибку настройки: поля этого этапа никто никогда не заполнит.
    const человек = userEvent.setup();
    vi.mocked(api.draft).mockResolvedValue(черновик(1));
    vi.mocked(api.saveDraft).mockResolvedValue(черновик(2));
    vi.mocked(api.previewProfile).mockResolvedValue({
      preview: {
        ...ПУСТОЙ_ОТЧЁТ,
        stages: [
          { code: "greet", title: "Приветствие", fields: [], operations: [], reachable: true },
          { code: "nowhere", title: "Тупик", fields: ["x"], operations: [], reachable: false },
        ],
      },
      publishable: true,
      violations: [],
    });

    render(<Wizard />);
    await screen.findByLabelText("Название для клиента");
    await человек.click(screen.getByRole("button", { name: "Предпросмотр" }));

    expect(await screen.findByText("недостижим")).toBeInTheDocument();
  });

  test("песочница предупреждает, что это проверка, и не предлагает публикацию", async () => {
    // Требование R5.7: на экране проверки нет кнопок публикации, отката и
    // импорта. Человек, проверяющий черновик, не должен нажать «Опубликовать»
    // по привычке — он сюда пришёл смотреть, а не публиковать.
    const человек = userEvent.setup();
    vi.mocked(api.draft).mockResolvedValue(черновик(1));
    vi.mocked(api.saveDraft).mockResolvedValue(черновик(2));
    vi.mocked(api.sandbox).mockResolvedValue({
      snapshot_id: "s1",
      draft_revision: 2,
      expires_at: "2026-12-15T10:00:00+00:00",
    });

    render(<Wizard />);
    await screen.findByLabelText("Название для клиента");
    await человек.click(screen.getByRole("button", { name: "Проверка" }));

    expect(
      screen.queryByRole("button", { name: "Опубликовать" }),
    ).not.toBeInTheDocument();

    await человек.click(
      screen.getByRole("button", { name: "Снять снимок и открыть чат" }),
    );

    expect(
      await screen.findByText(/Рабочие настройки не затронуты/),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("link", { name: "Открыть тестовый чат в новой вкладке" }),
    ).toHaveAttribute("href", "/chat.html?sandbox=s1");
  });

  test("шаги переключаются свободно и помечены для чтения с экрана", async () => {
    // Человек настраивает не по порядку и возвращается к сделанному: порядок
    // шагов — подсказка, а не замок. Текущий шаг назван `aria-current`, иначе
    // программа чтения с экрана сообщит только цвет.
    const человек = userEvent.setup();
    vi.mocked(api.draft).mockResolvedValue(черновик(1));
    vi.mocked(api.saveDraft).mockResolvedValue(черновик(2));
    vi.mocked(api.versions).mockResolvedValue({ items: [] });

    render(<Wizard />);
    await screen.findByLabelText("Название для клиента");

    expect(screen.getByRole("button", { name: "Организация" })).toHaveAttribute(
      "aria-current",
      "true",
    );

    await человек.click(screen.getByRole("button", { name: "Версии" }));
    expect(screen.getByRole("button", { name: "Версии" })).toHaveAttribute(
      "aria-current",
      "true",
    );
  });
});
