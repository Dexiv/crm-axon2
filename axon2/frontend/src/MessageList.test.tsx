import { render, screen } from "@testing-library/react";
import { describe, expect, test } from "vitest";
import axe from "axe-core";
import type { Message } from "./api";
import { MessageList } from "./MessageList";

// Текст клиента — недоверенный ввод (АИ-12). Здесь проверяется, что он выходит
// на страницу именно текстом: разметка в сообщении не становится разметкой
// страницы. Запрет `dangerouslySetInnerHTML` в линтере закрывает это на уровне
// кода, но проверка нужна и на поведении — запрет можно обойти, собрав узел
// руками, и тогда линтер промолчит.

function сообщение(переопределения: Partial<Message> = {}): Message {
  return {
    message_id: "m1",
    version: 1,
    author: "client",
    text: "Здравствуйте",
    at: "2026-12-09T10:00:00+00:00",
    ...переопределения,
  };
}

describe("Лента сообщений", () => {
  test("разметка в сообщении остаётся текстом, а не становится разметкой", () => {
    const { container } = render(
      <MessageList
        messages={[
          сообщение({ text: "<img src=x onerror=alert(1)>" }),
          сообщение({ version: 2, message_id: "m2", text: "<b>жирный</b>" }),
        ]}
        self="client"
        empty="пусто"
      />,
    );

    // Ни картинки, ни полужирного начертания в дереве нет: оба сообщения
    // отрисованы как обычный текст.
    expect(container.querySelector("img")).toBeNull();
    expect(container.querySelector("b")).toBeNull();
    expect(screen.getByText("<img src=x onerror=alert(1)>")).toBeInTheDocument();
    expect(screen.getByText("<b>жирный</b>")).toBeInTheDocument();
  });

  test("новые сообщения объявляются программой чтения с экрана", () => {
    render(<MessageList messages={[сообщение()]} self="client" empty="пусто" />);
    // Без этого человек, не видящий экран, не узнает о пришедшем ответе: для
    // чата это и есть доступность.
    const лента = screen.getByRole("list");
    expect(лента).toHaveAttribute("aria-live", "polite");
  });

  test("автор назван словом, а не только цветом", () => {
    render(
      <MessageList
        messages={[сообщение({ author: "staff", text: "Отвечаю" })]}
        self="client"
        empty="пусто"
      />,
    );
    // Цвет фона различает своё и чужое, но на него нельзя опираться: он
    // недоступен ни программе чтения, ни человеку, не различающему цвета.
    expect(screen.getByText("Сотрудник")).toBeInTheDocument();
  });

  test("пустая лента говорит об этом словами", () => {
    render(<MessageList messages={[]} self="client" empty="Сообщений пока нет." />);
    expect(screen.getByText("Сообщений пока нет.")).toBeInTheDocument();
  });

  test("нарушений доступности нет", async () => {
    const { container } = render(
      <MessageList
        messages={[сообщение(), сообщение({ version: 2, message_id: "m2", author: "staff" })]}
        self="client"
        empty="пусто"
      />,
    );
    const результат = await axe.run(container);
    expect(результат.violations.map((в) => `${в.id}: ${в.help}`)).toEqual([]);
  });

  test("у сообщения из другого дня показывается дата, у сегодняшнего — только время", () => {
    // Найдено показом 16.12.2026: у всех сообщений стояло одно время, и
    // переписка, продолженная назавтра, выглядела так, будто всё сказано
    // только что.
    const вчера = new Date(Date.now() - 24 * 60 * 60 * 1000);
    const сегодня = new Date();

    render(
      <MessageList
        messages={[
          сообщение({ version: 1, at: вчера.toISOString(), text: "Вчерашний вопрос" }),
          сообщение({ version: 2, at: сегодня.toISOString(), text: "Сегодняшний ответ" }),
        ]}
        self="client"
        empty="пусто"
      />,
    );

    const [строкаВчера, строкаСегодня] = screen.getAllByRole("listitem");
    const времяВчера = строкаВчера?.querySelector("time")?.textContent ?? "";
    const времяСегодня = строкаСегодня?.querySelector("time")?.textContent ?? "";

    expect(времяВчера).toMatch(/^\d{2}\.\d{2} \d{2}:\d{2}$/);
    expect(времяСегодня).toMatch(/^\d{2}:\d{2}$/);
  });
});
